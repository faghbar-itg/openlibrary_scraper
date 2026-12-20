import logging
import asyncio
from typing import Optional

import browser
import target
from playwright.async_api import Browser, CDPSession, Playwright


logger = logging.getLogger(__name__)


async def run_application() -> None:
    """Run the automation and always disconnect Playwright afterward."""
    playwright: Optional[Playwright] = None
    browser_connection: Optional[Browser] = None
    cdp_session: Optional[CDPSession] = None
    extra_sessions: list[CDPSession] = []

    try:
        playwright, browser_connection, cdp_session, page = await browser.start_browser()
        logger.info("Browser initialized successfully")

        pages, extra_sessions = await browser.create_search_pages(
            browser_connection, page, len(target.SEARCHES), target.MAX_TABS_PER_WINDOW
        )
        await target.run_searches(pages, target.SEARCHES)

        logger.info("Automation execution completed")
    finally:
        if (
            playwright is not None
            and browser_connection is not None
            and cdp_session is not None
        ):
            try:
                for session in extra_sessions:
                    await session.detach()
            finally:
                await browser.disconnect_browser(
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
        asyncio.run(run_application())
    except KeyboardInterrupt:
        logger.warning("Application interrupted by user")
        raise SystemExit(130) from None
    except Exception:
        logger.exception("Application failed")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
