from __future__ import annotations

import ipaddress
import logging
import random
import re
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import requests


LOGGER = logging.getLogger(__name__)
SEARCH_PATH = "/search"
PAGE_SIZE = 20
MAX_SEARCH_PAGES = 1
PROXY_TEST_URL = "https://httpbin.org/ip"
RESULT_FIELDS = (
    "title",
    "series",
    "book_number",
    "author",
    "rating",
    "number_of_ratings",
    "want_to_read",
)


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def backoff_seconds(attempt: int, retry_after: str | None = None) -> float:
    specified = retry_after_seconds(retry_after)
    if specified is not None:
        return specified
    return min(60.0, (2**attempt) + random.uniform(0, 0.5))


@dataclass(frozen=True)
class SearchPage:
    total_results: int
    books: tuple[dict[str, Any], ...]


class SearchResultsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.books: list[dict[str, Any]] = []
        self.total_results: int | None = None
        self.search_page = False
        self.no_results = False
        self._stack: list[tuple[str, set[str]]] = []
        self._captures: list[dict[str, Any]] = []
        self._book: dict[str, Any] | None = None
        self._book_depth: int | None = None
        self._authors: list[str] = []

    def _capture(self, field: str, tag: str) -> None:
        self._captures.append(
            {"field": field, "tag": tag, "depth": len(self._stack), "text": []}
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = set((attributes.get("class") or "").split())
        self._stack.append((tag, classes))
        depth = len(self._stack)
        itemprop = set((attributes.get("itemprop") or "").split())

        if tag == "body" and "search-page" in classes:
            self.search_page = True
        if "search-no-direct-match__message" in classes:
            self.no_results = True
        if self._book is None and tag in {"div", "span"} and classes & {
            "search-results-stats",
            "search-results-section-label__count",
        }:
            self._capture("total_results", tag)

        if tag == "li" and {"searchResultItem", "sri--w-main"} <= classes:
            self._book = dict.fromkeys(RESULT_FIELDS)
            self._book_depth = depth
            self._authors = []
        elif self._book is not None:
            parent_classes = self._stack[-2][1] if len(self._stack) > 1 else set()
            if tag == "h3" and "booktitle" in classes:
                self._capture("title", tag)
            elif tag == "a" and "bookseries" in parent_classes and "name" in itemprop:
                self._capture("series", tag)
            elif tag == "span" and "bookseries__position" in classes:
                self._capture("book_number", tag)
            elif tag == "a" and any("bookauthor" in item for _, item in self._stack[:-1]):
                self._capture("author", tag)
            elif tag == "span" and "ratingsByline" in classes:
                self._capture("want_to_read", tag)

            if tag == "meta" and "aggregateRating" not in itemprop:
                content = attributes.get("content")
                if content:
                    try:
                        if "ratingValue" in itemprop:
                            self._book["rating"] = float(content)
                        elif "ratingCount" in itemprop:
                            self._book["number_of_ratings"] = int(content.replace(",", ""))
                    except ValueError:
                        LOGGER.debug("Ignoring invalid OpenLibrary rating value %r.", content)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        for capture in self._captures:
            capture["text"].append(data)

    def handle_endtag(self, tag: str) -> None:
        while self._stack:
            depth = len(self._stack)
            open_tag, _ = self._stack.pop()
            remaining: list[dict[str, Any]] = []
            for capture in self._captures:
                if capture["tag"] == open_tag and capture["depth"] == depth:
                    text = re.sub(r"\s+", " ", "".join(capture["text"])).strip()
                    field = capture["field"]
                    if field == "total_results":
                        match = re.search(
                            r"\bof\s+(?:over\s+)?([\d,]+)\s+results?\b",
                            text,
                            flags=re.IGNORECASE,
                        )
                        if match:
                            self.total_results = int(match.group(1).replace(",", ""))
                    elif self._book is not None:
                        if field == "author":
                            if text and text not in self._authors:
                                self._authors.append(text)
                        elif field == "want_to_read":
                            match = re.search(
                                r"([\d,]+)\s+Want to read\b", text, flags=re.IGNORECASE
                            )
                            if match:
                                self._book[field] = int(match.group(1).replace(",", ""))
                        elif text:
                            self._book[field] = text
                else:
                    remaining.append(capture)
            self._captures = remaining

            if self._book is not None and depth == self._book_depth:
                self._book["author"] = ", ".join(self._authors) or None
                self.books.append(self._book)
                self._book = None
                self._book_depth = None
                self._authors = []
            if open_tag == tag:
                break


class OpenLibrarySearchClient:
    def __init__(
        self,
        proxy_url: str,
        user_agent: str,
        timeout: int,
        max_retries: int,
        session: requests.Session | None = None,
        api_base_url: str = "https://openlibrary.org",
        request_delay: float = 30.0,
    ) -> None:
        if not proxy_url.strip():
            raise ValueError(
                "A configured proxy URL is required; direct requests are disabled."
            )
        self.proxy_map = {"http": proxy_url, "https": proxy_url}
        proxy_parts = urlsplit(proxy_url)
        self._proxy_secrets = tuple(
            secret
            for value in (proxy_parts.username, proxy_parts.password)
            if value
            for secret in (value, unquote(value))
            if secret
        )
        self.timeout = timeout
        self.max_retries = max_retries
        self.request_delay = request_delay
        self.api_base_url = api_base_url.rstrip("/")
        self._owns_session = session is None
        self.session = session if session is not None else requests.Session()
        self.session.headers.update(
            {
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/jxl,image/avif,image/webp,image/apng,*/*;q=0.8,"
                    "application/signed-exchange;v=b3;q=0.7"
                ),
                "Accept-Language": "en-US,en;q=0.9,ar-EG;q=0.8,ar;q=0.7",
                "User-Agent": user_agent,
            }
        )
        self.request_count = 0
        self._last_request_time: float | None = None
        self.proxy_stats = {
            "provider_batches": 0,
            "provider_http_requests": 0,
            "provided": 1,
            "validated": 0,
            "failed": 0,
            "rotations": 0,
        }

    def __enter__(self) -> OpenLibrarySearchClient:
        return self

    def __exit__(self, *_: object) -> None:
        if self._owns_session:
            self.session.close()

    def _redact(self, value: str) -> str:
        for secret in sorted(set(self._proxy_secrets), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        return value

    def _safe_url(self, url: str) -> str:
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            if parts.port is not None:
                host = f"{host}:{parts.port}"
            return self._redact(
                urlunsplit((parts.scheme, host, parts.path, parts.query, ""))
            )
        except ValueError:
            return "[invalid URL]"

    @staticmethod
    def _request_failure(exc: requests.RequestException) -> tuple[str, str]:
        if isinstance(exc, requests.exceptions.ProxyError):
            return "[PROXY] Connection failed.", "proxy connection failure"
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            return "[PROXY] Connection timed out.", "proxy connection timed out"
        if isinstance(exc, requests.exceptions.ReadTimeout):
            return "[PROXY] Request timed out.", "response read timed out"
        if isinstance(exc, requests.exceptions.Timeout):
            return "[PROXY] Request timed out.", "request timed out"
        if isinstance(exc, requests.exceptions.ConnectionError):
            return "[PROXY] Connection failed.", "network connection failure"
        return "[PROXY] Request failed.", "request transport failure"

    def _log_response(
        self,
        response: requests.Response,
        started_at: float,
        label: str,
    ) -> None:
        try:
            content_length = len(response.content)
        except requests.RequestException:
            content_length = "unavailable"
        LOGGER.info(
            "[PROXY] Response received for %s: status=%s final_url=%s "
            "redirected=%s content_type=%r content_length=%s duration=%.3fs.",
            label,
            response.status_code,
            self._safe_url(response.url),
            bool(response.history),
            response.headers.get("Content-Type"),
            content_length,
            time.perf_counter() - started_at,
        )

    @staticmethod
    def _response_ips(response: requests.Response) -> str | None:
        try:
            origin = response.json().get("origin")
        except (ValueError, AttributeError):
            return None
        if not isinstance(origin, str):
            return None
        addresses: list[str] = []
        for value in origin.split(","):
            try:
                addresses.append(str(ipaddress.ip_address(value.strip())))
            except ValueError:
                return None
        return ", ".join(addresses) if addresses else None

    def test_proxy_connectivity(self) -> bool:
        LOGGER.info(
            "[PROXY] Proxy connectivity test started using the scraper's shared "
            "Session and configured HTTP/HTTPS proxy mappings."
        )
        started_at = time.perf_counter()
        try:
            response = self.session.get(
                PROXY_TEST_URL,
                proxies=self.proxy_map,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            message, _ = self._request_failure(exc)
            LOGGER.error("%s Proxy connectivity test failed.", message)
            self.proxy_stats["failed"] += 1
            return False

        self._log_response(response, started_at, "proxy connectivity test")
        if response.status_code != 200:
            if response.status_code == 407:
                LOGGER.error("[PROXY] Proxy authentication failed (HTTP 407).")
            else:
                LOGGER.error(
                    "[PROXY] Connectivity test failed with HTTP %s.",
                    response.status_code,
                )
            self.proxy_stats["failed"] += 1
            response.close()
            return False

        exit_ip = self._response_ips(response)
        if exit_ip:
            LOGGER.info(
                "[PROXY] Proxy connectivity successful; public exit IP: %s.",
                exit_ip,
            )
        else:
            LOGGER.info(
                "[PROXY] Proxy connectivity successful; endpoint did not return "
                "a valid public exit IP."
            )
        self.proxy_stats["validated"] += 1
        response.close()
        return True

    def search_page(self, query: str, page: int) -> SearchPage:
        if not query.strip():
            raise ValueError("Search title must not be empty.")
        if isinstance(page, bool) or page < 1:
            raise ValueError(f"Search page must be a positive integer; received {page!r}.")

        params = {"q": query}
        if page > 1:
            params["page"] = page
        url = f"{self.api_base_url}{SEARCH_PATH}"

        for attempt in range(self.max_retries + 1):
            if self._last_request_time is not None:
                delay = self.request_delay - (
                    time.monotonic() - self._last_request_time
                )
                if delay > 0:
                    LOGGER.info(
                        "Waiting %.1f seconds before the next OpenLibrary request.",
                        delay,
                    )
                    time.sleep(delay)
            self._last_request_time = time.monotonic()
            self.request_count += 1
            label = f"OpenLibrary search title={self._redact(query)!r} page={page}"
            started_at = time.perf_counter()
            http_proxy_enabled = bool(self.proxy_map.get("http"))
            https_proxy_enabled = bool(self.proxy_map.get("https"))
            try:
                LOGGER.info(
                    "[PROXY] Sending %s to %s (attempt %s/%s); "
                    "proxy mappings enabled=%s (HTTP=%s, HTTPS=%s). "
                    "This verifies configuration, not the actual network route.",
                    label,
                    self._safe_url(url),
                    attempt + 1,
                    self.max_retries + 1,
                    http_proxy_enabled and https_proxy_enabled,
                    http_proxy_enabled,
                    https_proxy_enabled,
                )
                response = self.session.get(
                    url,
                    params=params,
                    proxies=self.proxy_map,
                    timeout=self.timeout,
                )
                self._log_response(response, started_at, label)
            except requests.RequestException as exc:
                self.proxy_stats["failed"] += 1
                category, detail = self._request_failure(exc)
                if attempt >= self.max_retries:
                    LOGGER.error(
                        "%s %s failed for title=%r page=%s after %s attempts.",
                        category,
                        detail,
                        self._redact(query),
                        page,
                        attempt + 1,
                    )
                    raise RuntimeError(
                        f"OpenLibrary HTML search failed for "
                        f"{self._redact(query)!r}, page {page}: "
                        f"{detail} after {attempt + 1} attempts."
                    ) from None
                wait = backoff_seconds(attempt)
                LOGGER.warning(
                    "%s %s for title=%r page=%s; retrying in %.1f seconds.",
                    category,
                    detail,
                    self._redact(query),
                    page,
                    wait,
                )
                time.sleep(wait)
                continue

            if response.status_code == 407:
                self.proxy_stats["failed"] += 1
                LOGGER.error("[PROXY] Proxy authentication failed (HTTP 407).")
                raise RuntimeError(
                    "Node4 proxy authentication failed (HTTP 407); "
                    "check NODE4_USERNAME and NODE4_PASSWORD."
                )
            if response.status_code == 429 or response.status_code >= 500:
                category = (
                    "[OPENLIBRARY] Rate limited (HTTP 429)."
                    if response.status_code == 429
                    else f"[OPENLIBRARY] Server-side error (HTTP {response.status_code})."
                )
                if attempt >= self.max_retries:
                    LOGGER.error(
                        "%s Search failed for title=%r page=%s after %s attempts.",
                        category,
                        self._redact(query),
                        page,
                        attempt + 1,
                    )
                    raise RuntimeError(
                        f"OpenLibrary returned retryable HTTP {response.status_code} "
                        f"for {self._redact(query)!r}, page {page}, "
                        f"after {attempt + 1} attempts."
                    )
                wait = backoff_seconds(attempt, response.headers.get("Retry-After"))
                LOGGER.warning(
                    "%s Retrying title=%r page=%s in %.1f seconds.",
                    category,
                    self._redact(query),
                    page,
                    wait,
                )
                response.close()
                time.sleep(wait)
                continue
            if response.status_code != 200:
                LOGGER.error(
                    "[OPENLIBRARY] Unexpected HTTP %s for title=%r page=%s.",
                    response.status_code,
                    self._redact(query),
                    page,
                )
                raise RuntimeError(
                    f"OpenLibrary returned unexpected HTTP {response.status_code} "
                    f"for {self._redact(query)!r}, page {page}."
                )
            if "html" not in response.headers.get("Content-Type", "").lower():
                LOGGER.error(
                    "[OPENLIBRARY] Expected HTML for title=%r page=%s; "
                    "received Content-Type=%r. Preview: %s",
                    self._redact(query),
                    page,
                    response.headers.get("Content-Type"),
                    self._safe_preview(response.text),
                )
                raise RuntimeError(
                    "OpenLibrary returned a non-HTML response for "
                    f"{self._redact(query)!r}, page {page}."
                )

            parser = SearchResultsParser()
            try:
                parser.feed(response.text)
                parser.close()
            except Exception as exc:
                LOGGER.error(
                    "[HTML] Parsing failed for title=%r page=%s (%s). Preview: %s",
                    self._redact(query),
                    page,
                    type(exc).__name__,
                    self._safe_preview(response.text),
                )
                raise RuntimeError(
                    f"Could not parse OpenLibrary HTML for "
                    f"{self._redact(query)!r}, page {page}."
                ) from None
            if not parser.search_page:
                LOGGER.error(
                    "[HTML] Unexpected HTML for title=%r page=%s. Preview: %s",
                    self._redact(query),
                    page,
                    self._safe_preview(response.text),
                )
                raise RuntimeError(
                    f"OpenLibrary returned unexpected HTML for "
                    f"{self._redact(query)!r}, page {page}."
                )
            if parser.total_results is None and parser.no_results:
                parser.total_results = 0
            if parser.total_results is None:
                LOGGER.error(
                    "[HTML] Search-page structure or result count was missing for "
                    "title=%r page=%s. Preview: %s",
                    self._redact(query),
                    page,
                    self._safe_preview(response.text),
                )
                raise RuntimeError(
                    f"OpenLibrary HTML did not contain a result count for "
                    f"{self._redact(query)!r}, "
                    f"page {page}."
                )

            LOGGER.info(
                "Parsed HTML search page %s for %r: %s total results, %s books.",
                page,
                self._redact(query),
                parser.total_results,
                len(parser.books),
            )
            return SearchPage(parser.total_results, tuple(parser.books))

        raise RuntimeError(
            f"HTML search exhausted its retry budget for "
            f"{self._redact(query)!r}, page {page}."
        )

    def _safe_preview(self, html: str) -> str:
        preview = re.sub(
            r"(?i)\b(set-cookie|cookie|proxy-authorization|authorization)\s*[:=]\s*[^<\r\n]*",
            r"\1=[REDACTED]",
            html,
        )
        preview = re.sub(r"<[^>]*>", " ", preview)
        preview = re.sub(r"\s+", " ", preview).strip()
        return self._redact(preview[:300])


@dataclass(frozen=True)
class RetrievalResult:
    total_results: int
    books: tuple[dict[str, Any], ...]
    page_count: int
    complete: bool
    errors: tuple[str, ...]


class PaginationService:
    def __init__(self, client: OpenLibrarySearchClient) -> None:
        self.client = client

    def retrieve(self, title: str) -> RetrievalResult:
        first_page = self.client.search_page(title, 1)
        total_results = first_page.total_results
        total_pages = (total_results + PAGE_SIZE - 1) // PAGE_SIZE
        pages_to_fetch = min(total_pages, MAX_SEARCH_PAGES)
        books = list(first_page.books)
        page_count = 1
        errors: list[str] = []

        if total_pages > pages_to_fetch:
            LOGGER.info(
                "Limiting %r to the first %s of %s search pages.",
                title,
                pages_to_fetch,
                total_pages,
            )

        for page_number in range(2, pages_to_fetch + 1):
            try:
                page = self.client.search_page(title, page_number)
                page_count += 1
                if page.total_results != total_results:
                    errors.append(
                        f"Result count changed from {total_results} to "
                        f"{page.total_results} on page {page_number}."
                    )
                books.extend(page.books)
            except Exception as exc:
                traceback.print_exc()
                errors.append(f"Page {page_number}: {type(exc).__name__}: {exc}")
                break

        expected_books = min(total_results, pages_to_fetch * PAGE_SIZE)
        if not errors and len(books) != expected_books:
            errors.append(
                f"Expected {expected_books} results from the first {pages_to_fetch} "
                f"pages but parsed {len(books)}."
            )
        complete = not errors and len(books) == expected_books
        return RetrievalResult(
            total_results,
            tuple(books),
            page_count,
            complete,
            tuple(errors),
        )
