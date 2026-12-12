#!/usr/bin/env python3
"""HKG -> Japan (FUK, KIX, NRT, HND) 3-Month Cheapest Direct Flight Finder.

Fetches nonstop round-trip economy fares (1 adult, HKD) for 5-8 day trips
over the next 90 days via Google Flights (using the `flights` / `fli` library),
writes structured JSON to `public/data.json`, and builds `public/index.html`.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fli.models import (
    Airport,
    FlightSearchFilters,
    FlightSegment,
    MaxStops,
    PassengerInfo,
    SeatType,
    SortBy,
    TripType,
)
from fli.search import SearchFlights
from fli.search._tfs import build_tfs, page_url

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("hkg-japan-flights")

# Suppress verbose per-date warnings from fli internals
logging.getLogger("fli").setLevel(logging.ERROR)

HKT = timezone(timedelta(hours=8))

ORIGIN_CODE = "HKG"
ORIGIN_AIRPORT = Airport.HKG

DESTINATIONS: dict[str, dict[str, Any]] = {
    "FUK": {
        "code": "FUK",
        "airport": Airport.FUK,
        "city_zh": "福岡",
        "airport_zh": "福岡機場",
        "region_zh": "九州",
        "accent": "#0ea5e9",
    },
    "KIX": {
        "code": "KIX",
        "airport": Airport.KIX,
        "city_zh": "大阪",
        "airport_zh": "關西國際機場",
        "region_zh": "關西",
        "accent": "#f97316",
    },
    "NRT": {
        "code": "NRT",
        "airport": Airport.NRT,
        "city_zh": "東京 (成田)",
        "airport_zh": "成田國際機場",
        "region_zh": "關東",
        "accent": "#8b5cf6",
    },
    "HND": {
        "code": "HND",
        "airport": Airport.HND,
        "city_zh": "東京 (羽田)",
        "airport_zh": "羽田機場",
        "region_zh": "關東",
        "accent": "#ec4899",
    },
}

DURATIONS = [5, 6, 7, 8]
CURRENCY = "HKD"
LANGUAGE = "zh-HK"
COUNTRY = "HK"

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT_DIR / "public"
DATA_JSON_PATH = PUBLIC_DIR / "data.json"
INDEX_HTML_PATH = PUBLIC_DIR / "index.html"
TEMPLATE_HTML_PATH = ROOT_DIR / "scripts" / "template.html"


def build_filters(dest_airport: Airport, depart_str: str, return_str: str) -> FlightSearchFilters:
    """Create a nonstop round-trip economy search filter for 1 adult."""
    return FlightSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[ORIGIN_AIRPORT, 0]],
                arrival_airport=[[dest_airport, 0]],
                travel_date=depart_str,
            ),
            FlightSegment(
                departure_airport=[[dest_airport, 0]],
                arrival_airport=[[ORIGIN_AIRPORT, 0]],
                travel_date=return_str,
            ),
        ],
        stops=MaxStops.NON_STOP,
        seat_type=SeatType.ECONOMY,
        trip_type=TripType.ROUND_TRIP,
        sort_by=SortBy.CHEAPEST,
    )


def fetch_one_pair(dest_code: str, depart_date: date, duration: int) -> dict[str, Any] | None:
    """Fetch the cheapest nonstop round-trip option for a single (dest, depart, duration)."""
    dest_info = DESTINATIONS[dest_code]
    return_date = depart_date + timedelta(days=duration)
    depart_str = depart_date.isoformat()
    return_str = return_date.isoformat()

    filters = build_filters(dest_info["airport"], depart_str, return_str)
    searcher = SearchFlights()

    try:
        flights = searcher._fetch_flights(
            filters,
            currency=CURRENCY,
            language=LANGUAGE,
            country=COUNTRY,
            capture_session=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Failed %s %s (%dd): %s", dest_code, depart_str, duration, exc)
        return None

    if not flights:
        return None

    # Filter flights with valid positive price and pick the cheapest
    priced = [f for f in flights if f.price is not None and f.price > 0]
    if not priced:
        return None

    cheapest = min(priced, key=lambda f: f.price)
    first_leg = cheapest.legs[0] if cheapest.legs else None

    airline_code = ""
    flight_no = ""
    dep_time = ""
    arr_time = ""
    if first_leg is not None:
        airline_code = getattr(first_leg.airline, "name", "").lstrip("_")
        fn = (first_leg.flight_number or "").strip()
        flight_no = f"{airline_code} {fn}".strip() if fn else airline_code
        if first_leg.departure_datetime:
            dep_time = first_leg.departure_datetime.strftime("%H:%M")
        if first_leg.arrival_datetime:
            arr_time = first_leg.arrival_datetime.strftime("%H:%M")

    airline_name = cheapest.primary_airline_name or (
        getattr(cheapest.primary_airline, "value", "") if cheapest.primary_airline else airline_code
    )

    booking_url = page_url(build_tfs(filters), CURRENCY, LANGUAGE, COUNTRY)

    return {
        "dest": dest_code,
        "depart_date": depart_str,
        "return_date": return_str,
        "duration": duration,
        "price": int(round(cheapest.price)),
        "airline": airline_name or "未知航空",
        "airline_code": airline_code,
        "flight_no": flight_no,
        "dep_time": dep_time,
        "arr_time": arr_time,
        "flight_minutes": int(cheapest.duration) if cheapest.duration else None,
        "url": booking_url,
    }


def render_html(payload: dict[str, Any]) -> None:
    """Inject payload JSON into template.html and write public/index.html."""
    if not TEMPLATE_HTML_PATH.exists():
        logger.warning("Template not found at %s; skipping HTML render.", TEMPLATE_HTML_PATH)
        return

    template = TEMPLATE_HTML_PATH.read_text(encoding="utf-8")
    embedded_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Escape </script> if it ever appeared in strings
    embedded_json = embedded_json.replace("</", "<\\/")

    placeholder = "/*__FLIGHT_DATA_PLACEHOLDER__*/"
    if placeholder not in template:
        raise RuntimeError(f"Placeholder {placeholder!r} not found in {TEMPLATE_HTML_PATH}")

    rendered = template.replace(placeholder, f"window.__FLIGHT_DATA__ = {embedded_json};")
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    INDEX_HTML_PATH.write_text(rendered, encoding="utf-8")
    logger.info("Rendered HTML dashboard -> %s", INDEX_HTML_PATH)


def run_scrape(days: int, max_workers: int, destinations: list[str], durations: list[int]) -> dict[str, Any]:
    """Execute concurrent flight price sweep and return the structured dataset."""
    now_hkt = datetime.now(HKT)
    start_date = now_hkt.date() + timedelta(days=1)
    end_date = start_date + timedelta(days=days - 1)

    tasks: list[tuple[str, date, int]] = []
    for dest_code in destinations:
        for offset in range(days):
            dep = start_date + timedelta(days=offset)
            for dur in durations:
                tasks.append((dest_code, dep, dur))

    total_tasks = len(tasks)
    logger.info(
        "Starting sweep: %d queries (%s | %s to %s | durations %s | workers=%d)",
        total_tasks,
        ",".join(destinations),
        start_date.isoformat(),
        end_date.isoformat(),
        durations,
        max_workers,
    )

    t0 = time.monotonic()
    deals: list[dict[str, Any]] = []
    completed = 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(fetch_one_pair, dest_code, dep, dur): (dest_code, dep, dur)
            for dest_code, dep, dur in tasks
        }
        for fut in as_completed(future_map):
            completed += 1
            try:
                result = fut.result()
                if result is not None:
                    deals.append(result)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Task error: %s", exc)

            if completed % 100 == 0 or completed == total_tasks:
                elapsed = time.monotonic() - t0
                logger.info(
                    "Progress: %d/%d (%.0f%%) | deals found: %d | elapsed: %.1fs",
                    completed,
                    total_tasks,
                    completed / total_tasks * 100,
                    len(deals),
                    elapsed,
                )

    elapsed_total = round(time.monotonic() - t0, 1)

    # Sort all deals cheapest first, then earliest departure date
    deals.sort(key=lambda d: (d["price"], d["depart_date"], d["duration"]))

    # Build destination summaries
    dest_summaries: dict[str, dict[str, Any]] = {}
    for code in destinations:
        info = DESTINATIONS[code]
        code_deals = [d for d in deals if d["dest"] == code]
        prices = [d["price"] for d in code_deals]
        dest_summaries[code] = {
            "code": code,
            "city_zh": info["city_zh"],
            "airport_zh": info["airport_zh"],
            "region_zh": info["region_zh"],
            "accent": info["accent"],
            "deal_count": len(code_deals),
            "min_price": min(prices) if prices else None,
            "avg_price": int(round(sum(prices) / len(prices))) if prices else None,
            "cheapest": code_deals[0] if code_deals else None,
        }

    return {
        "generated_at_hkt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "generated_at_iso": now_hkt.isoformat(),
        "origin": ORIGIN_CODE,
        "currency": CURRENCY,
        "window": {
            "from": start_date.isoformat(),
            "to": end_date.isoformat(),
            "days": days,
            "durations": durations,
        },
        "stats": {
            "total_queries": total_tasks,
            "succeeded_deals": len(deals),
            "coverage_pct": round(len(deals) / total_tasks * 100, 1) if total_tasks else 0.0,
            "elapsed_seconds": elapsed_total,
        },
        "destinations": dest_summaries,
        "deals": deals,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch cheapest HKG -> Japan direct flights.")
    parser.add_argument("--days", type=int, default=90, help="Number of departure days to scan (default: 90)")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent worker threads (default: 8)")
    parser.add_argument(
        "--destinations",
        type=str,
        default="FUK,KIX,NRT,HND",
        help="Comma-separated destination IATA codes (default: FUK,KIX,NRT,HND)",
    )
    parser.add_argument(
        "--durations",
        type=str,
        default="5,6,7,8",
        help="Comma-separated trip lengths in days (default: 5,6,7,8)",
    )
    args = parser.parse_args()

    dest_list = [d.strip().upper() for d in args.destinations.split(",") if d.strip()]
    for code in dest_list:
        if code not in DESTINATIONS:
            logger.error("Unsupported destination code: %s", code)
            return 1

    dur_list = [int(x.strip()) for x in args.durations.split(",") if x.strip()]

    payload = run_scrape(
        days=args.days,
        max_workers=args.workers,
        destinations=dest_list,
        durations=dur_list,
    )

    # Protect against catastrophic network failure wiping out previous good data
    min_acceptable = max(1, int(payload["stats"]["total_queries"] * 0.05))
    if len(payload["deals"]) < min_acceptable:
        if DATA_JSON_PATH.exists():
            logger.error(
                "Only %d deals fetched (< %d threshold). Preserving existing %s.",
                len(payload["deals"]),
                min_acceptable,
                DATA_JSON_PATH,
            )
            return 1
        logger.warning("Low deal count (%d), writing anyway since no previous data exists.", len(payload["deals"]))

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    DATA_JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Saved JSON data -> %s (%d deals)", DATA_JSON_PATH, len(payload["deals"]))

    render_html(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
