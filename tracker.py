"""Check flight prices for the trips in trips.yaml and save them to data/."""

import csv
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

HOME_TZ = ZoneInfo("America/New_York")
MONTHLY_LIMIT = 250
SAFETY_MARGIN = 10          # stop this many searches short of the limit
TWICE_DAILY_WINDOW = 14     # days before a trip when it's checked twice a day

DATA = Path("data")
PRICES_CSV = DATA / "prices.csv"
SEARCH_LOG_CSV = DATA / "search_log.csv"
RAW_DIR = Path("raw")       # uploaded as a debug artifact, never committed

PRICE_FIELDS = ["checked_at", "trip_id", "direction", "group", "airlines",
                "flight_numbers", "from", "to", "depart_time", "arrive_time",
                "stops", "duration_min", "price", "travelers"]
LOG_FIELDS = ["checked_at", "trip_id", "direction", "status", "note"]


def append_rows(path, fields, rows):
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerows(rows)


def searches_used_this_month(now):
    if not SEARCH_LOG_CSV.exists():
        return 0
    month = now.strftime("%Y-%m")
    with SEARCH_LOG_CSV.open() as f:
        return sum(1 for r in csv.DictReader(f)
                   if r["checked_at"].startswith(month) and r["status"] != "skipped")


def is_due(trip, today, run_kind):
    """Daily on the morning run; also the evening run inside the last 14 days."""
    last_day = trip.get("return_date") or trip["depart_date"]
    if today > last_day:
        return False
    if run_kind in ("manual", "morning"):
        return True
    return (trip["depart_date"] - today) <= timedelta(days=TWICE_DAILY_WINDOW)


def search(api_key, dep, arr, day, travelers, times):
    params = {
        "engine": "google_flights",
        "departure_id": dep,
        "arrival_id": arr,
        "outbound_date": day.isoformat(),
        "type": 2,                  # one way
        "adults": travelers,
        "currency": "USD",
        "hl": "en",
        "api_key": api_key,
    }
    if times:
        params["outbound_times"] = times
    r = requests.get("https://serpapi.com/search.json", params=params, timeout=60)
    if r.status_code in (401, 403):
        sys.exit("SerpApi rejected the API key (expired, wrong, or out of searches). "
                 "Check the SERPAPI_KEY secret and your SerpApi account.")
    r.raise_for_status()
    return r.json()


def parse_options(result):
    """Turn SerpApi's response into one flat row per itinerary."""
    rows = []
    for group in ("best_flights", "other_flights"):
        for opt in result.get(group, []):
            legs = opt.get("flights", [])
            if not legs or opt.get("price") is None:
                continue
            rows.append({
                "group": group.split("_")[0],
                "airlines": " + ".join(dict.fromkeys(l.get("airline", "?") for l in legs)),
                "flight_numbers": " ".join(l.get("flight_number", "") for l in legs),
                "from": legs[0]["departure_airport"]["id"],
                "to": legs[-1]["arrival_airport"]["id"],
                "depart_time": legs[0]["departure_airport"]["time"],
                "arrive_time": legs[-1]["arrival_airport"]["time"],
                "stops": len(legs) - 1,
                "duration_min": opt.get("total_duration", ""),
                "price": opt["price"],
            })
    return rows


def main():
    api_key = os.environ.get("SERPAPI_KEY")
    if not api_key:
        sys.exit("SERPAPI_KEY is not set. Add it as a GitHub Secret.")

    now = datetime.now(HOME_TZ)
    run_kind = os.environ.get("RUN_KIND") or ("morning" if now.hour < 15 else "evening")
    trips = yaml.safe_load(Path("trips.yaml").read_text())["trips"]
    DATA.mkdir(exist_ok=True)
    RAW_DIR.mkdir(exist_ok=True)

    stamp = now.isoformat(timespec="minutes")
    used = searches_used_this_month(now)
    print(f"Run: {run_kind}, {stamp}. Searches used this month: {used}/{MONTHLY_LIMIT}")

    for trip in trips:
        if not is_due(trip, now.date(), run_kind):
            print(f"- {trip['id']}: not due this run")
            continue

        legs = [("out", ",".join(trip["from"]), trip["to"], trip["depart_date"],
                 trip.get("outbound_times"))]
        if trip.get("return_date"):
            legs.append(("back", trip["to"], ",".join(trip["from"]), trip["return_date"],
                         trip.get("return_times")))

        if used + len(legs) > MONTHLY_LIMIT - SAFETY_MARGIN:
            print(f"- {trip['id']}: SKIPPED, monthly search budget nearly used")
            append_rows(SEARCH_LOG_CSV, LOG_FIELDS, [
                {"checked_at": stamp, "trip_id": trip["id"], "direction": d,
                 "status": "skipped", "note": "budget"} for d, *_ in legs])
            continue

        for direction, dep, arr, day, times in legs:
            result = search(api_key, dep, arr, day, trip["travelers"], times)
            used += 1
            result.pop("search_metadata", None)
            result.pop("search_parameters", None)
            (RAW_DIR / f"{trip['id']}_{direction}.json").write_text(json.dumps(result, indent=1))

            rows = parse_options(result)
            for row in rows:
                row.update(checked_at=stamp, trip_id=trip["id"], direction=direction,
                           travelers=trip["travelers"])
            append_rows(PRICES_CSV, PRICE_FIELDS, rows)
            note = result.get("error", "") if not rows else ""
            append_rows(SEARCH_LOG_CSV, LOG_FIELDS, [
                {"checked_at": stamp, "trip_id": trip["id"], "direction": direction,
                 "status": "ok", "note": note}])

            airlines = sorted({r["airlines"] for r in rows})
            cheapest = min((r["price"] for r in rows), default=None)
            print(f"- {trip['id']} {direction} {dep}->{arr}: {len(rows)} options, "
                  f"cheapest ${cheapest}, airlines: {', '.join(airlines) or 'none'} {note}")

    print(f"Searches used this month: {used}/{MONTHLY_LIMIT}")


if __name__ == "__main__":
    main()
