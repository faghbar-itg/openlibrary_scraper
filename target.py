import json
import logging
import runpy
import time
from datetime import date, timedelta
from pathlib import Path

from playwright.sync_api import Page

logger = logging.getLogger(__name__)

HOME_URL = "https://www.saudia.com/"
TOKEN_URL = "https://www.saudia.com/olfe-to-done-Eye-owe-fore-tothe-so-preciall-She-"
AUTH_URL = "https://dapi.saudia.com/session/auth/web/token/initialization"
SEARCH_URL = "https://dapi.saudia.com/airsearch/search/air-bounds"

# Maps each captured POST endpoint to its request number
ENDPOINTS = {TOKEN_URL: 1, AUTH_URL: 2, SEARCH_URL: 3}

DATA_DIR = Path("data")
TOKEN_PATH = DATA_DIR / "saudia_response_1_token.json"
AUTH_PATH = DATA_DIR / "saudia_response_2_auth.json"
RAW_RESPONSE_PATH = DATA_DIR / "saudia_raw_response.json"
SAVED_PATHS = {1: TOKEN_PATH, 2: AUTH_PATH}

TIMEOUT_S = 60
INITIAL_WAIT_MS = 5000


def mask(value) -> str:
    """Hide a secret, keeping only its first characters and length."""
    return f"{str(value)[:4]}... ({len(str(value))} chars)" if value else "MISSING"


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def capture_responses(page: Page) -> tuple[dict, dict]:
    """Reload the homepage and capture the first JSON response of requests 1 and 2.

    Returns the response bodies and the originating request headers, keyed by request number.
    """
    bodies, headers = {}, {}

    def on_response(response):
        request = response.request
        key = ENDPOINTS.get(request.url.split("?")[0])

        if request.method != "POST" or not key or key in bodies:
            return

        try:
            bodies[key] = response.json()
        except Exception as e:
            logger.warning("[RESPONSE %s] HTTP %s, not JSON: %s", key, response.status, e)
            return

        try:
            headers[key] = request.all_headers()
        except Exception:
            headers[key] = {}

        logger.info("[RESPONSE %s] HTTP %s, JSON captured", key, response.status)

    if not page.url.startswith(HOME_URL):
        page.goto(HOME_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(INITIAL_WAIT_MS)

    # The listener must be registered before reloading
    page.on("response", on_response)

    try:
        logger.info("Reloading Saudia homepage to capture network traffic...")
        page.reload(wait_until="domcontentloaded")

        deadline = time.monotonic() + TIMEOUT_S
        while not {1, 2} <= bodies.keys() and time.monotonic() < deadline:
            page.wait_for_timeout(500)
    finally:
        page.remove_listener("response", on_response)

    return bodies, headers


def open_target_website(page: Page) -> None:
    """Capture and verify the automatic Saudia API calls, then run the search."""
    bodies, headers = capture_responses(page)

    for key, path in SAVED_PATHS.items():
        if key in bodies:
            save_json(path, bodies[key])
            logger.info("[SAVED %s] %s", key, path)

    token_data = bodies.get(1, {})
    token = token_data.get("token")
    logger.info("STAGE 1: SECURITY TOKEN")
    logger.info("Response captured: %s", 1 in bodies)
    logger.info("token: %s", mask(token))
    logger.info("renewInSec: %s", token_data.get("renewInSec"))
    logger.info("cookieDomain: %s", token_data.get("cookieDomain"))

    auth_data = bodies.get(2, {})
    logger.info("STAGE 2: SESSION AUTHENTICATION")
    logger.info("Response captured: %s", 2 in bodies)
    logger.info(
        "x-d-token matches Stage 1: %s",
        bool(token and headers.get(2, {}).get("x-d-token") == token),
    )
    logger.info("token_type: %s", auth_data.get("token_type"))
    logger.info("access_token: %s", mask(auth_data.get("access_token")))
    logger.info("session_id: %s", mask(auth_data.get("session_id")))

    logger.info("STAGE 3: AIR BOUNDS SEARCH")
    if 1 in bodies and 2 in bodies:
        search_air_bounds(page)
    else:
        logger.warning("Requests 1 and 2 were not captured; skipping the search.")


def wait_for_saved_responses() -> tuple[dict | None, dict | None]:
    """Wait until the saved responses of requests 1 and 2 are readable."""
    deadline = time.monotonic() + TIMEOUT_S

    while time.monotonic() < deadline:
        try:
            token_data = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
            auth_data = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
            if token_data.get("token") and auth_data.get("access_token"):
                return token_data, auth_data
        except (OSError, ValueError):
            pass

        time.sleep(0.5)

    return None, None


def build_headers(token_data: dict, auth_data: dict) -> dict:
    return {
        "accept": "application/json",
        "accept-language": "en-US,en;q=0.9,ar-EG;q=0.8,ar;q=0.7",
        "authorization": f"{auth_data.get('token_type', 'Bearer')} {auth_data['access_token']}",
        "content-type": "application/json",
        "origin": "https://www.saudia.com",
        "platform": "Web",
        "priority": "u=1, i",
        "referer": HOME_URL,
        "saa-session-id": auth_data.get("session_id", ""),
        "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Google Chrome";v="158"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
        ),
        "x-api-version": "4",
        "x-d-token": token_data["token"],
    }


def build_payload(departure: date) -> dict:
    return {
        "region": "KSA",
        "fromRegion": "KSA",
        "toRegion": "KSA",
        "airBoundsSearchInputs": {
            "itineraries": [
                {
                    "originLocationCode": "JED",
                    "destinationLocationCode": "RUH",
                    "departureDateTime": f"{departure.isoformat()}T00:00:00.000",
                    "directFlights": False,
                    "isRequestedBound": True,
                }
            ],
            "travelers": [{"passengerTypeCode": "ADT"}],
            "commercialFareFamilies": ["NCFFGUESTN", "NCFFBUSN", "NCFFFIRSTN"],
            "searchPreferences": {
                "showUnavailableEntries": False,
                "showMilesPrice": False,
                "showSoldOut": True,
                "includeWaitlist": False,
            },
        },
        "offerCodeAvailabilityInput": {
            "channel": "WEB",
            "pointOfSale": "SA",
            "currencyCode": "SAR",
            "language": "EN",
        },
    }


def search_air_bounds(page: Page) -> None:
    """Send the air-bounds search using the freshly saved token and session."""
    token_data, auth_data = wait_for_saved_responses()

    if not token_data:
        logger.error("Saved responses 1 and 2 are missing; cannot send the search.")
        return

    tomorrow = date.today() + timedelta(days=1)
    logger.info("Searching JED -> RUH for %s...", tomorrow.isoformat())

    response = page.context.request.post(
        SEARCH_URL,
        params={"guestOfficeId": "JEDSV08AA", "lang": "en-SA"},
        headers=build_headers(token_data, auth_data),
        data=json.dumps(build_payload(tomorrow)),
        timeout=TIMEOUT_S * 1000,
    )
    logger.info("HTTP %s", response.status)

    try:
        body = response.json()
    except Exception as e:
        logger.error("Response is not JSON: %s\n%s", e, response.text()[:500])
        return

    save_json(RAW_RESPONSE_PATH, body)
    logger.info("[SAVED 3] %s", RAW_RESPONSE_PATH)

    # Build the processed results directly from the raw response
    runpy.run_path(str(Path(__file__).with_name("process_flights.py")))
