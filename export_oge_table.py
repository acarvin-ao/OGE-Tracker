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
                             how many it returned, how many were kept, and
                             how many may be missing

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
PAGE = 100   # the feed returns at most 100 rows per request, whatever is asked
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


def query_url(api_url: str, start: int, direction: str) -> str:
    """The feed's query, sorted by date in one direction, then by name and by
    document type, so rows that share a date keep one order between requests."""
    url = oge_watch.build_query(api_url, "", start, PAGE)
    url = url.replace("order%5B0%5D%5Bdir%5D=desc", f"order%5B0%5D%5Bdir%5D={direction}")
    extra = urllib.parse.urlencode([
        ("order[1][column]", "3"), ("order[1][dir]", "asc"),
        ("order[2][column]", "2"), ("order[2][dir]", "asc"),
    ])
    return url + "&" + extra


def fetch_pass(api_url: str, direction: str, overlap: bool = False) -> tuple[list[dict], int]:
    """Read the whole feed once. Each request starts where the rows actually
    received so far end, since the feed may return fewer rows than asked for.
    With overlap, each request starts halfway into the one before, so every
    row is asked for twice: if rows that share a date shuffle between
    requests, a row missed by one request is usually caught by the next."""
    rows, start, total, empty = [], 0, None, 0
    while True:
        url = query_url(api_url, start, direction)
        for attempt in range(4):
            try:
                payload = json.loads(oge_watch.http_get(url, timeout=120))
                break
            except Exception as err:
                if attempt == 3:
                    raise
                print(f"  retrying at row {start} after error: {err}")
                time.sleep(5 * (attempt + 1))
        batch = payload.get("data") or []
        total = int(payload.get("recordsFiltered") or payload.get("recordsTotal") or 0)
        if not batch:
            empty += 1
            if start >= total or empty >= 3:
                return rows, total
            time.sleep(5)        # an empty page before the end: wait and ask again
            continue
        empty = 0
        rows.extend(batch)
        start += max(1, len(batch) // 2) if overlap and start + len(batch) < total else len(batch)
        if len(rows) % 2000 < len(batch) or start >= total:
            print(f"  {direction}: {len(rows):,} of {total:,}", flush=True)
        if start >= total:
            return rows, total
        time.sleep(0.5)  # be polite to OGE's server


def unique_rows(rows: list[dict]) -> list[dict]:
    seen, out = set(), []
    for r in rows:
        key = json.dumps(r, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def fetch_all(api_url: str) -> tuple[list[dict], int, int, int]:
    """Read the feed up to four times, alternating newest-first and
    oldest-first, combining what comes back, until every row reported is
    accounted for or a pass adds nothing new."""
    collected, received, total, passes = [], 0, 0, 0
    for direction, overlap in (("desc", False), ("asc", False), ("desc", True), ("asc", True)):
        rows, total = fetch_pass(api_url, direction, overlap)
        passes += 1
        received += len(rows)
        before = len(unique_rows(collected))
        collected = unique_rows(collected + rows)
        print(f"  after pass {passes}: {len(collected):,} distinct rows of {total:,}")
        if not total or len(collected) >= total:
            break
        if passes > 1 and len(collected) == before:
            break
    return collected, total, received, passes


def main() -> int:
    ap = argparse.ArgumentParser(description="Copy OGE's disclosures table since a cutoff date.")
    ap.add_argument("--since", default="2025-01-01", help="keep entries dated on or after this (YYYY-MM-DD)")
    args = ap.parse_args()

    api_url = oge_watch.discover_api_url()
    print(f"Reading {api_url}")
    unique, total, received, passes = fetch_all(api_url)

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
        "passes": passes,
        "rows_received": received,
        "rows_after_removing_duplicates": len(unique),
        "rows_without_a_readable_date": undated,
        "rows_kept": len(kept),
        "rows_possibly_missing": max(0, total - len(unique)),
    }
    (OUT_DIR / "export_info.json").write_text(json.dumps(info, indent=1))
    print(json.dumps(info, indent=1))
    if total and len(unique) < total:
        print(f"! The feed reported {total:,} rows; {len(unique):,} distinct rows came back, so up to "
              f"{total - len(unique):,} may be missing (from any year, or repeated rows in OGE's own table).")
    else:
        print(f"Complete: all {total:,} rows copied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
