import json
from pathlib import Path

PRIORITY = ["NBASICE", "NFLEXE", "NBASICB", "NFLEXB"]


def process_response(raw: dict, output_path: Path) -> None:
    flights = raw["dictionaries"]["flight"]
    results = []

    for group in raw["data"]["airBoundGroups"]:
        bound = group["boundDetails"]
        segments = [flights[s["flightId"]] for s in bound["segments"]]
        seg_ids = [s["flightId"] for s in bound["segments"]]

        selected = None
        for code in PRIORITY:
            for fare in group["airBounds"]:
                quotas = {a["flightId"]: a.get("quota") for a in fare.get("availabilityDetails", [])}
                if (
                    fare["fareFamilyCode"] == code
                    and fare.get("status", {}).get("value") != "soldOut"
                    and all((quotas.get(i) or 0) > 0 for i in seg_ids)
                ):
                    selected = fare
                    break
            if selected:
                break

        price = selected["prices"]["totalPrices"][0] if selected else None
        results.append({
            "flightNumbers": [s["marketingAirlineCode"] + s["marketingFlightNumber"] for s in segments],
            "origin": bound["originLocationCode"],
            "destination": bound["destinationLocationCode"],
            "departure": segments[0]["departure"]["dateTime"],
            "arrival": segments[-1]["arrival"]["dateTime"],
            "price": {"total": price["total"], "currency": price["currencyCode"]} if price else None,
        })

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    with open("data/saudia_raw_response.json", encoding="utf-8") as f:
        raw_response = json.load(f)
    process_response(raw_response, Path("data/processed_flights.json"))
    print("Saved journeys to data/processed_flights.json")
