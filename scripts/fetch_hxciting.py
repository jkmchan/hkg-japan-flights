#!/usr/bin/env python3
"""Fetch Hong Kong Airlines 'HXciting Tuesday' (周二激賞飛) promo fares.

Scrapes the official Hong Kong Airlines HXciting campaign page:
  https://content.hongkongairlines.com/zh_HK/campaign/HXciting

Parses all four promo fare tables (handling HTML rowspan/colspan cleanly),
saves structured JSON to `public/hxciting.json`, and can also re-render
`public/index.html` standalone (using 0 SerpApi credits).
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("hxciting")

HKT = timezone(timedelta(hours=8))
HXCITING_URL = "https://content.hongkongairlines.com/zh_HK/campaign/HXciting"

ROOT_DIR = Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT_DIR / "public"
DATA_JSON_PATH = PUBLIC_DIR / "data.json"
HXCITING_JSON_PATH = PUBLIC_DIR / "hxciting.json"
INDEX_HTML_PATH = PUBLIC_DIR / "index.html"
TEMPLATE_HTML_PATH = ROOT_DIR / "scripts" / "template.html"

JAPAN_KEYWORDS = (
    "東京", "成田", "羽田", "大阪", "關西", "福岡", "沖繩", "那霸",
    "札幌", "北海道", "名古屋", "仙台", "熊本", "鹿兒島", "高松",
    "函館", "宮古", "石垣", "岡山", "廣島", "米子", "靜岡", "新潟",
    "Tokyo", "Osaka", "Fukuoka", "Okinawa", "Sapporo", "Nagoya", "Sendai",
)

SECTION_META = [
    {"id": "hk_oneway", "title": "從香港出發（單程）", "direction": "from_hk", "trip_type": "單程"},
    {"id": "hk_roundtrip", "title": "從香港出發（來回）", "direction": "from_hk", "trip_type": "來回"},
    {"id": "to_hk_oneway", "title": "返回香港（單程）", "direction": "to_hk", "trip_type": "單程"},
    {"id": "to_hk_roundtrip", "title": "返回香港（來回）", "direction": "to_hk", "trip_type": "來回"},
]


def clean_text(raw: str) -> str:
    """Normalize whitespace and Chinese date spacing."""
    t = html.unescape(raw)
    t = re.sub(r"\s+", " ", t).strip()
    # Tighten spaces around Chinese characters & punctuation like '2027 年 1 月 5 日'
    t = re.sub(r"(\d)\s*(年|月|日)", r"\1\2", t)
    t = re.sub(r"(年|月)\s*(\d)", r"\1\2", t)
    t = re.sub(r"\s*/\s*", " / ", t)
    t = re.sub(r"HKD\s*(\d[\d,]*)\s*起", r"HKD \1 起", t)
    return t.strip()


class _TableParser(HTMLParser):
    """Minimal HTML table parser that expands rowspan and colspan into a 2D grid."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._in_tr = False
        self._in_cell = False
        self._cell_buf: list[str] = []
        self._cell_rowspan = 1
        self._cell_colspan = 1
        self._current_row: list[str | None] = []
        self._spans: dict[int, list[tuple[int, str]]] = {}  # col -> [(remaining_rows, text)]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "tr":
            self._in_tr = True
            self._current_row = []
        elif tag in ("td", "th") and self._in_tr:
            self._in_cell = True
            self._cell_buf = []
            attr_dict = dict(attrs)
            try:
                self._cell_rowspan = max(1, int(attr_dict.get("rowspan") or 1))
            except ValueError:
                self._cell_rowspan = 1
            try:
                self._cell_colspan = max(1, int(attr_dict.get("colspan") or 1))
            except ValueError:
                self._cell_colspan = 1
        elif tag == "br" and self._in_cell:
            self._cell_buf.append(" ")

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("td", "th") and self._in_cell:
            self._in_cell = False
            text = clean_text(" ".join(self._cell_buf))
            self._fill_pending_spans()
            col_start = len(self._current_row)
            for c in range(self._cell_colspan):
                col = col_start + c
                self._current_row.append(text)
                if self._cell_rowspan > 1:
                    self._spans.setdefault(col, []).append((self._cell_rowspan - 1, text))
        elif tag == "tr" and self._in_tr:
            self._in_tr = False
            self._fill_pending_spans()
            # Fill any trailing active spans beyond current row length
            max_col = max(self._spans.keys(), default=-1)
            while len(self._current_row) <= max_col:
                col = len(self._current_row)
                if col in self._spans and self._spans[col]:
                    rem, txt = self._spans[col].pop(0)
                    self._current_row.append(txt)
                    if rem > 1:
                        self._spans[col].insert(0, (rem - 1, txt))
                else:
                    self._current_row.append("")
            if any(c for c in self._current_row):
                self.rows.append([c or "" for c in self._current_row])

    def _fill_pending_spans(self) -> None:
        while True:
            col = len(self._current_row)
            if col in self._spans and self._spans[col]:
                rem, txt = self._spans[col].pop(0)
                self._current_row.append(txt)
                if rem > 1:
                    self._spans[col].insert(0, (rem - 1, txt))
            else:
                break


def parse_hkd_price(text: str) -> int | None:
    m = re.search(r"(\d[\d,]*)", text)
    if not m:
        return None
    try:
        val = int(m.group(1).replace(",", ""))
        return val if val > 0 else None
    except ValueError:
        return None


def is_japan_city(city: str) -> bool:
    return any(kw in city for kw in JAPAN_KEYWORDS)


def extract_promo_banner(page_html: str) -> str:
    """Extract the '最新優惠 — ... 期間開售' banner text."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", page_html))
    text = clean_text(text)
    m = re.search(r"最新\s*優惠[^。]{5,80}開售", text)
    if m:
        return re.sub(r"\s+", " ", m.group(0)).replace("最新 優惠", "最新優惠").strip()
    return "逢周二凌晨 00:00 至 23:59 (香港時間) 限時開售"


def parse_hxciting_html(page_html: str) -> dict[str, Any]:
    """Parse all promo tables from the HXciting campaign HTML."""
    now_hkt = datetime.now(HKT)
    banner = extract_promo_banner(page_html)

    raw_tables = re.findall(r"<table[^>]*>.*?</table>", page_html, flags=re.S | re.I)
    deals: list[dict[str, Any]] = []
    sections_summary: list[dict[str, Any]] = []

    for idx, tbl_html in enumerate(raw_tables):
        meta = (
            SECTION_META[idx]
            if idx < len(SECTION_META)
            else {"id": f"section_{idx}", "title": f"優惠區塊 {idx + 1}", "direction": "other", "trip_type": "其他"}
        )

        parser = _TableParser()
        parser.feed(tbl_html)

        section_count = 0
        for row in parser.rows:
            if len(row) < 5:
                continue
            # Skip header rows
            joined = " ".join(row[:5])
            if "旅遊日期" in joined or "機票淨價" in joined or (row[0] == "由" and row[1] == "至"):
                continue

            date_from = row[0]
            date_to = row[1]
            city = row[2]
            cabin = row[3]
            price_text = row[4]
            conditions = row[5] if len(row) > 5 else ""

            price_num = parse_hkd_price(price_text)
            if not city or price_num is None:
                continue

            section_count += 1
            deals.append({
                "section_id": meta["id"],
                "section_title": meta["title"],
                "direction": meta["direction"],
                "trip_type": meta["trip_type"],
                "date_from": date_from,
                "date_to": date_to,
                "city": city,
                "is_japan": is_japan_city(city),
                "cabin": cabin,
                "price": price_num,
                "price_text": price_text,
                "conditions": conditions,
            })

        sections_summary.append({
            **meta,
            "count": section_count,
        })

    return {
        "fetched_at_hkt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "fetched_at_iso": now_hkt.isoformat(),
        "promo_banner": banner,
        "source_url": HXCITING_URL,
        "total_deals": len(deals),
        "japan_deals": sum(1 for d in deals if d["is_japan"]),
        "sections": sections_summary,
        "deals": deals,
    }


def fetch_hxciting_page(url: str = HXCITING_URL) -> str:
    """Download the official HXciting campaign HTML."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
    }
    req = Request(url, headers=headers)
    with urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def render_combined_html() -> None:
    """Render public/index.html embedding data.json, hxciting.json, and gba.json."""
    if not TEMPLATE_HTML_PATH.exists():
        logger.warning("Template not found at %s; skipping HTML render.", TEMPLATE_HTML_PATH)
        return

    template = TEMPLATE_HTML_PATH.read_text(encoding="utf-8")

    def _load(path: Path) -> dict[str, Any]:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not read %s: %s", path.name, exc)
        return {}

    flight_json = json.dumps(_load(DATA_JSON_PATH), ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    hxciting_json = json.dumps(_load(HXCITING_JSON_PATH), ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    gba_json = json.dumps(_load(PUBLIC_DIR / "gba.json"), ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    placeholder = "/*__FLIGHT_DATA_PLACEHOLDER__*/"
    if placeholder not in template:
        raise RuntimeError(f"Placeholder {placeholder!r} not found in {TEMPLATE_HTML_PATH}")

    injected = (
        f"window.__FLIGHT_DATA__ = {flight_json};\n"
        f"    window.__HXCITING_DATA__ = {hxciting_json};\n"
        f"    window.__GBA_DATA__ = {gba_json};"
    )
    rendered = template.replace(placeholder, injected)
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    INDEX_HTML_PATH.write_text(rendered, encoding="utf-8")
    logger.info("Rendered combined HTML dashboard -> %s", INDEX_HTML_PATH)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Hong Kong Airlines HXciting Tuesday promo fares.")
    parser.add_argument("--no-render", action="store_true", help="Only write public/hxciting.json without rendering HTML")
    args = parser.parse_args()

    try:
        page_html = fetch_hxciting_page()
        payload = parse_hxciting_html(page_html)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to fetch/parse HXciting page: %s", exc)
        return 1

    if payload["total_deals"] == 0 and HXCITING_JSON_PATH.exists():
        logger.warning("Parsed 0 HXciting deals; preserving existing %s.", HXCITING_JSON_PATH)
        return 0

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    HXCITING_JSON_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(
        "Saved HXciting data -> %s (%d deals, %d Japan | %s)",
        HXCITING_JSON_PATH,
        payload["total_deals"],
        payload["japan_deals"],
        payload["promo_banner"],
    )

    if not args.no_render:
        render_combined_html()

    return 0


if __name__ == "__main__":
    sys.exit(main())
