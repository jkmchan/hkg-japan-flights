#!/usr/bin/env python3
"""Fetch Greater Bay Airlines (大灣區航空) discounted FLIGHT sales only.

Discovers `/hk/zh_HK/offers/promotions/*.html` from GBA's official Hong Kong
homepage, filters strictly to genuine flight-ticket sales (excluding hotels,
cakes, boarding-pass perks, ferry links, and domestic-helper baggage offers),
and extracts structured flight deal fields:
  - discount badge (e.g. 88折 / 85折 / HKD fare)
  - discounted destinations (with Japan tags)
  - round-trip / one-way coverage
  - booking period & travel period
  - promo code(s)
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("gba-flights")

HKT = timezone(timedelta(hours=8))
GBA_BASE = "https://www.greaterbay-airlines.com"
GBA_HOME_URL = f"{GBA_BASE}/hk/zh_HK.html"

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT_DIR / "public"
GBA_JSON_PATH = PUBLIC_DIR / "gba.json"

EXCLUDE_KEYWORDS = (
    "terms-and-conditions",
    "boarding-pass",
    "登機證",
    "酒店",
    "hotel",
    "marriott",
    "langham",
    "cake",
    "蛋糕",
    "air-link",
    "經港飛",
    "渡輪",
    "coupon-landing-page",
    "僱傭",
    "僱員",
    "extra-baggage",
    "baggage",
)

JAPAN_DESTS = (
    "東京", "成田", "羽田", "大阪", "福岡", "札幌", "北海道",
    "沖繩", "仙台", "德島", "米子", "名古屋", "日本", "東北亞",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
}


def fetch_html(url: str) -> str:
    req = Request(url, headers=HEADERS)
    with urlopen(req, timeout=25) as resp:
        return resp.read().decode("utf-8", errors="replace")


def extract_clean_lines(page_html: str) -> list[str]:
    """Extract clean readable lines from the promo section before the booking widget."""
    s = re.sub(r"<script[^>]*>.*?</script>", " ", page_html, flags=re.S | re.I)
    s = re.sub(r"<style[^>]*>.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r'data-cmp-data-layer="[^"]*"', " ", s, flags=re.S | re.I)
    m = re.search(r"<main[^>]*>(.*?)</main>", s, flags=re.S | re.I)
    body = m.group(1) if m else s
    text = html.unescape(re.sub(r"<[^>]+>", "\n", body))
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines() if l.strip()]

    # Stop before the embedded flight booking widget ("選擇座位類型" / "預訂航班")
    trimmed: list[str] = []
    for l in lines:
        if l in ("選擇座位類型", "預訂航班", "多城市"):
            break
        if l in ("繁體中文", "English", "简体中文", "優惠"):
            continue
        trimmed.append(l)
    return trimmed


def extract_field(lines: list[str], labels: tuple[str, ...]) -> str:
    """Find a value matching `Label：value` either on the same line or the next line."""
    for i, line in enumerate(lines):
        for lbl in labels:
            if lbl in line:
                parts = re.split(r"[：:]", line, maxsplit=1)
                if len(parts) == 2 and parts[1].strip():
                    return parts[1].strip().rstrip("^")
                if i + 1 < len(lines):
                    return lines[i + 1].strip().rstrip("^")
    return ""


def parse_destinations(raw: str) -> list[dict[str, Any]]:
    """Split a Chinese destination string like '大阪、福岡及沖繩' into structured chips."""
    if not raw:
        return []
    cleaned = re.sub(r"[（(][^）)]*[）)]", "", raw)
    tokens = re.split(r"[、,，/及和與\s]+", cleaned)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tok in tokens:
        t = tok.strip(" 。.；;")
        if not t or len(t) > 12 or t in ("香港", "從香港出發", "往返", "單程", "來回"):
            continue
        t = re.sub(r"^香港至", "", t)
        if t and t not in seen:
            seen.add(t)
            result.append({
                "name": t,
                "is_japan": any(jp in t for jp in JAPAN_DESTS),
            })
    return result


def extract_promo_codes(lines: list[str]) -> list[str]:
    joined = "\n".join(lines)
    codes: list[str] = []
    patterns = [
        r"【([A-Z0-9]{4,16})】",
        r"「([A-Z0-9]{4,16})」",
        r"(?:優惠碼|推廣碼|優惠券碼|折扣碼|Promo\s*Code)[^A-Za-z0-9]{0,16}([A-Z0-9]{4,16})",
    ]
    blacklist = {"HTTPS", "HTML", "HKD", "CITI", "VISA"}
    for pat in patterns:
        for m in re.finditer(pat, joined, flags=re.I):
            c = m.group(1).strip().upper()
            if c not in blacklist and len(c) >= 5 and any(ch.isdigit() for ch in c):
                if c not in codes:
                    codes.append(c)
    return codes[:3]


def extract_discount_badge(title: str, lines: list[str]) -> str:
    joined = title + " " + " ".join(lines[:10])
    m = re.search(r"(\d{1,2}\s*折)", joined)
    if m:
        return m.group(1).replace(" ", "")
    m2 = re.search(r"(?:HKD|HK\$)\s*(\d[\d,]*)", joined)
    if m2:
        return f"HK${m2.group(1)} 起"
    return "限時特價"


def scrape_gba_flight_sales() -> dict[str, Any]:
    now_hkt = datetime.now(HKT)
    home_html = fetch_html(GBA_HOME_URL)

    raw_links = re.findall(
        r'href="((?:https://www\.greaterbay-airlines\.com)?/hk/zh_HK/offers/promotions/[^"?#]+\.html)"',
        home_html,
    )
    seen: set[str] = set()
    candidate_urls: list[str] = []
    for link in raw_links:
        if any(ex in link.lower() for ex in EXCLUDE_KEYWORDS):
            continue
        full = link if link.startswith("http") else f"{GBA_BASE}{link}"
        if full not in seen:
            seen.add(full)
            candidate_urls.append(full)

    flight_sales: list[dict[str, Any]] = []
    for url in candidate_urls:
        slug = url.rsplit("/", 1)[-1].replace(".html", "")
        try:
            page_html = fetch_html(url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to fetch %s: %s", url, exc)
            continue

        t_match = re.search(r"<title[^>]*>(.*?)</title>", page_html, flags=re.S | re.I)
        raw_title = html.unescape(t_match.group(1)).strip() if t_match else slug
        title = re.split(r"\s*\|\s*大灣區航空", raw_title)[0].strip()

        # Strict flight-ticket sale filter
        check_str = f"{title} {slug}".lower()
        if any(ex in check_str for ex in EXCLUDE_KEYWORDS):
            continue
        if not any(k in check_str for k in ("機票", "sale", "航點", "特價", "快閃", "折")):
            continue

        lines = extract_clean_lines(page_html)
        roundtrip_raw = extract_field(lines, ("來回航班", "往返機票"))
        oneway_raw = extract_field(lines, ("單程航班",))
        all_dest_raw = extract_field(lines, ("優惠航點", "適用旅遊目的地", "適用航點", "精選航點"))

        dests = parse_destinations(all_dest_raw or f"{roundtrip_raw} {oneway_raw}")
        booking_period = extract_field(lines, ("優惠日期", "指定預訂期", "預訂日期", "預訂期"))
        travel_period = extract_field(lines, ("適用旅遊日期", "旅遊日期"))
        blackout = extract_field(lines, ("不適用日期",))
        codes = extract_promo_codes(lines)
        badge = extract_discount_badge(title, lines)

        trip_types: list[str] = []
        if roundtrip_raw or "來回" in title or "往返" in " ".join(lines[:6]):
            trip_types.append("來回")
        if oneway_raw or "單程" in title:
            trip_types.append("單程")

        flight_sales.append({
            "slug": slug,
            "title": title,
            "url": url,
            "discount": badge,
            "trip_types": trip_types or ["來回 / 單程"],
            "roundtrip_routes": roundtrip_raw,
            "oneway_routes": oneway_raw,
            "destinations": dests,
            "has_japan": any(d["is_japan"] for d in dests),
            "booking_period": booking_period,
            "travel_period": travel_period,
            "blackout_dates": blackout,
            "promo_codes": codes,
        })

    return {
        "fetched_at_hkt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "fetched_at_iso": now_hkt.isoformat(),
        "source_url": GBA_HOME_URL,
        "total_sales": len(flight_sales),
        "sales": flight_sales,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Greater Bay Airlines discounted flight sales.")
    parser.add_argument("--no-render", action="store_true", help="Only write public/gba.json without rendering HTML")
    args = parser.parse_args()

    try:
        payload = scrape_gba_flight_sales()
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch GBA flight sales: %s", exc)
        return 1

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    GBA_JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Saved GBA flight sales -> %s (%d flight sales)", GBA_JSON_PATH, payload["total_sales"])

    if not args.no_render:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fetch_hxciting
        fetch_hxciting.render_combined_html()

    return 0


if __name__ == "__main__":
    sys.exit(main())
