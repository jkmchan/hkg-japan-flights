#!/usr/bin/env python3
"""HKG -> Japan (FUK, KIX, NRT, HND) 3-Month Cheapest Direct Flight Finder.

Uses SerpApi's `google_flights_calendar` engine to fetch nonstop round-trip
economy fares (1 adult, HKD) for 5-8 day trips over the next 90 days.

Quota-friendly free-tier design (SerpApi Free = 250 searches/month):
  - `--mode auto` (default for daily schedule):
      Odd days of month  -> scans 5 & 7 day trips across 4 airports (8 calls)
      Even days of month -> scans 6 & 8 day trips across 4 airports (8 calls)
      Merges fresh results with the other pair of durations from the existing
      `public/data.json`, pruning past dates.
      8 calls/day x 30 days = 240 calls/month (fits inside 250 free/month!).
  - `--mode full`:
      Scans all 4 durations (5, 6, 7, 8) across all 4 airports (16 calls).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("hkg-japan-flights")

HKT = timezone(timedelta(hours=8))

ORIGIN_CODE = "HKG"
SERPAPI_ENDPOINT = "https://serpapi.com/search.json"

DESTINATIONS: dict[str, dict[str, Any]] = {
    "FUK": {
        "code": "FUK",
        "city_zh": "福岡",
        "airport_zh": "福岡機場",
        "region_zh": "九州",
        "accent": "#0ea5e9",
    },
    "KIX": {
        "code": "KIX",
        "city_zh": "大阪",
        "airport_zh": "關西國際機場",
        "region_zh": "關西",
        "accent": "#f97316",
    },
    "NRT": {
        "code": "NRT",
        "city_zh": "東京 (成田)",
        "airport_zh": "成田國際機場",
        "region_zh": "關東",
        "accent": "#8b5cf6",
    },
    "HND": {
        "code": "HND",
        "city_zh": "東京 (羽田)",
        "airport_zh": "羽田機場",
        "region_zh": "關東",
        "accent": "#ec4899",
    },
}

ALL_DURATIONS = [5, 6, 7, 8]
CURRENCY = "HKD"
HL = "zh-tw"
GL = "hk"

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT_DIR / "public"
DATA_JSON_PATH = PUBLIC_DIR / "data.json"
INDEX_HTML_PATH = PUBLIC_DIR / "index.html"
TEMPLATE_HTML_PATH = ROOT_DIR / "scripts" / "template.html"


def build_google_flights_url(dest_code: str, depart_str: str, return_str: str) -> str:
    """Build a direct Google Flights search URL for a nonstop round-trip in HKD."""
    query = f"Flights to {dest_code} from {ORIGIN_CODE} on {depart_str} through {return_str} nonstop"
    return (
        f"https://www.google.com/travel/flights?q={quote_plus(query)}"
        f"&curr={CURRENCY}&hl=zh-HK&gl=HK"
    )


def parse_price(raw_item: dict[str, Any]) -> int | None:
    """Extract an integer HKD price from a SerpApi calendar item."""
    for key in ("extracted_price", "price"):
        val = raw_item.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(round(val))
        if isinstance(val, str):
            digits = re.sub(r"[^\d.]", "", val)
            if digits:
                try:
                    num = float(digits)
                    if num > 0:
                        return int(round(num))
                except ValueError:
                    pass
    return None


def fetch_calendar_for_route(
    api_key: str,
    dest_code: str,
    duration: int,
    start_date: date,
    end_date: date,
    session: requests.Session,
) -> list[dict[str, Any]]:
    """Call SerpApi google_flights_calendar for one (dest, duration) across [start_date, end_date]."""
    params = {
        "engine": "google_flights_calendar",
        "api_key": api_key,
        "departure_id": ORIGIN_CODE,
        "arrival_id": dest_code,
        "type": "1",              # 1 = Round trip
        "stops": "1",             # 1 = Nonstop only
        "travel_class": "1",      # 1 = Economy
        "adults": "1",
        "round_trip_days": str(duration),
        "date_range_start": start_date.isoformat(),
        "date_range_end": end_date.isoformat(),
        "currency": CURRENCY,
        "hl": HL,
        "gl": GL,
    }

    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            resp = session.get(SERPAPI_ENDPOINT, params=params, timeout=45)
            resp.raise_for_status()
            body = resp.json()
            if "error" in body:
                raise RuntimeError(f"SerpApi error: {body['error']}")

            raw_prices = body.get("prices") or body.get("calendar") or []
            deals: list[dict[str, Any]] = []
            for item in raw_prices:
                if not isinstance(item, dict):
                    continue
                dep = item.get("outbound_date") or item.get("departure_date") or item.get("date")
                if not dep or not isinstance(dep, str):
                    continue
                try:
                    dep_dt = date.fromisoformat(dep[:10])
                except ValueError:
                    continue
                if dep_dt < start_date or dep_dt > end_date:
                    continue

                ret = item.get("return_date")
                if not ret or not isinstance(ret, str):
                    ret = (dep_dt + timedelta(days=duration)).isoformat()
                else:
                    ret = ret[:10]

                price = parse_price(item)
                if price is None:
                    continue

                is_low = bool(item.get("low_price") or item.get("is_lowest_price"))
                deals.append({
                    "dest": dest_code,
                    "depart_date": dep[:10],
                    "return_date": ret,
                    "duration": duration,
                    "price": price,
                    "low_price": is_low,
                    "airline": "Google Flights 直航最低價",
                    "airline_code": "",
                    "flight_no": "超值低價" if is_low else "直航來回",
                    "dep_time": "",
                    "arr_time": "",
                    "flight_minutes": None,
                    "url": build_google_flights_url(dest_code, dep[:10], ret),
                })

            logger.info(
                "Fetched %s (%d days): %d dated fares",
                dest_code,
                duration,
                len(deals),
            )
            return deals
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            logger.warning(
                "Attempt %d/3 failed for %s (%dd): %s",
                attempt,
                dest_code,
                duration,
                exc,
            )
            if attempt < 3:
                time.sleep(2 * attempt)

    logger.error("Giving up on %s (%dd): %s", dest_code, duration, last_err)
    return []


def load_existing_deals(min_depart_date: date, max_depart_date: date) -> list[dict[str, Any]]:
    """Load valid non-expired deals from existing public/data.json for smart rotation merging."""
    if not DATA_JSON_PATH.exists():
        return []
    try:
        old = json.loads(DATA_JSON_PATH.read_text(encoding="utf-8"))
        kept: list[dict[str, Any]] = []
        for d in old.get("deals", []):
            dep = d.get("depart_date")
            if not dep:
                continue
            try:
                dep_dt = date.fromisoformat(dep[:10])
            except ValueError:
                continue
            if min_depart_date <= dep_dt <= max_depart_date:
                kept.append(d)
        return kept
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load existing data.json for merge: %s", exc)
        return []


def render_html(payload: dict[str, Any]) -> None:
    """Inject flight + HXciting JSON into template.html and write public/index.html."""
    if not TEMPLATE_HTML_PATH.exists():
        logger.warning("Template not found at %s; skipping HTML render.", TEMPLATE_HTML_PATH)
        return

    template = TEMPLATE_HTML_PATH.read_text(encoding="utf-8")
    embedded_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    hxciting_path = PUBLIC_DIR / "hxciting.json"
    hxciting_payload: dict[str, Any] = {}
    if hxciting_path.exists():
        try:
            hxciting_payload = json.loads(hxciting_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read hxciting.json: %s", exc)
    hxciting_json = json.dumps(hxciting_payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    placeholder = "/*__FLIGHT_DATA_PLACEHOLDER__*/"
    if placeholder not in template:
        raise RuntimeError(f"Placeholder {placeholder!r} not found in {TEMPLATE_HTML_PATH}")

    injected = (
        f"window.__FLIGHT_DATA__ = {embedded_json};\n"
        f"    window.__HXCITING_DATA__ = {hxciting_json};"
    )
    rendered = template.replace(placeholder, injected)
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    INDEX_HTML_PATH.write_text(rendered, encoding="utf-8")
    logger.info("Rendered HTML dashboard -> %s", INDEX_HTML_PATH)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch cheapest HKG -> Japan direct flights via SerpApi.")
    parser.add_argument("--days", type=int, default=90, help="Number of departure days to scan (default: 90)")
    parser.add_argument(
        "--mode",
        choices=["auto", "full"],
        default="auto",
        help="auto = odd/even duration rotation (8 calls/day, fits 250/mo free tier); full = all 5-8 days (16 calls)",
    )
    parser.add_argument(
        "--destinations",
        type=str,
        default="FUK,KIX,NRT,HND",
        help="Comma-separated destination IATA codes (default: FUK,KIX,NRT,HND)",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default=None,
        help="SerpApi API key (defaults to SERPAPI_API_KEY env var)",
    )
    args = parser.parse_args()

    api_key = (args.api_key or os.environ.get("SERPAPI_API_KEY") or "").strip()
    if not api_key:
        logger.error("Missing SERPAPI_API_KEY environment variable (or --api-key).")
        return 1

    dest_list = [d.strip().upper() for d in args.destinations.split(",") if d.strip()]
    for code in dest_list:
        if code not in DESTINATIONS:
            logger.error("Unsupported destination code: %s", code)
            return 1

    now_hkt = datetime.now(HKT)
    start_date = now_hkt.date() + timedelta(days=1)
    end_date = start_date + timedelta(days=args.days - 1)

    if args.mode == "full":
        durations_to_fetch = list(ALL_DURATIONS)
    else:
        # Odd day of month -> [5, 7], Even day -> [6, 8] (8 calls/day = 240/month)
        durations_to_fetch = [5, 7] if (now_hkt.day % 2 == 1) else [6, 8]

    logger.info(
        "Starting SerpApi calendar sweep (mode=%s): dests=%s | durations=%s | %s to %s (%d API calls)",
        args.mode,
        ",".join(dest_list),
        durations_to_fetch,
        start_date.isoformat(),
        end_date.isoformat(),
        len(dest_list) * len(durations_to_fetch),
    )

    t0 = time.monotonic()
    fresh_deals: list[dict[str, Any]] = []
    api_calls_ok = 0
    total_api_calls = len(dest_list) * len(durations_to_fetch)

    with requests.Session() as session:
        for dest_code in dest_list:
            for dur in durations_to_fetch:
                batch = fetch_calendar_for_route(
                    api_key=api_key,
                    dest_code=dest_code,
                    duration=dur,
                    start_date=start_date,
                    end_date=end_date,
                    session=session,
                )
                if batch:
                    api_calls_ok += 1
                    fresh_deals.extend(batch)

    elapsed_total = round(time.monotonic() - t0, 1)

    if not fresh_deals:
        logger.error("No deals fetched from SerpApi. Preserving existing %s.", DATA_JSON_PATH)
        return 1

    # Merge with cached non-expired deals from durations not fetched today (when in auto mode)
    merged_map: dict[tuple[str, str, int], dict[str, Any]] = {}
    if args.mode == "auto":
        old_deals = load_existing_deals(start_date, end_date)
        for d in old_deals:
            if d.get("dest") in dest_list and d.get("duration") in ALL_DURATIONS:
                key = (d["dest"], d["depart_date"], int(d["duration"]))
                merged_map[key] = d

    # Fresh deals always overwrite cached ones
    for d in fresh_deals:
        key = (d["dest"], d["depart_date"], int(d["duration"]))
        merged_map[key] = d

    all_deals = list(merged_map.values())
    all_deals.sort(key=lambda d: (d["price"], d["depart_date"], d["duration"]))

    dest_summaries: dict[str, dict[str, Any]] = {}
    for code in dest_list:
        info = DESTINATIONS[code]
        code_deals = [d for d in all_deals if d["dest"] == code]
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

    expected_slots = len(dest_list) * args.days * len(ALL_DURATIONS)
    payload: dict[str, Any] = {
        "generated_at_hkt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "generated_at_iso": now_hkt.isoformat(),
        "origin": ORIGIN_CODE,
        "currency": CURRENCY,
        "source": "SerpApi Google Flights Calendar",
        "window": {
            "from": start_date.isoformat(),
            "to": end_date.isoformat(),
            "days": args.days,
            "durations": ALL_DURATIONS,
            "refreshed_durations": durations_to_fetch,
        },
        "stats": {
            "total_queries": total_api_calls,
            "succeeded_api_calls": api_calls_ok,
            "succeeded_deals": len(all_deals),
            "coverage_pct": round(len(all_deals) / expected_slots * 100, 1) if expected_slots else 0.0,
            "elapsed_seconds": elapsed_total,
        },
        "destinations": dest_summaries,
        "deals": all_deals,
    }

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    DATA_JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(
        "Saved JSON data -> %s (%d total deals, %d fresh, %d/%d API calls ok, %.1fs)",
        DATA_JSON_PATH,
        len(all_deals),
        len(fresh_deals),
        api_calls_ok,
        total_api_calls,
        elapsed_total,
    )

    render_html(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
