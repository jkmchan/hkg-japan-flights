#!/usr/bin/env python3
"""Fetch active promotions & promo codes from Greater Bay Airlines (大灣區航空).

Discovers all active `/hk/zh_HK/offers/promotions/*.html` links from the
official GBA Hong Kong homepage, fetches each promotion page, extracts
titles, promo codes, key dates/prices, and category tags, and writes
`public/gba.json` (using 0 SerpApi credits).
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
logger = logging.getLogger("gba-offers")

HKT = timezone(timedelta(hours=8))
GBA_BASE = "https://www.greaterbay-airlines.com"
GBA_HOME_URL = f"{GBA_BASE}/hk/zh_HK.html"
GBA_COUPON_URL = f"{GBA_BASE}/hk/zh_HK/offers/promotions/coupon-landing-page.html"

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT_DIR / "public"
GBA_JSON_PATH = PUBLIC_DIR / "gba.json"

SKIP_SLUGS = (
    "Coupon-General-Terms-and-Conditions",
    "terms-and-conditions",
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


def strip_html(raw: str) -> str:
    s = re.sub(r"<script[^>]*>.*?</script>", " ", raw, flags=re.S | re.I)
    s = re.sub(r"<style[^>]*>.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r'data-cmp-data-layer="[^"]*"', " ", s, flags=re.S | re.I)
    s = html.unescape(re.sub(r"<[^>]+>", "\n", s))
    return s


def classify_promo(title: str, slug: str) -> tuple[str, int]:
    """Return (category_zh, priority_order) so flight discounts appear first."""
    text = f"{title} {slug}".lower()
    if any(k in text for k in ("boarding-pass", "登機證", "酒店", "marriott", "langham", "住宿", "hotel")):
        return ("登機證 / 酒店優惠", 4)
    if any(k in text for k in ("citi", "visa", "master", "card", "卡", "銀行", "alipay", "payme")):
        return ("信用卡 / 支付優惠", 2)
    if "優惠券" in text or "coupon" in text:
        return ("優惠券中心", 2)
    if any(k in text for k in ("sale", "折", "機票", "flash", "快閃")):
        return ("機票限時折扣", 1)
    if any(k in text for k in ("baggage", "行李")):
        return ("免費/加購行李", 3)
    return ("其他推廣", 5)


def extract_promo_codes(text: str) -> list[str]:
    """Extract promotional codes mentioned near 優惠碼 / 推廣碼 / Promo Code."""
    codes: list[str] = []
    patterns = [
        r"(?:優惠碼|推廣碼|折扣碼|Promo\s*Code|Promotion\s*Code)[^A-Za-z0-9]{0,16}([A-Z0-9]{4,16})",
        r"「([A-Z0-9]{5,14})」",
        r"“([A-Z0-9]{5,14})”",
    ]
    blacklist = {"HTTPS", "HTML", "GBAAIR", "TERMS", "COVID", "VISA", "CITI", "HKD"}
    for pat in patterns:
        for m in re.finditer(pat, text, flags=re.I):
            code = m.group(1).strip().upper()
            # Real promo codes usually contain at least one digit or are >= 6 uppercase letters
            if code in blacklist or len(code) < 5:
                continue
            if any(ch.isdigit() for ch in code) or len(code) >= 6:
                if code not in codes:
                    codes.append(code)
    return codes[:5]


def extract_summary_and_dates(page_html: str) -> tuple[str, list[str], list[str]]:
    """Extract concise summary, date ranges, and HKD prices from main content."""
    main_m = re.search(r"<main[^>]*>(.*?)</main>", page_html, flags=re.S | re.I)
    body = main_m.group(1) if main_m else page_html
    text = strip_html(body)
    lines = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines()]
    lines = [
        l for l in lines
        if len(l) >= 8
        and not l.startswith(("繁體中文", "English", "简体中文", "主頁", "優惠", "更多", "http", "{", "<"))
        and "xdm:" not in l
    ]

    # Pick first 2 informative lines as summary
    summary_parts: list[str] = []
    for l in lines:
        if any(skip in l for skip in ("條款及細則", "私隱政策", "版權所有", "Cookie")):
            continue
        if l not in summary_parts:
            summary_parts.append(l)
        if len(summary_parts) >= 2:
            break
    summary = " ".join(summary_parts)
    if len(summary) > 180:
        summary = summary[:177] + "..."

    full_flat = " ".join(lines)
    # Extract Chinese date ranges like 2026年12月29日至2027年1月5日
    date_ranges = re.findall(
        r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*(?:至|-|–|~)\s*(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日",
        full_flat,
    )
    cleaned_dates: list[str] = []
    for dr in date_ranges:
        c = re.sub(r"\s+", "", dr).replace("至", " 至 ")
        if c not in cleaned_dates:
            cleaned_dates.append(c)

    prices = sorted(set(re.findall(r"(?:HKD|HK\$)\s*\d[\d,]*", full_flat)))
    return summary, cleaned_dates[:3], prices[:6]


def scrape_gba_promotions() -> dict[str, Any]:
    """Discover and parse all active Greater Bay Airlines promotions."""
    now_hkt = datetime.now(HKT)
    home_html = fetch_html(GBA_HOME_URL)

    # Discover all /hk/zh_HK/offers/promotions/*.html links
    raw_links = re.findall(r'href="((?:https://www\.greaterbay-airlines\.com)?/hk/zh_HK/offers/promotions/[^"?#]+\.html)"', home_html)
    seen: set[str] = set()
    promo_urls: list[str] = []
    for link in raw_links:
        if any(skip.lower() in link.lower() for skip in SKIP_SLUGS):
            continue
        full = link if link.startswith("http") else f"{GBA_BASE}{link}"
        if full not in seen:
            seen.add(full)
            promo_urls.append(full)

    logger.info("Discovered %d GBA promotion pages on homepage", len(promo_urls))

    promos: list[dict[str, Any]] = []
    for url in promo_urls:
        slug = url.rsplit("/", 1)[-1].replace(".html", "")
        try:
            page_html = fetch_html(url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to fetch %s: %s", url, exc)
            continue

        t_match = re.search(r"<title[^>]*>(.*?)</title>", page_html, flags=re.S | re.I)
        raw_title = html.unescape(t_match.group(1)).strip() if t_match else slug
        # Remove site suffix "| 大灣區航空..."
        clean_title = re.split(r"\s*\|\s*大灣區航空", raw_title)[0].strip()
        if not clean_title or clean_title == "優惠":
            clean_title = slug.replace("-", " ")

        category, priority = classify_promo(clean_title, slug)
        plain_all = strip_html(page_html)
        codes = extract_promo_codes(plain_all)
        summary, date_ranges, prices = extract_summary_and_dates(page_html)

        is_japan = any(
            k in (clean_title + " " + summary + " " + slug)
            for k in ("日本", "東京", "大阪", "福岡", "札幌", "沖繩", "仙台", "德島", "Sapporo", "Tokyo", "Osaka", "Fukuoka")
        )

        promos.append({
            "slug": slug,
            "title": clean_title,
            "url": url,
            "category": category,
            "priority": priority,
            "is_flight_promo": priority <= 2,
            "is_japan": is_japan,
            "promo_codes": codes,
            "date_ranges": date_ranges,
            "prices": prices,
            "summary": summary,
        })

    promos.sort(key=lambda p: (p["priority"], p["title"]))

    return {
        "fetched_at_hkt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "fetched_at_iso": now_hkt.isoformat(),
        "source_url": GBA_HOME_URL,
        "coupon_url": GBA_COUPON_URL,
        "total_promos": len(promos),
        "flight_promos": sum(1 for p in promos if p["is_flight_promo"]),
        "promos": promos,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Greater Bay Airlines active promotions.")
    parser.add_argument("--no-render", action="store_true", help="Only write public/gba.json without rendering HTML")
    args = parser.parse_args()

    try:
        payload = scrape_gba_promotions()
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch GBA promotions: %s", exc)
        return 1

    if payload["total_promos"] == 0 and GBA_JSON_PATH.exists():
        logger.warning("Parsed 0 GBA promotions; preserving existing %s.", GBA_JSON_PATH)
        return 0

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    GBA_JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(
        "Saved GBA promotions -> %s (%d promos, %d flight/card promos)",
        GBA_JSON_PATH,
        payload["total_promos"],
        payload["flight_promos"],
    )

    if not args.no_render:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fetch_hxciting
        fetch_hxciting.render_combined_html()

    return 0


if __name__ == "__main__":
    sys.exit(main())
