import asyncio
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

from playwright.async_api import Page

import process_flights

logger = logging.getLogger(__name__)

HOME_URL = "https://www.saudia.com/"
AUTH_URL = "https://dapi.saudia.com/session/auth/web/token/initialization"
SEARCH_URL = "https://dapi.saudia.com/airsearch/search/air-bounds"

DATA_DIR = Path("data")
TIMEOUT_S = 60
INITIAL_WAIT_MS = 5000


SEARCHES = [
    {
         "origin": "JED", 
         "destination": "RUH",
         "departure": date(2026, 12, 27),
         "region": "KSA",
         "from_region": "KSA",
         "to_region": "KSA",
         "passenger_count": 1,
         "currency": "SAR",
         "language": "EN",
         "point_of_sale": "SA",
         "guest_office_id": "JEDSV08AA",
         "api_language": "en-SA",
    },
    {
        "origin": "AHB",
        "destination": "CAI",
        "departure": date(2026, 12, 27),
        "return_date": date(2026, 12, 29),
        "region": "KSA",
        "from_region": "KSA",
        "to_region": "Africa",
        "passenger_count": 1,
        "currency": "SAR",
        "language": "EN",
        "point_of_sale": "SA",
        "guest_office_id": "JEDSV08AA",
        "api_language": "en-SA",
    },
]
MAX_TABS_PER_WINDOW = 3


def mask(value) -> str:
    """Hide a secret, keeping only its first characters and length."""
    return f"{str(value)[:4]}... ({len(str(value))} chars)" if value else "MISSING"


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


async def capture_auth(page: Page) -> tuple[dict, dict]:
    """Reload the homepage and capture the auth response and request headers."""
    if not page.url.startswith(HOME_URL):
        await page.goto(HOME_URL, wait_until="domcontentloaded")
        await page.wait_for_timeout(INITIAL_WAIT_MS)

    def is_auth_response(response):
        return (
            response.request.method == "POST"
            and response.request.url.split("?")[0] == AUTH_URL
        )

    logger.info("Reloading Saudia homepage to capture the auth call...")
    async with page.expect_response(
        is_auth_response, timeout=TIMEOUT_S * 1000
    ) as response_info:
        await page.reload(wait_until="domcontentloaded")
    response = await response_info.value
    if not response.ok:
        raise RuntimeError(f"Authentication returned HTTP {response.status}")
    body = await response.json()
    headers = await response.request.all_headers()
    logger.info("[AUTH] HTTP %s, JSON captured", response.status)
    return body, headers


async def open_target_website(page: Page, search: dict, index: int, output_root: Path) -> None:
    """Capture per-search authentication, then request and save results."""
    auth_data, auth_headers = await capture_auth(page)
    tokens = {
        "x-d-token": auth_headers.get("x-d-token"),
        "access_token": auth_data.get("access_token"),
        "session_id": auth_data.get("session_id"),
    }
    if not all(tokens.values()):
        raise RuntimeError("Auth data incomplete; search cannot proceed")

    logger.info(
        "[%s] Authenticated: x-d-token=%s, access_token=%s, session_id=%s",
        index, mask(tokens["x-d-token"]), mask(tokens["access_token"]),
        mask(tokens["session_id"]),
    )
    output_dir = output_root / f"{index:03d}_{search['origin']}_{search['destination']}"
    save_json(output_dir / "tokens.json", tokens)
    await search_air_bounds(page, tokens, search, output_dir)


def build_headers(tokens: dict) -> dict:
    return {
        "accept": "application/json",
        "accept-language": "en-US,en;q=0.9,ar-EG;q=0.8,ar;q=0.7",
        "authorization": f"Bearer {tokens['access_token']}",
        "content-type": "application/json",
        "origin": "https://www.saudia.com",
        "platform": "Web",
        "priority": "u=1, i",
        "referer": HOME_URL,
        "saa-session-id": tokens["session_id"],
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
        "x-d-token": tokens["x-d-token"],
    }


def build_payload(search: dict) -> dict:
    def itinerary(origin: str, destination: str, departure: date, requested: bool) -> dict:
        result = {
            "originLocationCode": origin,
            "destinationLocationCode": destination,
            "departureDateTime": f"{departure.isoformat()}T00:00:00.000",
            "isRequestedBound": requested,
        }
        if search.get("return_date") is None:
            result["directFlights"] = False
        return result

    itineraries = [
        itinerary(search["origin"], search["destination"], search["departure"], True)
    ]
    if search.get("return_date") is not None:
        itineraries.append(
            itinerary(search["destination"], search["origin"], search["return_date"], False)
        )

    if "travelers" in search:
        travelers = search["travelers"]
    else:
        passenger_counts = search.get("passenger_counts")
        if passenger_counts is not None:
            travelers = [
                {"passengerTypeCode": passenger_type}
                for passenger_type, count in passenger_counts.items()
                for _ in range(count)
            ]
        else:
            passengers = search.get("passengers")
            if isinstance(passengers, list):
                travelers = passengers
            else:
                passenger_count = search.get(
                    "passenger_count",
                    passengers if passengers is not None else search.get("adults", 1),
                )
                travelers = [{"passengerTypeCode": "ADT"} for _ in range(passenger_count)]

    return {
        "region": search.get("region", "KSA"),
        "fromRegion": search.get("from_region", search.get("fromRegion", "KSA")),
        "toRegion": search.get("to_region", search.get("toRegion", "KSA")),
        "airBoundsSearchInputs": {
            "itineraries": itineraries,
            "travelers": travelers,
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
            "pointOfSale": search.get("point_of_sale", search.get("pointOfSale", "SA")),
            "currencyCode": search.get("currency", search.get("currencyCode", "SAR")),
            "language": search.get("language", "EN"),
        },
    }


async def search_air_bounds(page: Page, tokens: dict, search: dict, output_dir: Path) -> None:
    logger.info(
        "Searching %s -> %s for %s", search["origin"], search["destination"],
        search["departure"].isoformat(),
    )
    response = await page.context.request.post(
        SEARCH_URL,
        params={
            "guestOfficeId": search.get(
                "guest_office_id", search.get("guestOfficeId", "JEDSV08AA")
            ),
            "lang": search.get("api_language", search.get("lang", "en-SA")),
        },
        headers=build_headers(tokens),
        data=json.dumps(build_payload(search)),
        timeout=TIMEOUT_S * 1000,
    )
    try:
        body = await response.json()
    except ValueError as error:
        raise RuntimeError(f"Search returned HTTP {response.status} with non-JSON response") from error
    raw_path = output_dir / "saudia_raw_response.json"
    processed_path = output_dir / "processed_flights.json"
    save_json(raw_path, body)
    if not response.ok:
        raise RuntimeError(f"Search returned HTTP {response.status}; response saved to {raw_path}")
    process_flights.process_response(body, processed_path)
    logger.info("[SAVED] %s and %s", raw_path, processed_path)


async def run_searches(pages: list[Page], searches: list[dict]) -> None:
    if len(pages) != len(searches):
        raise ValueError("Each search requires exactly one page")
    output_root = DATA_DIR / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    results = await asyncio.gather(
        *(open_target_website(page, search, index, output_root)
          for index, (page, search) in enumerate(zip(pages, searches), 1)),
        return_exceptions=True,
    )
    failures = []
    for index, result in enumerate(results, 1):
        if isinstance(result, BaseException):
            logger.error("Search %s failed: %s", index, result)
            failures.append(index)
    if failures:
        raise RuntimeError(f"Searches failed: {failures}")
