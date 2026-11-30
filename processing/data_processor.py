from __future__ import annotations

import logging
import re
import traceback
import unicodedata
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from config.settings import Settings
from processing.storage import save_final_books
from requests_apis.requests_handler import (
    OpenLibrarySearchClient,
    PaginationService,
)


LOGGER = logging.getLogger(__name__)
_SPACE = re.compile(r"\s+")


def normalize_source_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = unicodedata.normalize("NFKC", str(value))
    return _SPACE.sub(" ", text).strip()


def read_book_titles(path: Path) -> list[tuple[str, str]]:
    LOGGER.info("Reading input workbook: %s", path)
    if not path.is_file():
        raise FileNotFoundError(f"Input workbook does not exist: {path}")
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        traceback.print_exc()
        raise RuntimeError(f"Could not open input workbook: {path}") from exc

    try:
        rows = workbook.active.iter_rows(values_only=True)
        try:
            headers = next(rows)
        except StopIteration as exc:
            raise ValueError("Input workbook is empty.") from exc
        positions = {
            normalize_source_text(value).lower(): index
            for index, value in enumerate(headers)
            if normalize_source_text(value)
        }
        title_position = positions.get("book_title", positions.get("title"))
        if title_position is None:
            raise ValueError(
                "Input workbook must contain a 'book_title' or 'title' column."
            )

        titles: list[tuple[str, str]] = []
        for row_number, row in enumerate(rows, start=2):
            value = row[title_position] if title_position < len(row) else None
            query = normalize_source_text(value)
            if not query:
                LOGGER.warning("Skipping input row %s with no book title.", row_number)
                continue
            titles.append((str(value), query))
    finally:
        workbook.close()

    LOGGER.info("Read %s book titles from the input workbook.", len(titles))
    return titles


def run_pipeline(settings: Settings) -> dict[str, Any]:
    results_by_title: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    completed_titles: set[str] = set()
    failed_titles: set[str] = set()
    total_results = 0
    total_pages = 0
    processed = 0

    with OpenLibrarySearchClient(
        settings.proxy_url,
        settings.user_agent,
        settings.request_timeout,
        settings.max_retries,
        api_base_url=settings.api_base_url,
        request_delay=settings.request_delay,
    ) as client:
        if not client.test_proxy_connectivity():
            LOGGER.warning(
                "[PROXY] Continuing after the connectivity test failure; all "
                "scraping requests will still use the configured proxy."
            )
        titles = read_book_titles(settings.input_file)
        pagination = PaginationService(client)
        for index, (input_title, query) in enumerate(titles, start=1):
            LOGGER.info(
                "Searching title %s/%s: %r.",
                index,
                len(titles),
                input_title,
            )
            if input_title in results_by_title:
                processed += int(input_title in completed_titles)
                continue

            try:
                retrieval = pagination.retrieve(query)
                results_by_title[input_title] = {
                    "total_results": retrieval.total_results,
                    "results": list(retrieval.books),
                }
                total_results += len(retrieval.books)
                total_pages += retrieval.page_count
                if retrieval.complete:
                    completed_titles.add(input_title)
                    processed += 1
                else:
                    failed_titles.add(input_title)
                    errors.extend(
                        {"book_title": input_title, "error": error}
                        for error in retrieval.errors
                    )
                    LOGGER.error(
                        "Search for %r was incomplete: %s",
                        input_title,
                        "; ".join(retrieval.errors),
                    )
            except Exception as exc:
                traceback.print_exc()
                failed_titles.add(input_title)
                results_by_title[input_title] = {
                    "total_results": None,
                    "results": [],
                }
                message = f"{type(exc).__name__}: {exc}"
                errors.append({"book_title": input_title, "error": message})
                LOGGER.error("Search for %r failed: %s", input_title, message)

            save_final_books(settings.output_dir, results_by_title)

        if not titles:
            save_final_books(settings.output_dir, results_by_title)

        report = {
            "execution_status": "COMPLETED_WITH_ERRORS" if errors else "COMPLETED",
            "total_input_books": len(titles),
            "successfully_processed_books": processed,
            "failed_books": len(failed_titles),
            "total_openlibrary_requests": client.request_count,
            "total_pages_retrieved": total_pages,
            "total_work_candidates": total_results,
            "metadata_records": len(results_by_title),
            "metadata_status_counts": {
                "COMPLETE": len(completed_titles),
                "INCOMPLETE": len(failed_titles),
            },
            "complete_searches": len(completed_titles),
            "incomplete_searches": len(failed_titles),
            "proxy_statistics": dict(client.proxy_stats),
            "errors": errors,
            "warnings": [],
            "output_file": str(settings.output_dir / "final_books.json"),
        }

    LOGGER.info(
        "Run finished: %s; %s/%s complete title searches, %s results.",
        report["execution_status"],
        report["successfully_processed_books"],
        report["total_input_books"],
        report["total_work_candidates"],
    )
    return report
