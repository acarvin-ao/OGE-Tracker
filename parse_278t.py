#!/usr/bin/env python3
"""
parse_278t.py: turn the OGE 278-T PDFs that oge_watch.py downloads into one
dataset of individual transactions, for the web page in docs/.

What it does
------------
1. Reads oge_data/filings.csv (written by oge_watch.py) and picks out the
   periodic transaction reports (278-T).
2. Extracts each PDF's text. Electronically filed reports have a text layer;
   scanned pages are run through OCR (Tesseract).
3. Finds the transaction rows. Every 278-T row has the same shape:
       1  Apple Inc. (AAPL)   Purchase   03/27/2025   No   $15,001 - $50,000
       #  description          type       date        >30d  amount range
4. Cleans up OCR noise, snaps amounts to the official OGE value bands,
   matches company names to stock tickers using the SEC's public company
   list, and flags anything it isn't confident about as "needs review".
5. Writes docs/data/transactions.json, which the web page reads.

Each PDF's results are cached in oge_data/parsed/, so only new PDFs are
processed on later runs (OCR is slow). Delete that folder to re-parse all.

Files you can edit
------------------
ticker_overrides.csv     description,ticker,company  (exact description
                         text from the filing, or a substring of it).
                         Use it to fix or fill in ticker matches.
sector_overrides.csv     ticker,sector  to correct a company's sector. Sectors
                         come from each company's SEC industry (SIC) code,
                         which is sometimes broad or dated.
oge_data/unmatched.csv   written by this script: descriptions it could not
                         match, most frequent first, as a to-do list for
                         ticker_overrides.csv.

Usage
-----
    python parse_278t.py
    python parse_278t.py --reparse        # ignore the cache

Requirements
------------
    pip install pdfplumber pytesseract
    plus the Tesseract program (Ubuntu: sudo apt-get install tesseract-ocr,
    macOS: brew install tesseract). Without Tesseract, scanned pages are
    skipped and reported.

The SEC asks automated clients to identify themselves. Set the environment
variable SEC_USER_AGENT to something like "Your Name you@example.com".
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

import pdfplumber

DATA_DIR = Path("oge_data")
CACHE_DIR = DATA_DIR / "parsed"
# Documents received from OGE by request. The PDFs stay outside GitHub;
# parse_requested.py writes these data files from them.
REQUESTED_DIR = DATA_DIR / "requested"
OUT_PATH = Path("docs/data/transactions.json")
EVENTS_PATH = Path("docs/data/events.json")
OVERRIDES_PATH = Path("ticker_overrides.csv")
SEC_CACHE = DATA_DIR / "sec_company_tickers.json"
SEC_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
SECTOR_CACHE = DATA_DIR / "sectors.json"
SECTOR_OVERRIDES_PATH = Path("sector_overrides.csv")
PARSER_VERSION = 7  # bump to force re-parsing after changing the logic

# The fixed value bands on OGE forms. OCR often garbles the digits, so
# parsed amounts are snapped to the nearest real band.
BANDS = [
    (1_001, 15_000), (15_001, 50_000), (50_001, 100_000), (100_001, 250_000),
    (250_001, 500_000), (500_001, 1_000_000), (1_000_001, 5_000_000),
    (5_000_001, 25_000_000), (25_000_001, 50_000_000), (50_000_001, None),
]

# --------------------------------------------------------------------------
# Text extraction
# --------------------------------------------------------------------------

def looks_like_transactions(text: str) -> bool:
    return len(re.findall(r"\$\s?\d", text)) >= 3 or len(re.findall(r"\d{1,2}/\d{1,2}/\d{2,4}", text)) >= 3


_ocr_warned = False


def _long_runs(mask, k, axis):
    """Pixels that belong to an unbroken dark run at least k long."""
    import numpy as np
    m = mask if axis == 1 else mask.T
    h, w = m.shape
    if w < k:
        return np.zeros_like(mask)
    cs = np.zeros((h, w + 1), dtype=np.int32)
    cs[:, 1:] = np.cumsum(m, axis=1)
    starts = (cs[:, k:] - cs[:, :-k]) == k
    cover = np.zeros((h, w + 1), dtype=np.int32)
    cover[:, :w - k + 1] += starts
    cover[:, k:] -= starts
    covered = np.cumsum(cover, axis=1)[:, :w] > 0
    return covered if axis == 1 else covered.T


def remove_rules(image):
    """Erase table grid lines, which otherwise wreck Tesseract's reading of
    the rows between them. Only pixels in long straight runs are erased, so
    letters touching a line survive."""
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return image
    a = np.array(image.convert("L"))
    dark = a < 170
    lines = (_long_runs(dark, max(25, int(a.shape[1] * 0.04)), 1)
             | _long_runs(dark, max(25, int(a.shape[0] * 0.04)), 0))
    lines = lines | np.roll(lines, 1, 0) | np.roll(lines, -1, 0)
    out = a.copy()
    out[lines] = 255
    return Image.fromarray(out)


def _words_to_lines(image, psm: int) -> str:
    """OCR word by word, then rebuild table rows from the words' positions.
    Works better than Tesseract's own line order on wide, sparse tables."""
    import statistics
    import pytesseract
    d = pytesseract.image_to_data(image, config=f"--psm {psm}", output_type=pytesseract.Output.DICT)
    words = [(d["top"][i] + d["height"][i] / 2, d["left"][i], d["height"][i], t.strip())
             for i, t in enumerate(d["text"]) if t.strip()]
    if not words:
        return ""
    tall = statistics.median(w[2] for w in words)
    words.sort()
    lines, cur, center = [], [], None
    for y, x, _, t in words:
        if center is None or abs(y - center) <= tall * 0.6:
            cur.append((x, t))
            center = y if center is None else center + (y - center) / len(cur)
        else:
            lines.append(cur)
            cur, center = [(x, t)], y
    lines.append(cur)
    return "\n".join(" ".join(t for _, t in sorted(line)) for line in lines)


def ocr_page(page, year_hint: int | None = None) -> str:
    global _ocr_warned
    try:
        import pytesseract
        image = remove_rules(page.to_image(resolution=300).original)
        # psm 6 = read the page as one block, which keeps table rows on
        # single lines. If that reads poorly, also try rebuilding rows from
        # word positions, and keep whichever passes the form's checks better.
        first = pytesseract.image_to_string(image, config="--psm 6")
        rows = parse_lines(first, 0, True, year_hint)
        valid = sum(1 for r in rows if row_score(r, year_hint) >= FULLY_VALID)
        if rows and valid >= 0.8 * len(rows):
            return first
        second = _words_to_lines(image, 11)
        valid2 = sum(1 for r in parse_lines(second, 0, True, year_hint) if row_score(r, year_hint) >= FULLY_VALID)
        return second if valid2 > valid else first
    except Exception as err:
        if not _ocr_warned:
            print(f"  ! OCR unavailable ({err}); scanned pages will be skipped")
            _ocr_warned = True
        return ""


# --------------------------------------------------------------------------
# Row parsing
# --------------------------------------------------------------------------

# A row is: [#] description type date [Yes/No] amount. The date followed by
# an amount is the anchor, which avoids confusing it with bond maturity dates
# inside descriptions. Everything around it is loose, because OCR turns
# column borders into stray characters like | [ ) !
DATE = r"\d{1,2}\s*/\s*\d{1,2}\s*[/1lI|]\s*\d{2,4}"
# Looser: OCR sometimes reads the first slash as "1" or drops it ("9110/2026"
# for 9/10/2026, "912/2026" for 9/2/2026). Only used where a row's layout
# already says "this is the date column".
LOOSE_DATE = r"[,.]?\d[\dlI|/,]{1,8}?\s*/?\s*20\d{2}(?!\d)"
ROW_RE = re.compile(
    r"^\s*(?:(?P<num>\d{1,4})[.)]?\s+)?[|_\-\s]*(?P<desc>.+?)\s*[|_]?\s+"
    r"(?P<type>[A-Za-z0-9'’:.()\[\]■-]{3,20}(?:\s*\((?:partial|full)\))?)\s*[|]?\s+"
    r"(?P<date>" + DATE + r")[)!|\]:;,.]*\s+"
    r"(?:(?P<notif>yes|no|ye5|n0|na|nn|ves|vee|wee|y|n|[YVN][A-Za-z]{1,3})\b[|\]\s]*)?"
    r"[|\[\]\s]*(?P<amount>(?:over|0ver|[$S§¢]|\d{1,3}[,.]\d{3}(?![\d.]*%)).*?)\s*$",
    re.I,
)
LOOSE_ROW_RE = re.compile(
    r"^\s*(?:(?P<num>\d{1,4})[.)]?\s+|[\dnSsTt=O]{1,4}\s+)?(?P<desc>.+?)\s+"
    r"(?P<type>[^\s]{3,20}(?:\s*\((?:partial|full)\))?)\s+"
    r"(?P<date>" + LOOSE_DATE + r")[)!|\]:;,.]*\s+"
    r"(?:(?P<notif>[^\s$]{1,4})\s+)?"
    r"[|\[\]\s]*(?P<amount>(?:over|0ver|[$S§¢]).*?)\s*$",
    re.I,
)
# A line that starts with a row number and ends with an amount is a row,
# even when its middle is too garbled to read.
NUMBERED_RE = re.compile(r"^\s*(\d{1,4})[.)]?\s+\S.*(?:\$|\bover\b|\d{1,3}[,. ]\d{3})", re.I)
NUM_ONLY_RE = re.compile(r"^\s*(\d{1,4})[.)]?\s+(?:YES|NO|Y|N)\b", re.I)
HEADER_HINTS = ("DESCRIPTION", "NOTIFICATION", "DAYS AGO", "Page ", "Privacy Act",
                "OGE Form", "Endnotes", "Summary of Contents", "Filer's Information")
MONEY_ONLY_RE = re.compile(r"^[\s$S§¢\d,.\-–•·|]+$")


def classify_type(token: str) -> str | None:
    t = re.sub(r"[^a-z]", "", token.lower())
    if not t:
        return None
    if "exch" in t:
        return "exchange"
    if ("rch" in t or "urcha" in t or "chas" in t or "un:h" in token.lower() or "rt:h" in token.lower()
            or re.match(r"[lid]?[op]?[ou][unr]?[cnt]?h", t)):
        return "buy"
    if "rdla" in t or "rdlas" in t or re.search(r"r[cd]h?a?s", t):
        return "buy"
    if re.fullmatch(r"[s5a][aeo][l1t][eo]", t):
        return "sell"
    if t.startswith(("sal", "sa1", "5al")) or "sale" in t:
        return "sell"
    buy = SequenceMatcher(None, t, "purchase").ratio()
    sell = SequenceMatcher(None, t, "sale").ratio()
    exch = SequenceMatcher(None, t, "exchange").ratio()
    best = max(buy, sell, exch)
    if best < 0.5:
        return None
    return "buy" if best == buy else "sell" if best == sell else "exchange"


def parse_amount(text: str) -> tuple[int | None, int | None, bool]:
    """Returns (min, max, exact_band_match). min None means unreadable;
    max None means an open-ended "over" band."""
    t = re.sub(r"[\s\u00a0•·|\[\]]", "", text)
    t = re.sub(r"[S§¢]", "$", t)
    t = re.sub(r"(?<=\d)[oO](?=\d)|(?<=\d)[oO]$", "0", t)
    t = re.sub(r"(?<=\d)\.(?=\d{3})", ",", t)          # $100.001 -> $100,001
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d{1,3}(?:,\d{3})+|\d{4,}", t)]
    if re.match(r"(?i)[0o]ver", t):
        floor = nums[0] + 1 if nums else 50_000_001
        band = min(BANDS, key=lambda b: abs(b[0] - floor))
        return band[0], band[1], band[0] == floor
    nums = [n for n in nums if n >= 1_000]
    if not nums:
        return None, None, False
    low = nums[0]
    # Compare on a log scale: OCR errors are usually a digit or two, and the
    # bands grow geometrically.
    band = min(BANDS, key=lambda b: abs(math.log(b[0]) - math.log(low)))
    exact = band[0] == low and (len(nums) < 2 or band[1] == nums[1])
    return band[0], band[1], exact


def month_day_candidates(md: str) -> list[tuple[int, int]]:
    """Possible (month, day) readings of OCR text before the year, most
    likely first. "9/10" -> 9/10; "9110" -> 9/10 (slash read as 1);
    "912" -> 9/12 or 9/2 (slash dropped or read as 1)."""
    md = re.sub(r"[lI|]", "/", md).strip("/")
    out = []
    if "/" in md:
        a, _, b = md.partition("/")
        if a.isdigit() and b.isdigit():
            out.append((int(a), int(b)))
        return out
    if not md.isdigit():
        return out
    n = len(md)
    if n == 2:
        out.append((int(md[0]), int(md[1])))
    elif n == 3:
        out += [(int(md[0]), int(md[1:])), (int(md[:2]), int(md[2])), ]
        if md[1] == "1":
            out.append((int(md[0]), int(md[2])))
    elif n == 4:
        out.append((int(md[:2]), int(md[2:])))
        if md[1] == "1":
            out.append((int(md[0]), int(md[2:])))
        if md[2] == "1":
            out.append((int(md[:2]), int(md[3])))
    elif n == 5:
        if md[1] == "1":
            out.append((int(md[0]), int(md[2:4])))   # rare; best effort
        if md[2] == "1":
            out.append((int(md[:2]), int(md[3:])))
    return [(m, d) for m, d in out if 1 <= m <= 12 and 1 <= d <= 31]


def to_iso(date_text: str, year_hint: int | None = None, _loose: bool = True) -> str | None:
    compact = re.sub(r"(?<=\d),(?=\d)", "/", re.sub(r"\s", "", date_text))
    m = re.match(r"(\d{1,2})/(\d{1,2})[/1lI|](\d{2,4})$", compact)
    if not m:
        if not _loose:
            return None
        loose = re.match(r"[,.]?([\dlI|/]{2,8}?)(20\d{2})$", compact)
        if not loose:
            return None
        year_txt, md = loose.group(2), loose.group(1)
        # The slash before the year is usually there, but OCR may read it as "1".
        if md.endswith("/"):
            md = md[:-1]
        elif md.endswith(("1", "l", "I", "|")):
            md = md[:-1]
        else:
            return None
        for mm_i, dd_i in month_day_candidates(md):
            got = to_iso(f"{mm_i}/{dd_i}/{year_txt}", year_hint, _loose=False)
            if got:
                return got
        return None
    mm, dd, yy = m.group(1), m.group(2), m.group(3)
    if int(mm) > 12 and len(mm) == 2:          # "41/28/2025": a stray leading digit
        mm = mm[1]
    year = int(yy) + 2000 if len(yy) == 2 else int(yy)
    if year_hint and not (year_hint - 2 <= year <= year_hint) and len(yy) == 4:
        # OCR misreads digits ("2076", "2028" for 2026); try likely fixes and
        # keep one that lands in the plausible window before the filing.
        confusions = {"7": "2", "8": "63", "0": "268", "5": "63", "3": "85", "9": "6", "1": "7", "4": "1"}
        digits = "20" + yy[2:]
        candidates = {digits}
        for i in (2, 3):
            for alt in confusions.get(digits[i], ""):
                candidates.add(digits[:i] + alt + digits[i + 1:])
        plausible = sorted((int(c) for c in candidates if year_hint - 1 <= int(c) <= year_hint), reverse=True)
        if plausible:
            year = plausible[0]
    try:
        return date(year, int(mm), int(dd)).isoformat()
    except ValueError:
        return None


def parse_lines(text: str, page_no: int, was_ocr: bool, year_hint: int | None = None) -> list[dict]:
    rows, last, pending_num = [], None, None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = ROW_RE.match(line)
        if not (m and len(m.group("desc")) >= 2):
            m = LOOSE_ROW_RE.match(line)
            if m and not to_iso(m.group("date"), year_hint):
                m = None
        if m and len(m.group("desc")) >= 2:
            low, high, exact = parse_amount(m.group("amount"))
            num = m.group("num") or pending_num
            last = {
                "row": int(num) if num else None,
                "page": page_no,
                "description": m.group("desc").strip(" |_-"),
                "type_raw": m.group("type"),
                "type": classify_type(m.group("type")),
                "date": to_iso(m.group("date"), year_hint),
                # Readings that needed guesswork, which the other reading of
                # the page can overrule without counting as a disagreement.
                "date_guessed": not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", re.sub(r"\s", "", m.group("date"))),
                "type_guessed": re.sub(r"[^a-z() ]", "", m.group("type").lower()).strip()
                                not in ("purchase", "sale", "sale (partial)", "exchange"),
                "amount_min": low,
                "amount_max": high,
                "amount_exact": exact,
                "ocr": was_ocr,
            }
            rows.append(last)
            pending_num = None
            continue
        # A numbered line with an amount that neither pattern could read:
        # keep it as a flagged row rather than losing it (or worse, gluing
        # it onto the row above).
        nr = NUMBERED_RE.match(line)
        if nr and len(line) > 25 and not any(h.lower() in line.lower() for h in HEADER_HINTS):
            amount = re.search(r"((?:over|0ver|[$S§¢]).*)$", line, re.I)
            low, high, exact = parse_amount(amount.group(1)) if amount else (None, None, False)
            last = {
                "row": int(nr.group(1)), "page": page_no,
                "description": re.sub(r"^\s*\d{1,4}[.)]?\s+", "", line)[:120],
                "type_raw": "", "type": classify_type(line.split()[-6] if len(line.split()) > 6 else ""),
                "date": None, "amount_min": low, "amount_max": high, "amount_exact": False,
                "ocr": was_ocr, "garbled": True,
            }
            rows.append(last)
            pending_num = None
            last = None          # never wrap text onto a garbled row
            continue
        # Some forms put "12  YES" on its own line above the description.
        n = NUM_ONLY_RE.match(line)
        if n and len(line) < 20:
            pending_num, last = n.group(1), None
            continue
        # A long description can wrap onto the next line. Attach short
        # follow-on lines to the row above, but never boilerplate or a
        # wrapped amount like "$5,000,000".
        if (last and len(line) <= 60 and not MONEY_ONLY_RE.match(line)
                and not any(h.lower() in line.lower() for h in HEADER_HINTS)
                and not re.search(DATE, line) and not re.match(r"\s*\d{1,4}[.)]?\s+\S", line)
                and not re.search(r"[$§]\s?\d|\bover\b", line, re.I)
                and last.get("_wraps", 0) < 2):
            last["description"] += " " + line
            last["_wraps"] = last.get("_wraps", 0) + 1
        else:
            last = None
    # Row numbers run 1, 2, 3... OCR garbles some ("2S2", "3TT", "n" for 77)
    # or drops them. Where a row's number is missing or out of sequence but
    # its neighbors agree, infer it, and strip the garbled number from the
    # description.
    for i, r in enumerate(rows):
        r.pop("_wraps", None)
        prev = rows[i - 1]["row"] if i else None
        nxt = rows[i + 1]["row"] if i + 1 < len(rows) else None
        if prev is None:
            if r["row"] is None and nxt is not None:
                r["row"] = nxt - 1
                r["description"] = re.sub(r"^[\dnSsTt=O]{1,4}\s+", "", r["description"])
            continue
        if r["row"] != prev + 1 and (nxt == prev + 2 or nxt is None or r["row"] is None):
            if r["row"] is None or nxt == prev + 2:
                r["row"] = prev + 1
                r["description"] = re.sub(r"^[\dnSsTt=O]{1,4}\s+", "", r["description"])
    for i, r in enumerate(rows, start=1):
        if r["row"] is None:
            r["row"] = 10_000 + i
    return rows


# --------------------------------------------------------------------------
# Cross-checking two readings of each scanned page
# --------------------------------------------------------------------------
# A scanned report usually comes with the scanner's own text layer, and we
# can run our own OCR too. Each scanned page is read both ways; the two sets
# of rows are lined up by row number and compared. Rows the readings agree
# on are confirmed. Where they differ, the reading that passes the form's
# own rules (a real date, a real OGE value band, buy/sell, a readable name)
# wins; if both or neither pass, the row is flagged for a human to check.

FULLY_VALID = 4.0


def row_score(r: dict, year_hint: int | None) -> float:
    """How well a parsed row fits the 278-T form's rules (max 4)."""
    score = 0.0
    if r["date"] and (not year_hint or year_hint - 1 <= int(r["date"][:4]) <= year_hint):
        score += 1
    if r["type"]:
        score += 1
    if r["amount_min"] is not None:
        score += 1 if r["amount_exact"] else 0.5
    desc = r["description"].replace(" ", "")
    if len(desc) >= 3 and sum(c.isalpha() for c in desc) / len(desc) >= 0.7:
        score += 1
    if r.get("garbled"):
        score -= 1
    return score


def _field_values(r: dict, year_hint: int | None) -> dict:
    """The row's trade details, with values that break the form's rules
    treated as unread."""
    d = r["date"]
    if d and year_hint and not (year_hint - 1 <= int(d[:4]) <= year_hint):
        d = None
    return {"type": r["type"], "date": d,
            "amount": (r["amount_min"], r["amount_max"]) if r["amount_min"] is not None and r["amount_exact"] else None}


def merge_readings(a: dict, b: dict, year_hint: int | None) -> dict:
    """Combine two readings of the same numbered row, field by field."""
    sa, sb = row_score(a, year_hint), row_score(b, year_hint)
    base, other = (a, b) if sa >= sb else (b, a)
    fa, fo = _field_values(base, year_hint), _field_values(other, year_hint)
    out = dict(base)
    filled, conflicts = [], []
    for field in ("type", "date", "amount"):
        mine, theirs = fa[field], fo[field]
        if mine == theirs:
            continue
        guessed = f"{field}_guessed"
        if (mine is not None and theirs is not None and field != "amount"
                and base.get(guessed) and not other.get(guessed)):
            # This reading had to guess (e.g. "912/2026": 9/12 or 9/2?); the
            # other read the field cleanly, so trust it.
            out[field] = theirs
            out[guessed] = False
            filled.append(field)
            continue
        if (mine is not None and theirs is not None and field != "amount"
                and other.get(guessed) and not base.get(guessed)):
            continue
        if mine is None and theirs is not None:
            filled.append(field)
            if field == "amount":
                out["amount_min"], out["amount_max"], out["amount_exact"] = theirs[0], theirs[1], True
            else:
                out[field] = theirs
        elif mine is not None and theirs is not None:
            conflicts.append(field)
    if conflicts:
        out["check"] = "disagreed"
        out["other_reading"] = {k: other[k] for k in ("description", "type", "date", "amount_min", "amount_max")}
        out["conflicts"] = conflicts
    elif filled:
        out["check"] = "resolved"        # one reading filled in what the other couldn't read
    else:
        out["check"] = "confirmed"
    if out.get("garbled") and not conflicts and _field_values(out, year_hint)["type"] and out["date"]:
        out["garbled"] = False
    return out


def reconcile(text_rows: list[dict], ocr_rows: list[dict], year_hint: int | None) -> tuple[list[dict], Counter]:
    stats = Counter()
    by_text = {r["row"]: r for r in text_rows if r["row"] < 10_000}
    by_ocr = {r["row"]: r for r in ocr_rows if r["row"] < 10_000}
    numbers = set(by_text) | set(by_ocr)
    # Keep to the row numbers this page plausibly holds; a misread number
    # from one reading shouldn't invent a row that belongs elsewhere.
    anchor = sorted(by_text) if len(by_text) >= 3 else sorted(by_ocr)
    if len(anchor) >= 3:
        lo, hi = anchor[0] - 2, anchor[-1] + 2
        numbers = {n for n in numbers if lo <= n <= hi}
    merged = []
    for n in sorted(numbers):
        a, b = by_text.get(n), by_ocr.get(n)
        if a and b:
            pick = merge_readings(a, b, year_hint)
        else:
            pick = dict(a or b)
            pick["check"] = "one reading"
        stats[pick["check"]] += 1
        merged.append(pick)
    extras = [dict(r, check="one reading") for r in (text_rows if len(by_text) >= len(by_ocr) else ocr_rows)
              if r["row"] >= 10_000]
    stats["one reading"] += len(extras)
    return merged + extras, stats


def parse_pdf(pdf_path: Path, year_hint: int | None = None) -> dict:
    rows, stats, page_counts = [], Counter(), []
    ocr_pages = empty_pages = dual_pages = 0
    with pdfplumber.open(pdf_path) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            has_text = len(text.strip()) >= 80
            electronic = "electronically signed" in text.lower() or "integrity.gov" in text.lower()
            scanned = bool(page.images) and not electronic
            text_rows = parse_lines(text, page_no, False, year_hint) if has_text else []
            if has_text and (electronic or not scanned or not looks_like_transactions(text)):
                # Born-digital page (or a cover/endnote page): one reading is exact.
                page_rows = text_rows
                for r in page_rows:
                    r["check"] = "digital"
            else:
                ocr_text = ocr_page(page, year_hint)
                ocr_pages += 1
                ocr_rows = parse_lines(ocr_text, page_no, True, year_hint)
                if text_rows and ocr_rows:
                    dual_pages += 1
                    page_rows, page_stats = reconcile(text_rows, ocr_rows, year_hint)
                    stats.update(page_stats)
                else:
                    page_rows = text_rows or ocr_rows
                    for r in page_rows:
                        r["check"] = "one reading"
                    stats["one reading"] += len(page_rows)
                if not text.strip() and not ocr_text.strip():
                    empty_pages += 1
            rows += page_rows
            page_counts.append(len(page_rows))
    # A row number should appear once per report. If a misread number made
    # one appear twice, keep the better-checked reading.
    rank = {"digital": 4, "confirmed": 3, "resolved": 2, "one reading": 1, "disagreed": 0}
    best = {}
    for r in rows:
        if r["row"] >= 10_000:
            continue
        cur = best.get(r["row"])
        if cur is None or (rank.get(r.get("check"), 0), row_score(r, year_hint)) > (rank.get(cur.get("check"), 0), row_score(cur, year_hint)):
            best[r["row"]] = r
    keep = {id(r) for r in best.values()}
    rows = [r for r in rows if r["row"] >= 10_000 or id(r) in keep]
    # A full page of trades holds a steady number of rows; a page with far
    # fewer than usual (other than the last) probably lost some.
    busy = [n for n in page_counts if n >= 5]
    typical = sorted(busy)[len(busy) // 2] if busy else 0
    last_with_rows = max((i for i, n in enumerate(page_counts) if n), default=-1)
    thin_pages = [i + 1 for i, n in enumerate(page_counts)
                  if typical >= 10 and 0 < n < typical * 0.7 and i < last_with_rows]
    return {"rows": rows, "pages": len(page_counts), "ocr_pages": ocr_pages, "dual_pages": dual_pages,
            "checks": dict(stats), "thin_pages": thin_pages, "empty_pages": empty_pages}


# --------------------------------------------------------------------------
# Ticker matching
# --------------------------------------------------------------------------

SUFFIXES = {
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COS", "COMPANY", "COMPANIES",
    "LTD", "LIMITED", "PLC", "LLC", "LP", "HOLDINGS", "HOLDING", "HLDGS", "HLDG", "GROUP", "GRP",
    "THE", "CL", "CLASS", "A", "B", "C", "F", "COM", "COMMON", "STOCK", "SHS", "SHARES", "ORD", "NEW",
    "SA", "NV", "AG", "SE", "ADR", "ADS", "SPONSORED", "SPON", "DEL", "DE", "REG", "NPV", "PAR",
    "REIT", "UNSOLICITED", "SOLICITED", "MASS", "IRELAND", "EUR", "USD", "SEE", "ENDNOTE",
}
ALIASES = {
    "INTL": "INTERNATIONAL", "TECH": "TECHNOLOGIES", "TECHNOLOGY": "TECHNOLOGIES",
    "SYS": "SYSTEMS", "PHARMA": "PHARMACEUTICALS", "FINL": "FINANCIAL", "BK": "BANK",
    "SVCS": "SERVICES", "SVC": "SERVICE", "MTRS": "MOTORS", "&": "AND", "LABS": "LABORATORIES",
    "MGMT": "MANAGEMENT", "NATL": "NATIONAL", "CHEM": "CHEMICAL", "ENTMT": "ENTERTAINMENT",
    "RES": "RESOURCES", "WHSL": "WHOLESALE", "CMNTYS": "COMMUNITIES", "PPTYS": "PROPERTIES",
    "PPTY": "PROPERTY", "MTG": "MORTGAGE", "TR": "TRUST", "CAP": "CAPITAL", "AMER": "AMERICA",
    "ASSOC": "ASSOCIATES", "ELEC": "ELECTRIC", "GR": "GROUP", "NAT": "NATURAL", "COMMUNICATNS": "COMMUNICATIONS",
}


def norm_tokens(name: str) -> list[str]:
    text = re.sub(r"\(.*?\)", " ", name.upper())
    text = re.sub(r"/[A-Z]{2,3}/?", " ", text)                     # SEC's "/CA/" state tags
    text = re.sub(r"\$[\d,.]+", " ", text)                           # stray amounts
    text = re.sub(r"\b0(?=[A-Z])|(?<=[A-Z]-)0\b", "O", text)        # OCR: "0 REILLY" -> "O REILLY"
    # Share-class suffixes, including OCR mangling like "INC Cl A" -> "INCCIA"
    text = re.sub(r"INC\s*C[LI1]\s*[AB]\b", "INC", text)
    text = re.sub(r"\bC[LI1]\s*[AB]\b", " ", text)
    # Common OCR misreadings of suffixes: "Corn"/"Coro" for Corp, "Grouo" for Group
    text = re.sub(r"\b(CORN|CORO|C0RP|CORD)\s*$", "CORP", text.strip())
    text = re.sub(r"\bGROU[OP0]\b", "GROUP", text)
    text = re.sub(r"(?<=[A-Z])CORN$", " CORP", text)
    # Suffixes glued on by OCR: "WALMARTINC" -> "WALMART INC"
    text = re.sub(r"(?<=[A-Z&]{3})(INC|CORP|PLC|LTD)\b", r" \1", text)
    text = text.replace("&", " & ")
    text = re.sub(r"[^A-Z0-9& ]", " ", text)
    toks = [ALIASES.get(t, t) for t in text.split()]
    return [t for t in toks if t not in SUFFIXES]


def asset_class(desc: str) -> str:
    d = desc.upper()
    if re.search(r"\b(CALL|PUT)\b", d):
        return "option"
    if (re.search(r"\d+(\.\d+)?\s?%", d) or re.search(r"\b(BD|BDS|BOND|BONDS|NOTE|NOTES|NTS|REV|GO|MUNI|DUE|MTN|DEB|SER)\b", d)
            or re.search(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", d)):
        return "bond"
    if re.search(r"\b(ETF|FUND|INDEX|SPDR|ISHARES|VANGUARD|TRUST)\b", d):
        return "fund"
    return "stock"


class TickerMatcher:
    def __init__(self, sec: dict, overrides: list[dict]):
        self.overrides = overrides
        self.by_ticker, self.by_key, self.by_tokenset, self.by_joined, self.by_first = {}, {}, {}, {}, {}
        self.cik = {}
        self.keys = []
        for item in sec.values():
            ticker, title = item["ticker"].upper(), item["title"]
            self.by_ticker.setdefault(ticker, title)
            self.cik.setdefault(ticker, int(item.get("cik_str") or 0))
            toks = norm_tokens(title)
            if not toks:
                continue
            key = " ".join(toks)
            self.by_key.setdefault(key, (ticker, title))
            self.by_tokenset.setdefault(" ".join(sorted(toks)), (ticker, title))
            self.by_joined.setdefault("".join(toks), (ticker, title))
            self.by_first.setdefault(toks[0], []).append((key, ticker, title))
            self.keys.append((key, ticker, title))

    def match(self, desc: str) -> tuple[str, str, float]:
        """Returns (ticker, company name, confidence 0-1)."""
        low = desc.lower()
        for o in self.overrides:
            if o["description"].lower() in low:
                return o["ticker"].upper(), o.get("company") or self.by_ticker.get(o["ticker"].upper(), desc), 1.0
        explicit = re.search(r"\(([A-Z]{1,5}(?:[.\-][A-Z])?)\)", desc)
        if explicit:
            sym = explicit.group(1)
            for cand in (sym, sym.replace(".", "-"), sym[:-1] + "-" + sym[-1] if len(sym) > 3 else sym):
                if cand in self.by_ticker:
                    return cand, self.by_ticker[cand], 1.0
        toks = norm_tokens(desc)
        if not toks:
            return "", "", 0.0
        key = " ".join(toks)
        for table, conf, k in ((self.by_key, 0.98, key), (self.by_tokenset, 0.95, " ".join(sorted(toks))),
                               (self.by_joined, 0.95, "".join(toks))):
            if k in table:
                return table[k][0], table[k][1], conf
        # A bare ticker-like name, e.g. "IBM CORP" -> IBM
        if len(toks) == 1 and toks[0] in self.by_ticker and len(toks[0]) >= 3:
            return toks[0], self.by_ticker[toks[0]], 0.9
        # Truncated names, e.g. "FIDELITY NATL INFORMATIO"
        if len(key) >= 14:
            hits = [(t, title) for k, t, title in self.keys if k.startswith(key)]
            if len({t for t, _ in hits}) == 1:
                return hits[0][0], hits[0][1], 0.9
        # Fuzzy: compare against companies sharing one of the first two words.
        pool = []
        for t in toks[:2]:
            pool += self.by_first.get(t, [])
        best = ("", "", 0.0)
        for cand_key, ticker, title in pool:
            ratio = SequenceMatcher(None, key, cand_key).ratio()
            if ratio > best[2]:
                best = (ticker, title, ratio)
        return best if best[2] >= 0.86 else ("", "", best[2])


def load_sec() -> dict:
    fresh = SEC_CACHE.exists() and datetime.now().timestamp() - SEC_CACHE.stat().st_mtime < 7 * 86400
    if not fresh:
        ua = os.environ.get("SEC_USER_AGENT", "").strip()
        if not ua:
            print("  ! Set SEC_USER_AGENT (\"Name email\") so the SEC company list can be downloaded")
        try:
            req = urllib.request.Request(SEC_URL, headers={"User-Agent": ua or "oge-watch research script"})
            data = urllib.request.urlopen(req, timeout=60).read()
            json.loads(data)
            SEC_CACHE.parent.mkdir(parents=True, exist_ok=True)
            SEC_CACHE.write_bytes(data)
        except Exception as err:
            print(f"  ! Couldn't refresh the SEC company list ({err})")
    if SEC_CACHE.exists():
        return json.loads(SEC_CACHE.read_text())
    print("  ! No SEC company list; tickers will only come from overrides and (TICKER) text")
    return {}


def load_overrides() -> list[dict]:
    if not OVERRIDES_PATH.exists():
        return []
    with OVERRIDES_PATH.open(newline="", encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("description") or "").strip() and (r.get("ticker") or "").strip()]
    # Longest descriptions first, so specific overrides beat general ones.
    return sorted(rows, key=lambda r: -len(r["description"]))


# --------------------------------------------------------------------------
# Sectors
# --------------------------------------------------------------------------
# Every SEC filer has a Standard Industrial Classification (SIC) code. These
# ranges group them into sectors that line up with what federal departments
# regulate. First match wins, so specific ranges come before broad ones.
SIC_SECTORS = [
    ((3720, 3729), "Aerospace & defense"), ((3760, 3769), "Aerospace & defense"),
    ((3480, 3489), "Aerospace & defense"), ((3795, 3795), "Aerospace & defense"),
    ((3812, 3812), "Aerospace & defense"),
    ((1300, 1399), "Oil & gas"), ((2900, 2999), "Oil & gas"), ((4610, 4619), "Oil & gas"),
    ((5171, 5172), "Oil & gas"),
    ((1000, 1299), "Mining & metals"), ((1400, 1499), "Mining & metals"), ((3310, 3399), "Mining & metals"),
    ((4950, 4959), "Industrials & construction"),
    ((4900, 4999), "Utilities & power"),
    ((3710, 3716), "Autos & vehicles"), ((3740, 3799), "Autos & vehicles"), ((5010, 5015), "Autos & vehicles"),
    ((5500, 5599), "Autos & vehicles"),
    ((4000, 4799), "Transportation & logistics"),
    ((2830, 2836), "Pharma & biotech"), ((8731, 8731), "Pharma & biotech"), ((5122, 5122), "Pharma & biotech"),
    ((3840, 3851), "Medical devices"), ((5047, 5047), "Medical devices"),
    ((6324, 6324), "Health care services & insurance"), ((8000, 8099), "Health care services & insurance"),
    ((6000, 6199), "Banks & lending"),
    ((6798, 6798), "Real estate & homebuilding"), ((6500, 6599), "Real estate & homebuilding"),
    ((1520, 1531), "Real estate & homebuilding"),
    ((6200, 6799), "Investment & insurance"),
    ((3670, 3679), "Semiconductors & electronics"), ((3600, 3699), "Semiconductors & electronics"),
    ((3570, 3579), "Software & internet"), ((7370, 7379), "Software & internet"),
    ((4800, 4899), "Telecom & media"), ((2710, 2799), "Telecom & media"), ((7800, 7899), "Telecom & media"),
    ((0, 999), "Food, agriculture & tobacco"), ((2000, 2199), "Food, agriculture & tobacco"),
    ((5140, 5159), "Food, agriculture & tobacco"), ((5180, 5182), "Food, agriculture & tobacco"),
    ((5200, 5999), "Retail & consumer"), ((2200, 2399), "Retail & consumer"), ((3100, 3199), "Retail & consumer"),
    ((3630, 3639), "Retail & consumer"), ((3940, 3949), "Retail & consumer"), ((5000, 5199), "Retail & consumer"),
    ((2800, 2829), "Chemicals & materials"), ((2840, 2899), "Chemicals & materials"),
    ((2400, 2699), "Chemicals & materials"), ((3000, 3299), "Chemicals & materials"),
    ((8200, 8299), "Education"),
    ((1500, 1799), "Industrials & construction"), ((3400, 3599), "Industrials & construction"),
    ((3800, 3999), "Industrials & construction"), ((8700, 8749), "Industrials & construction"),
    ((7000, 8999), "Business & consumer services"),
]


def sector_for_sic(sic) -> str:
    try:
        code = int(sic)
    except (TypeError, ValueError):
        return "Unclassified"
    for (lo, hi), name in SIC_SECTORS:
        if lo <= code <= hi:
            return name
    return "Unclassified"


def load_sector_overrides() -> dict:
    if not SECTOR_OVERRIDES_PATH.exists():
        return {}
    with SECTOR_OVERRIDES_PATH.open(newline="", encoding="utf-8") as fh:
        return {r["ticker"].strip().upper(): r["sector"].strip()
                for r in csv.DictReader(fh) if (r.get("ticker") or "").strip() and (r.get("sector") or "").strip()}


def lookup_sectors(tickers: set[str], ciks: dict) -> dict:
    """Ticker -> {sic, sic_desc}. Looked up once per ticker from the SEC's
    free submissions API and cached in oge_data/sectors.json."""
    cache = json.loads(SECTOR_CACHE.read_text()) if SECTOR_CACHE.exists() else {}
    missing = sorted(t for t in tickers if t not in cache and ciks.get(t))
    if missing:
        print(f"  looking up industry codes for {len(missing)} new tickers", flush=True)
    ua = os.environ.get("SEC_USER_AGENT", "").strip() or "oge-watch research script"
    failures = 0
    for i, ticker in enumerate(missing):
        try:
            req = urllib.request.Request(SEC_SUBMISSIONS.format(cik=ciks[ticker]),
                                         headers={"User-Agent": ua, "Accept": "application/json"})
            info = json.loads(urllib.request.urlopen(req, timeout=30).read())
            cache[ticker] = {"sic": info.get("sic") or "", "sic_desc": info.get("sicDescription") or ""}
        except Exception as err:
            failures += 1
            if failures == 5:
                print(f"  ! SEC lookups failing ({err}); will retry next run")
            if failures >= 20:
                break
        time.sleep(0.15)  # the SEC allows 10 requests a second
        if i % 200 == 199:
            SECTOR_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    SECTOR_CACHE.parent.mkdir(parents=True, exist_ok=True)
    SECTOR_CACHE.write_text(json.dumps(cache, indent=0, sort_keys=True))
    return cache


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

LOW_CAPTURE = 98.0   # percent of numbered rows read; below this, the alert calls it out


def capture_summary(f: dict, entry: dict) -> str:
    c = entry.get("checks", {})
    confirmed = c.get("confirmed", 0) + c.get("digital", 0)
    flagged = c.get("disagreed", 0)
    rate = entry.get("capture")
    head = f"{f['person']}, {f['doc_type']} posted {f['date']}: "
    if rate is None:
        return "!! " + head + "no numbered rows found; check this report by hand"
    line = (f"{head}{entry['expected_rows'] - len(entry['missing_rows'])} of {entry['expected_rows']} rows read "
            f"({rate:g}%); {confirmed} confirmed, {c.get('resolved', 0)} resolved by the form's rules, "
            f"{flagged} disagreements to check, {c.get('one reading', 0)} read only once")
    if rate < LOW_CAPTURE or entry.get("thin_pages"):
        line = "!! LOW CAPTURE: " + line
        if entry.get("missing_rows"):
            line += f". Missing rows: {', '.join(map(str, entry['missing_rows'][:15]))}"
        if entry.get("thin_pages"):
            line += f". Thin pages: {', '.join(map(str, entry['thin_pages']))}"
    return line


def write_capture_report(out_filings: list[dict], capture_lines: list[str]) -> None:
    """Save a capture report for every transaction report, and alert on the
    ones first seen recently."""
    report = [{k: e.get(k) for k in ("person", "posted", "doc_type", "rows", "expected_rows", "capture",
                                     "missing_rows", "thin_pages", "checks", "url")}
              for e in out_filings if e["is_278t"] and e.get("expected_rows") is not None]
    (DATA_DIR / "capture_report.json").write_text(json.dumps(report, indent=1))
    low = [r for r in report if r["capture"] is not None and r["capture"] < LOW_CAPTURE]
    print(f"\nCapture check: {len(report)} transaction reports; {len(low)} below {LOW_CAPTURE:g}% "
          f"(details in oge_data/capture_report.json)")
    url, email = os.environ.get("NOTIFY_URL", "").strip(), os.environ.get("NOTIFY_EMAIL", "").strip()
    if capture_lines and (url or email):
        import oge_watch
        lines = sorted(capture_lines, key=lambda l: not l.startswith("!!"))
        title = "OGE capture check: problems found" if lines[0].startswith("!!") else "OGE capture check: all rows read"
        oge_watch.notify(url or oge_watch.DEFAULT_NTFY, "\n\n".join(lines), email, title=title)


def row_gaps(rows: list[dict]) -> tuple[int, list[int]]:
    """Rows are numbered consecutively, so gaps are rows the parser missed.
    Misread row numbers ("4173" for 173) would fake huge gaps, so numbers
    that jump far past the run before them are ignored."""
    nums = sorted({r["row"] for r in rows if r["row"] < 10_000})
    kept = []
    for n in nums:
        if not kept or n - kept[-1] <= 25:
            kept.append(n)
    if not kept:
        return 0, []
    missing = sorted(set(range(kept[0], kept[-1] + 1)) - set(kept))
    return kept[-1] - kept[0] + 1, missing


def norm_key(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def ensure_pdf(f: dict) -> Path | None:
    """Find the filing's PDF, downloading it if the watcher's download failed."""
    if not f.get("pdf_url"):
        return None
    import oge_watch
    path = oge_watch.pdf_path(f)
    if path.is_file():
        return path
    got = oge_watch.download_pdf(f)
    return Path(got) if got else None


def _person_key(name: str) -> str:
    return re.sub(r"[^a-z]", "", (name or "").lower())


def _type_matches(doc_type: str, report_type: str, year: str) -> bool:
    d, t = doc_type.lower(), report_type.lower()
    if t == "278-t":
        return d.startswith("278 transaction")
    if "divestiture" in t:
        cd = re.search(r"oge-\d{4}-\d+", t)
        return "divestiture" in d and bool(cd) and cd.group(0) in d
    for word in ("annual", "nominee", "termination", "new entrant", "candidate"):
        if word in t:
            return word in d and (word != "annual" or not year or year in d)
    return False


def attach_requested(pairs: list, transactions: list, matcher) -> int:
    """Add documents received from OGE by request to their 'by request' filings.

    Each received document is matched to the filing OGE lists as request-only
    (same person, report type and posting date, which parse_requested.py
    records). The filing is marked as received and its trades are added.
    """
    docs_path, tx_path = REQUESTED_DIR / "requested_documents.csv", REQUESTED_DIR / "requested_transactions.csv"
    if not docs_path.exists():
        return 0
    with docs_path.open(newline="", encoding="utf-8") as fh:
        docs = list(csv.DictReader(fh))
    by_doc = {}
    if tx_path.exists():
        with tx_path.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                by_doc.setdefault(r["doc_id"], []).append(r)
    used, attached = set(), 0
    for d in sorted(docs, key=lambda d: (d["person"], d.get("filer_signed") or "", d["file_name"])):
        posted = (d.get("matches_oge_entry") or "").split(" | ")[0].strip()
        cands = [(f, e) for f, e in pairs
                 if _person_key(f.get("name")) == _person_key(d["person"])
                 and _type_matches(e["doc_type"], d["report_type"], d.get("report_year", ""))
                 and (not posted or e["posted"] == posted)]
        if not cands:
            print(f"  (received document not matched to a tracked filing: {d['person']}, {d['report_type']}, {d['file_name']})")
            continue
        # OGE sometimes lists several same-day reports as separate entries;
        # give each received document its own entry while any are free.
        f, e = next((c for c in cands if c[1]["id"] not in used), cands[-1])
        used.add(e["id"])
        attached += 1
        e.update(needs_request=False, url="", received=d["received"], status="received from OGE by request")
        e.setdefault("received_docs", []).append({"filed": d.get("filer_signed", ""), "received": d["received"]})
        posted_d = date.fromisoformat(e["posted"]) if re.match(r"\d{4}-\d{2}-\d{2}$", e["posted"]) else None
        for r in by_doc.get(d["doc_id"], []):
            desc = r["description"]
            ticker, company, conf = matcher.match(desc)
            klass = asset_class(desc)
            reasons = [c for c in (r.get("check") or "").split("; ") if c]
            trade_date = r["date"] or None
            if trade_date and posted_d and not (posted_d - timedelta(days=730) <= date.fromisoformat(trade_date) <= posted_d):
                reasons.append(f"date outside the report's window (read as {trade_date})")
            if ticker and conf < 0.95:
                reasons.append("ticker matched approximately")
            amin = int(r["amount_min"]) if r["amount_min"] else None
            amax = int(r["amount_max"]) if r["amount_max"] else None
            transactions.append({
                "id": f"{e['id']}-r{d['doc_id'][:6]}-{r['row']}",
                "filing": e["id"],
                "person": f["person"],
                "date": trade_date,
                "posted": e["posted"],
                "type": classify_type(r["type"]) or "unknown",
                "asset": desc,
                "ticker": ticker,
                "company": company or desc,
                "class": klass,
                "amount_min": amin,
                "amount_max": amax,
                "review": reasons,
                "check": "digital",
                "page": None,
                "row": int(r["row"]),
                "received": d["received"],
                "filed": d.get("filer_signed", ""),
            })
            e["rows"] += 1
    return attached


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse downloaded OGE 278-T PDFs into docs/data/transactions.json")
    ap.add_argument("--reparse", action="store_true", help="ignore the cache and parse every PDF again")
    args = ap.parse_args()

    filings_csv = DATA_DIR / "filings.csv"
    if not filings_csv.exists():
        print("No oge_data/filings.csv yet. Run oge_watch.py first.")
        return 1
    with filings_csv.open(newline="", encoding="utf-8") as fh:
        filings = list(csv.DictReader(fh))

    matcher = TickerMatcher(load_sec(), load_overrides())
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    out_filings, transactions, unmatched, used_cache = [], [], Counter(), set()
    # Reports first found in the last few days get a capture report by alert.
    recent_cutoff = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    capture_lines = []
    pairs, id_seen = [], Counter()
    for f in sorted(filings, key=lambda r: (r["date"], r["person"])):
        filing_id = hashlib.sha1(f"{f['person']}|{f['date']}|{f['doc_type']}|{f['pdf_url'] or f['request_url']}".encode()).hexdigest()[:10]
        # Identical request-only entries (same person, day and type) would
        # otherwise share an id.
        id_seen[filing_id] += 1
        if id_seen[filing_id] > 1:
            filing_id = f"{filing_id}-{id_seen[filing_id]}"
        entry = {
            "id": filing_id, "person": f["person"], "role": f["role"], "posted": f["date"],
            "doc_type": f["doc_type"], "is_278t": f["is_278t"] == "True",
            "url": f["pdf_url"] or f["request_url"], "needs_request": bool(f["request_url"] and not f["pdf_url"]),
            "rows": 0, "ocr_pages": 0, "status": "not a transaction report",
        }
        out_filings.append(entry)
        pairs.append((f, entry))
        if not entry["is_278t"]:
            continue
        pdf = ensure_pdf(f)
        if not pdf:
            entry["status"] = "available by request only" if entry["needs_request"] else "PDF not downloaded"
            continue

        digest = file_hash(pdf)
        cache_path = CACHE_DIR / f"{digest}.json"
        used_cache.add(cache_path.name)
        cached = json.loads(cache_path.read_text()) if cache_path.exists() else None
        if args.reparse or not cached or cached.get("hash") != digest or cached.get("version") != PARSER_VERSION:
            print(f"  parsing {pdf.name}", flush=True)
            parsed = parse_pdf(pdf, year_hint=int(f["date"][:4]) if f["date"][:4].isdigit() else None)
            cached = {"hash": digest, "version": PARSER_VERSION, **parsed}
            cache_path.write_text(json.dumps(cached))
        expected, missing = row_gaps(cached["rows"])
        checks = Counter(r.get("check", "digital") for r in cached["rows"])
        entry.update(rows=len(cached["rows"]), ocr_pages=cached["ocr_pages"],
                     expected_rows=expected, missing_rows=missing,
                     thin_pages=cached.get("thin_pages", []), checks=dict(checks),
                     capture=round(100 * (expected - len(missing)) / expected, 1) if expected else None,
                     status=("no rows found (may need OCR or a manual look)" if not cached["rows"]
                             else f"parsed; {len(missing)} of {expected} numbered rows not found"
                             if missing else "parsed"))
        if missing:
            print(f"    ! {len(missing)} of {expected} rows not found in {pdf.name}: "
                  f"{', '.join(map(str, missing[:20]))}{' …' if len(missing) > 20 else ''}")
        if cached.get("thin_pages"):
            print(f"    ! pages with fewer rows than usual in {pdf.name}: {', '.join(map(str, cached['thin_pages']))}")
        if f.get("first_seen", "")[:10] >= recent_cutoff:
            capture_lines.append(capture_summary(f, entry))

        posted = datetime.strptime(f["date"], "%Y-%m-%d").date() if re.match(r"\d{4}-\d{2}-\d{2}", f["date"]) else None
        for r in cached["rows"]:
            ticker, company, conf = matcher.match(r["description"])
            klass = asset_class(r["description"])
            reasons = []
            if r.get("garbled"):
                reasons.append("row partly unreadable; check the original")
            check = r.get("check", "one reading" if r["ocr"] else "digital")
            if check == "disagreed":
                o = r.get("other_reading", {})
                reasons.append(f"two readings of the scan disagree on {' and '.join(r.get('conflicts', ['details']))} (other reading: "
                               f"{o.get('description', '')[:40]}, {o.get('type') or '?'}, {o.get('date') or '?'}, "
                               f"{'$' + format(o['amount_min'], ',') if o.get('amount_min') else '?'}); check the original")
            elif check == "one reading":
                reasons.append("scanned page read only once; not cross-checked")
            if not r["type"]:
                reasons.append("unclear buy/sell")
            if r["amount_min"] is None:
                reasons.append("unreadable amount")
            elif not r["amount_exact"]:
                reasons.append("amount adjusted to nearest band")
            trade_date = r["date"]
            if trade_date and posted and not (posted - timedelta(days=730) <= date.fromisoformat(trade_date) <= posted):
                # A trade can't happen after its report was posted, and these
                # reports cover recent months. A date outside that window is an
                # OCR misreading (e.g. 2026 read as 2028) or a bond's maturity
                # date picked up by mistake, so it is dropped rather than shown.
                reasons.append(f"unreadable date (read as {trade_date})")
                trade_date = None
            elif not trade_date:
                reasons.append("unreadable date")
            if ticker and conf < 0.95:
                reasons.append("ticker matched approximately")
            if not ticker and klass in ("stock", "option"):
                unmatched[r["description"]] += 1
            transactions.append({
                "id": f"{filing_id}-{r['page']}-{r['row']}",
                "filing": filing_id,
                "person": f["person"],
                "date": trade_date,
                "posted": f["date"],
                "type": r["type"] or "unknown",
                "asset": r["description"],
                "ticker": ticker,
                "company": company or r["description"],
                "class": klass,
                "amount_min": r["amount_min"],
                "amount_max": r["amount_max"],
                "review": reasons,
                "check": check,
                "page": r["page"],
                "row": r["row"],
            })

    received = attach_requested(pairs, transactions, matcher)
    if received:
        print(f"  {received} documents received from OGE by request added")

    # Amended or re-posted reports repeat trades from earlier ones. Keep each
    # trade once, from the most recently posted report that lists it.
    newest_first = sorted(transactions, key=lambda t: t["posted"], reverse=True)
    first_filing, kept = {}, []
    for t in newest_first:
        k = (t["person"], t["date"], norm_key(t["asset"]), t["type"], t["amount_min"])
        owner = first_filing.setdefault(k, t["filing"])
        if owner == t["filing"]:
            kept.append(t)
    dropped = len(transactions) - len(kept)
    transactions = sorted(kept, key=lambda t: (t["date"] or "", t["person"]))
    for e in out_filings:
        e["rows"] = sum(1 for t in transactions if t["filing"] == e["id"]) if e["rows"] else 0

    sectors = lookup_sectors({t["ticker"] for t in transactions if t["ticker"]}, matcher.cik)
    sector_overrides = load_sector_overrides()
    for t in transactions:
        if t["ticker"] in sector_overrides:
            t["sector"] = sector_overrides[t["ticker"]]
        elif t["class"] == "fund":
            t["sector"] = "Funds"
        elif t["ticker"] and t["ticker"] in sectors:
            t["sector"] = sector_for_sic(sectors[t["ticker"]]["sic"])
        elif t["class"] == "bond":
            t["sector"] = "Municipal & other bonds"
        else:
            t["sector"] = "Unclassified"

    for stale in CACHE_DIR.glob("*.json"):
        if stale.name not in used_cache:
            stale.unlink()

    # The roster in oge_watch.py is the source of truth for each official's
    # current role and agency, in the order listed there.
    import oge_watch
    roster = {p["label"]: p for p in oge_watch.PEOPLE}
    order = {p["label"]: i for i, p in enumerate(oge_watch.PEOPLE)}
    people, seen = [], set()
    # Everyone on the roster appears, even with no filings yet, so the page
    # can say so; then anyone found in filings who has since been removed.
    for p in oge_watch.PEOPLE:
        seen.add(p["label"])
        people.append({"name": p["label"], "role": p["role"], "agency": p.get("agency", ""),
                       "start": p.get("start"), "end": p.get("end"), "approx": p.get("approx", False)})
    for f in sorted(filings, key=lambda f: order.get(f["person"], 10_000)):
        if f["person"] not in seen:
            seen.add(f["person"])
            r = roster.get(f["person"], {})
            people.append({"name": f["person"], "role": r.get("role", f["role"]),
                           "agency": r.get("agency", f.get("group", ""))})
    for e in out_filings:
        e["agency"] = roster.get(e["person"], {}).get("agency", "")

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps({
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "people": people,
        "filings": out_filings,
        "transactions": transactions,
    }, separators=(",", ":")))
    if not EVENTS_PATH.exists():
        EVENTS_PATH.write_text(json.dumps({"events": []}, indent=1))

    with (DATA_DIR / "unmatched.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["count", "description"])
        for desc, n in unmatched.most_common():
            w.writerow([n, desc])

    flagged = sum(1 for t in transactions if t["review"])
    matched = sum(1 for t in transactions if t["ticker"])
    write_capture_report(out_filings, capture_lines)

    if dropped:
        print(f"\n(Skipped {dropped} trades repeated in amended or re-posted reports.)")
    print(f"\n{len(transactions)} transactions from {sum(1 for e in out_filings if e['rows'])} reports; "
          f"{matched} matched to tickers, {flagged} flagged for review, "
          f"{len(unmatched)} unmatched stock descriptions (see oge_data/unmatched.csv)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
