import logging
import os
import subprocess
import time
from typing import Any, Optional, Tuple
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from playwright.sync_api import (
    Browser,
    CDPSession,
    Page,
    Playwright,
    sync_playwright,
)


logger = logging.getLogger(__name__)

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CDP = "http://127.0.0.1:9222"
CHROME_PROFILE = "C:\\ChromeCDPProfile"
PROXY_VERIFICATION_URL = "https://api.ipify.org"


def _load_proxy_credentials() -> Tuple[str, str, str, str]:
    """Load and validate proxy credentials from the environment."""
    logger.info("Loading proxy configuration")
    load_dotenv()

    host = os.getenv("PROXY_HOST")
    port = os.getenv("PROXY_PORT")
    username = os.getenv("PROXY_USERNAME")
    password = os.getenv("PROXY_PASSWORD")

    if not host or not port or not username or not password:
        raise RuntimeError("Missing proxy credentials in .env")

    return host, port, username, password


def verify_proxy(host: str, port: str, username: str, password: str) -> None:
    """Verify that the configured proxy can reach the internet."""
    logger.info("Verifying proxy connectivity")
    proxy_url = (
        f"http://{quote(username, safe='')}:"
        f"{quote(password, safe='')}@{host}:{port}"
    )

    session = requests.Session()
    session.trust_env = False
    session.proxies = {
        "http": proxy_url,
        "https": proxy_url,
    }

    try:
        response = session.get(PROXY_VERIFICATION_URL, timeout=30)
        response.raise_for_status()
    except requests.RequestException as error:
        logger.error(
            "Proxy connectivity verification failed (%s)",
            type(error).__name__,
        )
        raise RuntimeError("Proxy connectivity verification failed") from None

    logger.info(
        "Proxy connectivity verified; egress IP: %s",
        response.text.strip(),
    )


def start_browser() -> Tuple[Playwright, Browser, CDPSession, Page]:
    """Start Chrome, configure proxy authentication, and return a ready page."""
    host, port, username, password = _load_proxy_credentials()
    verify_proxy(host, port, username, password)

    session = requests.Session()
    session.trust_env = False
    logger.info("Checking CDP availability")
    try:
        response = session.get(f"{CDP}/json/version", timeout=2)
    except requests.RequestException as error:
        logger.debug("Initial CDP check did not connect: %s", error)
    else:
        if response.status_code == 200:
            raise RuntimeError(
                "Chrome is already running on CDP port 9222. "
                "Close the previous Chrome window and run this script again."
            )
        logger.debug(
            "Initial CDP check returned HTTP %s",
            response.status_code,
        )

    logger.info("Starting Chrome")
    chrome = subprocess.Popen(
        [
            CHROME,
            "--remote-debugging-port=9222",
            f"--user-data-dir={CHROME_PROFILE}",
            f"--proxy-server=http://{host}:{port}",
            "--no-first-run",
        ]
    )
    logger.info("Chrome process started (PID %s)", chrome.pid)

    logger.info("Waiting for Chrome CDP to become ready")
    for attempt in range(1, 31):
        try:
            response = session.get(f"{CDP}/json/version", timeout=2)
            if response.status_code == 200:
                logger.info("Chrome CDP is ready")
                break
            logger.debug(
                "CDP readiness check %s/30 returned HTTP %s",
                attempt,
                response.status_code,
            )
        except requests.RequestException as error:
            logger.debug(
                "CDP readiness check %s/30 failed: %s",
                attempt,
                error,
            )

        if chrome.poll() is not None:
            raise RuntimeError("Chrome closed unexpectedly.")

        time.sleep(1)
    else:
        raise RuntimeError("Chrome CDP did not start.")

    logger.info("Connecting Playwright to Chrome")
    playwright = sync_playwright().start()
    browser_connection: Optional[Browser] = None
    cdp_session: Optional[CDPSession] = None

    try:
        browser_connection = playwright.chromium.connect_over_cdp(CDP)
        context = browser_connection.contexts[0]
        if context.pages:
            page = context.pages[0]
            logger.info("Reusing the existing Chrome tab")
        else:
            page = context.new_page()
            logger.info("No existing tab found; opened a tab")

        cdp_session = context.new_cdp_session(page)

        def continue_request(event: Any) -> None:
            logger.debug("Continuing paused browser request")
            cdp_session.send(
                "Fetch.continueRequest",
                {"requestId": event["requestId"]},
            )

        def handle_auth_required(event: Any) -> None:
            challenge = event["authChallenge"]
            if challenge["source"] == "Proxy":
                logger.debug("Providing credentials for proxy authentication")
                auth_response = {
                    "response": "ProvideCredentials",
                    "username": username,
                    "password": password,
                }
            else:
                auth_response = {"response": "Default"}

            logger.debug("Responding to browser authentication challenge")
            cdp_session.send(
                "Fetch.continueWithAuth",
                {
                    "requestId": event["requestId"],
                    "authChallengeResponse": auth_response,
                },
            )

        cdp_session.on("Fetch.requestPaused", continue_request)
        cdp_session.on("Fetch.authRequired", handle_auth_required)
        cdp_session.send("Fetch.enable", {"handleAuthRequests": True})
        logger.info("Proxy authentication handling enabled")

        # Chrome only caches the proxy login after a simple first request;
        # starting with a heavy site fails with ERR_INVALID_AUTH_CREDENTIALS
        page.goto(PROXY_VERIFICATION_URL, wait_until="domcontentloaded")
        logger.info("Proxy login warmed up")
        return playwright, browser_connection, cdp_session, page
    except Exception:
        if cdp_session is not None:
            try:
                cdp_session.detach()
            except Exception as error:
                logger.error(
                    "Failed to detach CDP session during startup cleanup (%s)",
                    type(error).__name__,
                )
        if browser_connection is not None:
            try:
                browser_connection.close()
            except Exception as error:
                logger.error(
                    "Failed to close Playwright connection during startup "
                    "cleanup (%s)",
                    type(error).__name__,
                )
        try:
            playwright.stop()
        except Exception as error:
            logger.error(
                "Failed to stop Playwright during startup cleanup (%s)",
                type(error).__name__,
            )
        raise


def disconnect_browser(
    playwright: Playwright,
    browser_connection: Browser,
    cdp_session: CDPSession,
) -> None:
    """Disconnect Playwright and close the Chrome window."""
    logger.info("Detaching Playwright from Chrome")
    try:
        cdp_session.detach()
    finally:
        try:
            browser_connection.new_browser_cdp_session().send("Browser.close")
        except Exception as error:
            logger.error("Failed to close Chrome (%s)", type(error).__name__)
        try:
            browser_connection.close()
        except Exception:
            pass
        finally:
            playwright.stop()
    logger.info("Playwright disconnected; Chrome closed")
