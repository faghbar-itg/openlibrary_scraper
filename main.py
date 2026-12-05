import logging
import threading
from typing import Optional

import browser
import target
from playwright.sync_api import Browser, CDPSession, Page, Playwright


logger = logging.getLogger(__name__)


def wait_for_enter(page: Page) -> None:
    """Wait for Enter while allowing Playwright to process browser events."""
    logger.info("Press ENTER to disconnect from Chrome")
    enter_pressed = threading.Event()

    def read_enter() -> None:
        try:
            input()
        except EOFError:
            logger.warning("Standard input closed; disconnecting from Chrome")
        finally:
            enter_pressed.set()

    threading.Thread(
        target=read_enter,
        name="enter-waiter",
        daemon=True,
    ).start()

    while not enter_pressed.is_set():
        page.wait_for_timeout(250)


def run_application() -> None:
    """Run the automation and always disconnect Playwright afterward."""
    playwright: Optional[Playwright] = None
    browser_connection: Optional[Browser] = None
    cdp_session: Optional[CDPSession] = None

    try:
        playwright, browser_connection, cdp_session, page = browser.start_browser()
        logger.info("Browser initialized successfully")

        target.open_target_website(page)
        wait_for_enter(page)

        logger.info("Automation execution completed")
    finally:
        if (
            playwright is not None
            and browser_connection is not None
            and cdp_session is not None
        ):
            browser.disconnect_browser(
                playwright,
                browser_connection,
                cdp_session,
            )


def main() -> None:
    """Configure logging and run the application."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger.info("Application starting")

    try:
        run_application()
    except KeyboardInterrupt:
        logger.warning("Application interrupted by user")
        raise SystemExit(130) from None
    except Exception:
        logger.exception("Application failed")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
