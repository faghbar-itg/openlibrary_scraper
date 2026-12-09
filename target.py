import json
import logging
import time
from datetime import date, timedelta
from pathlib import Path

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    expect,
)


logger = logging.getLogger(__name__)

TARGET_URL = "https://www.saudia.com/"
AIR_BOUNDS_URL = "https://dapi.saudia.com/airsearch/search/air-bounds"
RAW_RESPONSE_PATH = Path("data") / "saudia_raw_response.json"
AIR_BOUNDS_TIMEOUT_S = 60
NEXT_MONTH_SELECTOR = "th.next.available, .next.available"
MAX_MONTH_CLICKS = 3
POPUP_TIMEOUT_MS = 8000
COOKIE_TIMEOUT_MS = 5000


def open_target_website(page: Page) -> None:
    """Open the target website in the supplied Playwright page."""
    captured: list[Response] = []
    page.on("response", lambda response: collect_air_bounds(response, captured))

    logger.info("Opening target website: %s", TARGET_URL)
    try:
        page.goto(
            TARGET_URL,
            wait_until="domcontentloaded",
            timeout=60000,
        )
    except PlaywrightTimeoutError:
        logger.exception("Navigation timed out; current URL: %s", page.url)
        return

    logger.info("Website navigation completed: %s", page.url)
    decline_cookies(page)
    select_trip_type(page)
    fill_flight_locations(page)
    fill_departure_date(page)
    click_continue(page)
    search_flights(page)
    confirm_popup(page)
    wait_and_save_air_bounds(page, captured)


def collect_air_bounds(response: Response, captured: list[Response]) -> None:
    """Keep only the matching POST response for later processing."""
    if (
        response.request.method != "POST"
        or response.url.split("?", 1)[0].rstrip("/") != AIR_BOUNDS_URL
    ):
        return
    captured.append(response)


def wait_and_save_air_bounds(
    page: Page,
    captured: list[Response],
) -> bool:
    deadline, processed = time.monotonic() + AIR_BOUNDS_TIMEOUT_S, 0
    while time.monotonic() < deadline:
        if processed < len(captured):
            response = captured[processed]
            processed += 1
            logger.info("air-bounds response received (HTTP %s)", response.status)
            if not response.ok:
                logger.error("air-bounds capture failed: HTTP %s", response.status)
            else:
                try:
                    data = response.json()
                except (PlaywrightError, ValueError) as exc:
                    logger.error("Invalid air-bounds JSON response: %s", exc)
                else:
                    try:
                        RAW_RESPONSE_PATH.parent.mkdir(parents=True, exist_ok=True)
                        with RAW_RESPONSE_PATH.open("w", encoding="utf-8") as file:
                            json.dump(data, file, ensure_ascii=False, indent=2)
                    except OSError:
                        logger.exception("Could not write %s", RAW_RESPONSE_PATH)
                        return False
                    logger.info(
                        "air-bounds capture succeeded (HTTP %s). Saved to: %s",
                        response.status,
                        RAW_RESPONSE_PATH.resolve(),
                    )
                    return True
        else:
            page.wait_for_timeout(250)

    logger.error("Timed out waiting for %s", "air-bounds response" if not captured else "valid air-bounds response")
    return False


def decline_cookies(page: Page) -> None:
    """Decline the cookie banner if it appears."""
    logger.info("Checking for cookie banner")

    # Class taken from the banner's button: more specific than the text alone
    decline_button = page.locator("button.declineButton")
    try:
        decline_button.first.wait_for(state="visible", timeout=COOKIE_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        logger.info("Cookie banner did not appear, continuing")
        return

    decline_button.first.click()
    decline_button.first.wait_for(state="hidden", timeout=5000)
    logger.info("Cookies declined")


def select_trip_type(page: Page) -> None:
    """Select the One Way trip option."""
    logger.info("Selecting One Way trip type")
    page.locator('input[type="radio"][value="one-way"]').check()
    logger.info("One Way trip type selected")


def select_airport(
    page: Page,
    field_label: str,
    search_text: str,
    iata_code: str,
) -> None:
    """
    Type a few characters in an airport combobox, wait for the autocomplete
    list, then pick the option whose IATA code matches `iata_code`.
    """
    logger.info("Selecting %s airport: %s (%s)", field_label, search_text, iata_code)

    field = page.get_by_role("combobox", name=field_label, exact=True)
    field.wait_for(state="visible", timeout=15000)

    field.click()
    field.fill("")
    field.press_sequentially(search_text, delay=120)

    panel = page.locator("div.mat-mdc-autocomplete-panel")
    panel.wait_for(state="visible", timeout=10000)

    option = panel.locator("mat-option").filter(
        has=page.locator("button.button", has_text=iata_code)
    )
    option.first.wait_for(state="visible", timeout=10000)
    option.first.click()

    panel.wait_for(state="hidden", timeout=5000)
    logger.info("%s selected. Input value: %s", field_label, field.input_value())


def fill_flight_locations(page: Page) -> None:
    """Select Jeddah (JED) as origin and Riyadh (RUH) as destination."""
    select_airport(page, field_label="From", search_text="Jed", iata_code="JED")
    select_airport(page, field_label="To", search_text="Riy", iata_code="RUH")
    logger.info("Both flight locations selected successfully")


def get_departure_date() -> date:
    """Return tomorrow's date (timedelta handles month/year rollover)."""
    return date.today() + timedelta(days=1)


def format_calendar_label(d: date) -> str:
    """Format like the calendar's aria-label, e.g. 'Sunday, 6 December 2026'."""
    return f"{d.strftime('%A')}, {d.day} {d.strftime('%B')} {d.year}"


def fill_departure_date(page: Page) -> None:
    """Open the calendar and select tomorrow's date."""
    label = format_calendar_label(get_departure_date())
    logger.info("Selecting departure date: %s", label)

    page.get_by_label("Open calendar").first.click()

    # Prefix match: the real label continues with "flights starting SAR ..."
    day_cell = page.locator(f'td.available[aria-label^="{label}"]')

    for _ in range(MAX_MONTH_CLICKS):
        if day_cell.count() > 0:
            break
        logger.info("Date not visible, moving to next month")
        page.locator(NEXT_MONTH_SELECTOR).first.click()

    day_cell.first.wait_for(state="visible", timeout=10000)
    day_cell.first.click()

    logger.info("Departure date selected: %s", label)


def click_continue(page: Page) -> None:
    """Wait for the calendar's Continue button to be enabled, then click it."""
    logger.info("Clicking Continue (calendar)")

    continue_button = (
        page.locator("div.buttons_input")
        .get_by_role("button", name="Continue", exact=True)
    )
    expect(continue_button).to_be_enabled(timeout=10000)
    continue_button.click()

    logger.info("Calendar Continue clicked")


def search_flights(page: Page) -> None:
    """Click the Search Flights button (passenger/class stays as default)."""
    logger.info("Clicking Search Flights")

    search_button = page.get_by_role("button", name="Search Flights", exact=True)
    expect(search_button).to_be_enabled(timeout=10000)
    search_button.click()

    logger.info("Search Flights clicked")


def confirm_popup(page: Page) -> None:
    """
    Wait for the 'Riyadh flights update' popup and click its Continue button.
    The popup is optional: if it doesn't appear, the flow continues.
    """
    logger.info("Waiting for the flights update popup")

    dialog_title = page.get_by_role("heading", name="Riyadh flights update")
    try:
        dialog_title.wait_for(state="visible", timeout=POPUP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        logger.info("Popup did not appear, continuing without it")
        return

    # Scoped to the dialog actions to avoid the calendar's Continue button
    popup_continue = page.locator("mat-dialog-actions").get_by_role(
        "button", name="Continue", exact=True
    )
    popup_continue.click()

    dialog_title.wait_for(state="hidden", timeout=10000)
    logger.info("Popup Continue clicked and popup closed")