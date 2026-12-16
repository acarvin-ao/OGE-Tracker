#!/usr/bin/env python3
"""
export_oge_table.py: save a copy of OGE's "Officials' Individual Disclosures
Search Collection" table, every entry added since a cutoff date (default
January 1, 2025).

It reads the same JSON feed the search page's table loads from, page by
page, for the whole collection (no name filter), then keeps the entries on
or after the cutoff. Nothing linked from the table is opened.

Output (in oge_data/table_export/):
  oge_table_since_2025.csv   one row per entry: Date Added, Title, Type, Name,
                             Agency, Level, plus a "... link" column for each
                             of those cells that contains a hyperlink
  oge_table_raw.json         the feed's rows exactly as received (all dates),
                             kept as a record of what was copied
  export_info.json           when it ran, how many rows the feed reported,
                             how many it returned, and how many were kept

Usage:
    python export_oge_table.py
    python export_oge_table.py --since 2024-01-01

Standard library only. Reuses the API helpers in oge_watch.py.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import oge_watch

OUT_DIR = Path("oge_data/table_export")
PAGE = 500
HEADERS = [("docDate", "Date Added"), ("title", "Title"), ("type", "Type"),
           ("name", "Name"), ("agency", "Agency"), ("level", "Level")]


def cell_text(value) -> str:
    """The text a reader sees in the cell: tags removed, entities decoded."""
    text = re.sub(r"<br\s*/?>", " ", str(value or ""), flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def cell_links(value) -> list[str]:
    """Every hyperlink in the cell, made absolute."""
    hrefs = re.findall(r"""href\s*=\s*['"]([^'"]+)['"]""", str(value or ""), flags=re.I)
    return [urllib.parse.urljoin(oge_watch.OGE_HOST + "/", html.unescape(h)) for h in hrefs]


def to_iso(raw: str) -> str | None:
    """The entry's date as YYYY-MM-DD, whatever format the feed uses."""
    text = cell_text(raw)
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return m.group(0)
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text.split()[0], fmt).strftime("%Y-%m-%d")
        except (ValueError, IndexError):
            pass
    return None


def fetch_all(api_url: str) -> tuple[list[dict], int]:
    rows, start, total = [], 0, None
    while True:
        for attempt in range(4):
            try:
                payload = json.loads(oge_watch.http_get(oge_watch.build_query(api_url, "", start, PAGE), timeout=120))
                break
            except Exception as err:
                if attempt == 3:
                    raise
                print(f"  retrying page at {start} after error: {err}")
                time.sleep(5 * (attempt + 1))
        batch = payload.get("data") or []
        total = int(payload.get("recordsFiltered") or payload.get("recordsTotal") or 0)
        rows.extend(batch)
        start += PAGE
        print(f"  fetched {len(rows):,} of {total:,}", flush=True)
        if not batch or start >= total:
            return rows, total
        time.sleep(1)  # be polite to OGE's server


def main() -> int:
    ap = argparse.ArgumentParser(description="Copy OGE's disclosures table since a cutoff date.")
    ap.add_argument("--since", default="2025-01-01", help="keep entries dated on or after this (YYYY-MM-DD)")
    args = ap.parse_args()

    api_url = oge_watch.discover_api_url()
    print(f"Reading {api_url}")
    raw, total = fetch_all(api_url)

    # Drop exact duplicates that can appear when the table shifts between pages.
    seen, unique = set(), []
    for r in raw:
        key = json.dumps(r, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique.append(r)

    kept, undated = [], 0
    max_links = {key: 0 for key, _ in HEADERS}
    for r in unique:
        d = to_iso(r.get("docDate", ""))
        if d is None:
            undated += 1
            continue
        if d >= args.since:
            kept.append((d, r))
            for key, _ in HEADERS:
                max_links[key] = max(max_links[key], len(cell_links(r.get(key))))
    kept.sort(key=lambda x: x[0], reverse=True)

    # One "link" column per cell that ever holds a link (two if a cell ever holds two, etc.).
    fieldnames = []
    for key, label in HEADERS:
        fieldnames.append(label)
        for i in range(max_links[key]):
            fieldnames.append(f"{label} link" + (f" {i + 1}" if max_links[key] > 1 else ""))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with (OUT_DIR / "oge_table_since_2025.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(fieldnames)
        for d, r in kept:
            out = []
            for key, label in HEADERS:
                out.append(d if key == "docDate" else cell_text(r.get(key)))
                links = cell_links(r.get(key))
                for i in range(max_links[key]):
                    out.append(links[i] if i < len(links) else "")
            w.writerow(out)
    (OUT_DIR / "oge_table_raw.json").write_text(json.dumps(unique, ensure_ascii=False))
    info = {
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": api_url,
        "since": args.since,
        "rows_reported_by_feed": total,
        "rows_received": len(raw),
        "rows_after_removing_duplicates": len(unique),
        "rows_without_a_readable_date": undated,
        "rows_kept": len(kept),
    }
    (OUT_DIR / "export_info.json").write_text(json.dumps(info, indent=1))
    print(json.dumps(info, indent=1))
    if total and len(unique) < total:
        print(f"! The feed reported {total:,} rows but only {len(unique):,} distinct rows came back.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
