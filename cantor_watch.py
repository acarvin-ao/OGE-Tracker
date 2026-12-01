#!/usr/bin/env python3
"""
cantor_watch.py: Cantor Fitzgerald holdings (13F) and deals (EDGAR full-text
search), written to docs/data/cantor.json for docs/cantor.html.

Runs as a step in .github/workflows/oge-watch.yml, after parse_278t.py.

What it does
  1. Holdings. Downloads every quarterly 13F report from the Cantor filers in
     FILERS for quarters ending on or after START_PERIOD, reads the holdings
     table, applies amendments, and keeps (a) every company on the watch list
     (cantor_watchlist.csv), (b) every company an official in the main tracker
     traded, and (c) the largest positions in each report.
  2. Ticker lookup. 13F reports identify stocks by CUSIP, not ticker. CUSIPs
     are matched to tickers with OpenFIGI (free; set the OPENFIGI_API_KEY secret
     to make it faster), then the SEC company list, then cantor_cusips.csv,
     which always wins. Results are cached, so each CUSIP is looked up once.
  3. Deals. Uses EDGAR full-text search to find registration statements,
     prospectuses, 8-Ks and 6-Ks from watch-list companies that name Cantor
     Fitzgerald, then reads each filing to find Cantor's role and the deal size.
     A keyword search also turns up filings from companies not on the list;
     those are shown separately, marked for review.
  4. Filer check. Lists every 13F filer with "Cantor" in its name, so a new
     Cantor entity shows up in the Actions log and in cantor.json.

SEC fair-access rules: at most 10 requests a second, with a User-Agent that
names you. Set the repository variable SEC_USER_AGENT to "Your Name you@example.com"
(the same one parse_278t.py uses).

Caches live in oge_data/cantor/ so the workflow's existing "git add oge_data docs"
commits them.

Usage:  python cantor_watch.py [--skip-holdings] [--skip-deals] [--max-docs N]
"""

import argparse
import csv
import traceback
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "oge_data" / "cantor"
OUT = ROOT / "docs" / "data" / "cantor.json"
WATCHLIST = ROOT / "cantor_watchlist.csv"
CUSIP_OVERRIDES = ROOT / "cantor_cusips.csv"
SEC_TICKERS_CACHE = ROOT / "oge_data" / "sec_company_tickers.json"
TRANSACTIONS = ROOT / "docs" / "data" / "transactions.json"

# Cantor entities that file Form 13F. Confirmed on EDGAR, November 2026.
# Run the script and read the "Cantor 13F filers on EDGAR" lines in the log to
# see whether any other Cantor entity has started filing.
FILERS = [
    {"cik": 1024896, "name": "Cantor Fitzgerald, L.P.", "short": "Main report",
     "note": "The group's main report. It covers Cantor's broker-dealer and trading units, listed unit by unit; most of the Nvidia stock sits in a unit called CF Secured."},
    {"cik": 1710477, "name": "Cantor Fitzgerald Investment Advisors, L.P.", "short": "Investment Advisors",
     "note": "Cantor's asset-management arm, which invests mainly client money."},
]

START_PERIOD = "2024-01-01"   # 13F quarters ending on or after this date
DEAL_START = "2024-01-01"     # deal filings dated on or after this date
TOP_N = 40                    # largest positions kept from each report
DEAL_VERSION = 1              # raise to re-read every deal filing after changing extract_deal()

DEAL_FORMS = ["S-1", "S-1/A", "S-3", "S-3/A", "S-3ASR", "F-1", "F-1/A", "F-3", "F-3/A", "F-3ASR",
              "424B1", "424B2", "424B3", "424B4", "424B5", "424B7", "8-K", "6-K"]

# Keyword searches that look for Cantor deals outside the watch list. Hits are
# kept only when the company's SEC industry code is in DISCOVERY_SICS.
DISCOVERY_QUERIES = [
    '"Cantor Fitzgerald" "data center"',
    '"Cantor Fitzgerald" "bitcoin mining"',
    '"Cantor Fitzgerald" "GPU"',
    '"Cantor Fitzgerald" "semiconductor"',
]
DISCOVERY_SICS = {"3570", "3571", "3572", "3576", "3577", "3578", "3579", "3670", "3672",
                  "3674", "3679", "3825", "4813", "4899", "4911", "4931", "6199", "7370",
                  "7371", "7372", "7373", "7374", "7379"}
DISCOVERY_MAX_HITS = 300      # per keyword query

SEC_MIN_GAP = 0.12            # seconds between SEC requests (under 10 a second)
FIGI_URL = "https://api.openfigi.com/v3/mapping"

_last_sec = 0.0
UA = ""


# ---- Small helpers ---------------------------------------------------------

def log(msg):
    print(msg, flush=True)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, data, compact=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if compact:
        tmp.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    else:
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def norm_name(s):
    """Company names reduced to their core words, for matching."""
    s = re.sub(r"\(.*?\)", " ", str(s or "").upper())
    s = re.sub(r"[^A-Z0-9 ]", " ", s.replace("&", " AND "))
    drop = {"INC", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC", "LLC", "THE",
            "HOLDINGS", "HLDGS", "GROUP", "CLASS", "CL", "COM", "NEW", "SA", "NV", "AG", "SE", "LP"}
    return " ".join(w for w in s.split() if w not in drop)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(el, name, default=""):
    for c in el.iter():
        if local(c.tag) == name:
            return (c.text or "").strip()
    return default


# ---- HTTP --------------------------------------------------------------------

def sec_get(url, as_json=False, tries=4):
    """GET from sec.gov, politely: rate-limited, retried on 429 and 5xx."""
    global _last_sec
    for attempt in range(tries):
        wait = SEC_MIN_GAP - (time.time() - _last_sec)
        if wait > 0:
            time.sleep(wait)
        _last_sec = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
            text = body.decode("utf-8", errors="replace")
            return json.loads(text) if as_json else text
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429) or e.code >= 500:
                pause = 2 ** attempt * (10 if e.code in (403, 429) else 2)
                log(f"  ! SEC returned {e.code} for {url}; waiting {pause}s")
                time.sleep(pause)
                continue
            log(f"  ! SEC returned {e.code} for {url}")
            return None
        except ValueError as e:   # a page that should have been JSON wasn't
            log(f"  ! unreadable response from {url}: {e}")
            return None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            log(f"  ! {e} for {url}; retrying")
            time.sleep(2 ** attempt * 2)
    log(f"  ! gave up on {url}")
    return None


def figi_post(jobs, key):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-OPENFIGI-APIKEY"] = key
    req = urllib.request.Request(FIGI_URL, data=json.dumps(jobs).encode(), headers=headers, method="POST")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(20 * (attempt + 1))
                continue
            log(f"  ! OpenFIGI returned {e.code}")
            return None
        except (urllib.error.URLError, TimeoutError) as e:
            log(f"  ! OpenFIGI: {e}")
            time.sleep(5)
    return None


# ---- Reference data --------------------------------------------------------

def load_watchlist():
    rows = []
    if WATCHLIST.exists():
        with WATCHLIST.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                t = (r.get("ticker") or "").strip().upper()
                if t:
                    rows.append({"ticker": t, "category": (r.get("category") or "").strip(),
                                 "name": (r.get("name") or "").strip()})
    return rows


def load_sec_tickers():
    """SEC company list (ticker, CIK, name). Shared with parse_278t.py's cache."""
    data = read_json(SEC_TICKERS_CACHE, None)
    age_ok = SEC_TICKERS_CACHE.exists() and time.time() - SEC_TICKERS_CACHE.stat().st_mtime < 7 * 86400
    if not data or not age_ok:
        fresh = sec_get("https://www.sec.gov/files/company_tickers.json", as_json=True)
        if fresh:
            data = fresh
            write_json(SEC_TICKERS_CACHE, data)
    rows = list((data or {}).values()) if isinstance(data, dict) else (data or [])
    return [{"ticker": str(r.get("ticker", "")).upper(), "cik": int(r.get("cik_str", 0)),
             "title": r.get("title", "")} for r in rows if r.get("ticker")]


def official_tickers():
    data = read_json(TRANSACTIONS, {})
    return {t.get("ticker") for t in data.get("transactions", []) if t.get("ticker")}


# ---- 1. Holdings (13F) -------------------------------------------------------

def filing_list(cik):
    sub = sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", as_json=True)
    if not sub:
        log(f"  ! no submissions data for CIK {cik}")
        return []
    blocks = [sub.get("filings", {}).get("recent", {})]
    for extra in sub.get("filings", {}).get("files", []):
        # Older pages; only needed if the start date reaches back past the recent list.
        if extra.get("filingTo", "9999") >= START_PERIOD:
            more = sec_get("https://data.sec.gov/submissions/" + extra["name"], as_json=True)
            if more:
                blocks.append(more)
    out = []
    for b in blocks:
        for i, form in enumerate(b.get("form", [])):
            if form not in ("13F-HR", "13F-HR/A"):
                continue
            period = b["reportDate"][i]
            if period and period >= START_PERIOD:
                out.append({"cik": cik, "form": form, "accession": b["accessionNumber"][i],
                            "filed": b["filingDate"][i], "period": period})
    return sorted(out, key=lambda r: (r["period"], r["filed"]))


def parse_13f(cik, accession):
    """Read one 13F filing: cover page facts plus its holdings rows."""
    cached = CACHE / "13f" / f"{accession}.json"
    if cached.exists():
        return read_json(cached, None)
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/"
    idx = sec_get(base + "index.json", as_json=True)
    if not idx:
        return None
    names = [it["name"] for it in idx.get("directory", {}).get("item", [])]
    xmls = [n for n in names if n.lower().endswith(".xml")]

    managers, amend_type, cover = {}, "", None
    for n in xmls:
        if n.lower() == "primary_doc.xml" or n.lower().startswith("primary"):
            text = sec_get(base + n)
            if text:
                try:
                    cover = ET.fromstring(text.encode())
                except ET.ParseError as e:
                    log(f"  ! couldn't parse {n} in {accession}: {e}")
    if cover is not None:
        amend_type = child_text(cover, "amendmentType")
        for el in cover.iter():
            if local(el.tag) == "otherManager2":
                seq = child_text(el, "sequenceNumber")
                nm = child_text(el, "name")
                if seq:
                    managers[seq] = nm

    rows, found = [], False
    for n in xmls:
        if n.lower().startswith("primary"):
            continue
        text = sec_get(base + n)
        if not text:
            continue
        try:
            root = ET.fromstring(text.encode())
        except ET.ParseError as e:
            log(f"  ! couldn't parse {n} in {accession}: {e}")
            continue
        if local(root.tag) != "informationTable":
            continue
        found = True
        for it in root:
            if local(it.tag) != "infoTable":
                continue
            pc = child_text(it, "putCall").lower()
            kind = "put" if pc == "put" else "call" if pc == "call" else (
                "principal" if child_text(it, "sshPrnamtType").upper() == "PRN" else "shares")
            om = re.split(r"[,\s]+", child_text(it, "otherManager"))
            units = sorted({managers.get(m, f"Unit {m}") for m in om if m})
            try:
                value = int(float(child_text(it, "value") or 0))
                amount = int(float(child_text(it, "sshPrnamt") or 0))
            except ValueError:
                continue
            rows.append({"issuer": child_text(it, "nameOfIssuer"), "class": child_text(it, "titleOfClass"),
                         "cusip": child_text(it, "cusip").upper(), "kind": kind,
                         "value": value, "shares": amount, "units": units})
        break
    result = {"cik": cik, "accession": accession, "amendment_type": amend_type.upper(),
              "url": base, "rows": rows}
    # Only remember filings that read cleanly, so a bad download is retried next run.
    # (A 13F-HR/A that only fixes the cover page has no holdings table at all.)
    if found or amend_type.upper() not in ("", "RESTATEMENT", "NEW HOLDINGS"):
        write_json(cached, result, compact=True)
    elif amend_type.upper() == "" and not found:
        return None
    return result


def collect_holdings():
    """Returns (reports, rows) with amendments applied, one report per filer and quarter."""
    reports, rows = [], []
    for filer in FILERS:
        log(f"13F reports for {filer['name']} (CIK {filer['cik']})")
        filings = filing_list(filer["cik"])
        by_period = {}
        for f in filings:
            by_period.setdefault(f["period"], []).append(f)
        for period, fs in sorted(by_period.items()):
            current, used = None, []
            for f in sorted(fs, key=lambda r: r["filed"]):
                parsed = parse_13f(f["cik"], f["accession"])
                if not parsed:
                    log(f"  ! couldn't read {f['accession']}")
                    continue
                if f["form"] == "13F-HR" or current is None or parsed["amendment_type"] == "RESTATEMENT":
                    current = list(parsed["rows"])
                    used = [f | {"url": parsed["url"]}]
                elif parsed["amendment_type"] == "NEW HOLDINGS":
                    current += parsed["rows"]
                    used.append(f | {"url": parsed["url"]})
                # Other amendment types (cover-page fixes) don't change holdings.
            if current is None:
                continue
            main = used[0]
            reports.append({"filer": filer["cik"], "period": period, "filed": used[-1]["filed"],
                            "form": main["form"], "accession": main["accession"],
                            "url": main["url"], "amended": len(used) > 1 or main["form"].endswith("/A"),
                            "positions": len(current), "total_value": sum(r["value"] for r in current)})
            for r in current:
                rows.append(r | {"filer": filer["cik"], "period": period})
            log(f"  {period}: {len(current):,} positions, ${sum(r['value'] for r in current)/1e9:,.2f}B reported")
    return reports, rows


def map_cusips(rows, sec_list):
    """CUSIP -> {ticker, name, source}. Overrides beat OpenFIGI, which beats name matching."""
    cache = read_json(CACHE / "cusip_map.json", {})
    key = os.environ.get("OPENFIGI_API_KEY", "").strip()
    best = {}
    for r in rows:
        c = r["cusip"]
        if c and len(c) >= 8:
            b = best.setdefault(c, {"value": 0, "issuer": r["issuer"]})
            b["value"] = max(b["value"], r["value"])
    todo = sorted((c for c in best if c not in cache), key=lambda c: -best[c]["value"])
    batch = 100 if key else 10
    max_calls = 150 if key else 60          # about 2.5 minutes a run without a key
    gap = 0.3 if key else 2.6               # OpenFIGI: 25 requests a minute without a key
    calls = 0
    if todo:
        log(f"Looking up {len(todo):,} new CUSIPs with OpenFIGI ({'with' if key else 'without'} an API key)")
    for i in range(0, len(todo), batch):
        if calls >= max_calls:
            log(f"  stopped after {calls} OpenFIGI requests; the rest will be looked up next run")
            break
        chunk = todo[i:i + batch]
        res = figi_post([{"idType": "ID_CUSIP", "idValue": c, "exchCode": "US"} for c in chunk], key)
        calls += 1
        time.sleep(gap)
        if res is None:
            break
        for c, item in zip(chunk, res):
            data = (item or {}).get("data") or []
            pick = next((d for d in data if d.get("marketSector") == "Equity" and d.get("ticker")), None) or \
                next((d for d in data if d.get("ticker")), None)
            cache[c] = {"ticker": pick["ticker"].replace("/", "-").upper(), "name": pick.get("name", ""),
                        "source": "openfigi"} if pick else {"ticker": None, "source": "openfigi-none"}
    write_json(CACHE / "cusip_map.json", cache)

    by_name = {}
    for s in sec_list:
        by_name.setdefault(norm_name(s["title"]), s["ticker"])
    out = {}
    for c, b in best.items():
        hit = cache.get(c)
        if hit and hit.get("ticker"):
            out[c] = hit
        else:
            t = by_name.get(norm_name(b["issuer"]))
            if t:
                out[c] = {"ticker": t, "source": "name-match"}
    if CUSIP_OVERRIDES.exists():
        with CUSIP_OVERRIDES.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                c = (r.get("cusip") or "").strip().upper()
                t = (r.get("ticker") or "").strip().upper()
                if c and t:
                    out[c] = {"ticker": t, "source": "override"}
    return out


def build_positions(rows, cusips, keep_tickers):
    """Combine each report's rows per stock and kind; keep the ones the page needs."""
    agg = {}
    for r in rows:
        k = (r["filer"], r["period"], r["cusip"], r["kind"])
        a = agg.get(k)
        if not a:
            a = agg[k] = {"filer": r["filer"], "period": r["period"], "cusip": r["cusip"],
                          "issuer": r["issuer"], "kind": r["kind"], "shares": 0, "value": 0, "units": {}}
        a["shares"] += r["shares"]
        a["value"] += r["value"]
        for u in r["units"] or ["(not specified)"]:
            # A row shared by several units is counted once in the total and
            # shown under each unit; see the note on the page.
            a["units"][u] = a["units"].get(u, 0) + r["shares"]
    top = set()
    groups = {}
    for a in agg.values():
        groups.setdefault((a["filer"], a["period"]), []).append(a)
    for g in groups.values():
        for a in sorted(g, key=lambda x: -x["value"])[:TOP_N]:
            top.add(id(a))
    out = []
    for a in agg.values():
        t = (cusips.get(a["cusip"]) or {}).get("ticker")
        if not (id(a) in top or (t and t in keep_tickers)):
            continue
        rec = {"filer": a["filer"], "period": a["period"], "ticker": t, "issuer": a["issuer"],
               "cusip": a["cusip"], "kind": a["kind"], "shares": a["shares"], "value": a["value"]}
        if len(a["units"]) > 1 or "(not specified)" not in a["units"]:
            rec["units"] = sorted(a["units"].items(), key=lambda kv: -kv[1])
        out.append(rec)
    out.sort(key=lambda r: (r["period"], r["filer"], -r["value"]))
    return out


# ---- 2. Deals (EDGAR full-text search) ---------------------------------------

def efts(params):
    q = urllib.parse.urlencode(params, safe=',"')
    return sec_get("https://efts.sec.gov/LATEST/search-index?" + q, as_json=True)


def search_hits(query, ciks=None, max_hits=500):
    hits, start = [], 0
    while start < max_hits:
        params = {"q": query, "forms": ",".join(DEAL_FORMS), "dateRange": "custom",
                  "startdt": DEAL_START, "enddt": date.today().isoformat(), "from": start}
        if ciks:
            params["ciks"] = ",".join(f"{c:010d}" for c in ciks)
        res = efts(params)
        page = ((res or {}).get("hits") or {}).get("hits") or []
        if not page:
            break
        hits += page
        start += len(page)
        total = (((res or {}).get("hits") or {}).get("total") or {}).get("value", 0)
        if start >= total:
            break
    return hits


ROLE_PATTERNS = [
    ("Sales agent (at-the-market offering)", r"controlled equity offering|sales agent|as (?:our |the )?(?:sales )?agent|at[- ]the[- ]market"),
    ("Placement agent", r"placement agent"),
    ("Book-running manager", r"book[- ]?running manager|bookrunner"),
    ("Underwriter", r"underwriter|underwriting agreement"),
    ("Dealer-manager", r"dealer[- ]manager"),
    ("Financial adviser", r"financial advis[eo]r|fairness opinion"),
    ("SPAC sponsor or partner", r"cantor equity partners|cf acquisition corp"),
]
NOT_A_DEAL = r"conference|analyst|price target|research coverage|initiated coverage|fireside"


def html_to_text(text):
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text)


def money_to_int(num, unit):
    try:
        n = float(num.replace(",", ""))
    except ValueError:
        return None
    unit = (unit or "").lower()
    if unit.startswith("billion"):
        n *= 1e9
    elif unit.startswith("million"):
        n *= 1e6
    return int(n) if n >= 1e5 else None


SIZE_PATTERNS = [
    r"aggregate (?:gross )?(?:offering|sales) price of up to \$\s?([\d,.]+)\s*(million|billion)?",
    r"(?:offer and sell|sell|issue)[^.$]{0,120}?up to \$\s?([\d,.]+)\s*(million|billion)?",
    r"up to \$\s?([\d,.]+)\s*(million|billion)? of (?:our|its|the company.s) (?:ordinary shares|common stock|class a|american depositary)",
    r"gross proceeds (?:to us )?of (?:approximately )?\$\s?([\d,.]+)\s*(million|billion)?",
    r"aggregate (?:principal amount|offering amount) of \$\s?([\d,.]+)\s*(million|billion)?",
]


def extract_deal(text):
    """Cantor's role, deal size and a short quote from one filing's text."""
    plain = html_to_text(text)
    spots = [m.start() for m in re.finditer(r"Cantor", plain)]
    if not spots:
        return None
    windows = [plain[max(0, s - 400): s + 400] for s in spots[:60]]
    scores = {}
    for w in windows:
        for i, (role, pat) in enumerate(ROLE_PATTERNS):
            if re.search(pat, w, re.I):
                scores[role] = scores.get(role, 0) + 1
    if not scores:
        role = "Not a deal" if any(re.search(NOT_A_DEAL, w, re.I) for w in windows) else "Named in filing"
    else:
        order = [r for r, _ in ROLE_PATTERNS]
        role = max(scores, key=lambda r: (scores[r], -order.index(r)))

    size, size_text = None, ""
    near = " ".join(windows)
    # A bare "up to $X" is only trusted close to Cantor's name.
    for scope, pats in ((near, SIZE_PATTERNS + [r"\bup to \$\s?([\d,.]+)\s*(million|billion)"]), (plain[:40000], SIZE_PATTERNS)):
        for pat in pats:
            m = re.search(pat, scope, re.I)
            if m:
                size = money_to_int(m.group(1), m.group(2))
                if size:
                    size_text = m.group(0)[:160]
                    break
        if size:
            break

    quote = ""
    stop = re.compile(r"(?<!\bCo)(?<!\bInc)(?<!\bLtd)(?<!\bCorp)(?<!\bNo)(?<!\b[A-Z])\.\s")
    for s in spots[:60]:
        ends = [m.end() for m in stop.finditer(plain, max(0, s - 400), s)]
        a = ends[-1] if ends else max(0, s - 200)
        m = stop.search(plain, s)
        b = m.start() + 1 if m and m.start() - s < 500 else s + 250
        sent = plain[a:b].strip()
        if re.search(r"agent|underwrit|manager|advis|offering", sent, re.I):
            quote = sent
            break
    if len(quote) > 280:
        quote = quote[:277].rsplit(" ", 1)[0] + "…"
    return {"role": role, "size": size, "size_text": size_text, "quote": quote}


def collect_deals(watch, sec_list, max_docs):
    by_ticker = {s["ticker"]: s for s in sec_list}
    by_cik = {}
    for s in sec_list:
        by_cik.setdefault(s["cik"], s)
    cat_of = {w["ticker"]: w["category"] for w in watch}
    store = read_json(CACHE / "deals.json", {})   # accession -> deal record
    filings = {}

    def add(hit, source):
        src = hit.get("_source", {})
        adsh = src.get("adsh")
        if not adsh:
            return
        fname = hit.get("_id", ":").split(":", 1)[1]
        f = filings.setdefault(adsh, {"adsh": adsh, "ciks": src.get("ciks", []), "form": src.get("form") or (src.get("root_forms") or [""])[0],
                                      "date": src.get("file_date"), "names": src.get("display_names", []),
                                      "sics": src.get("sics", []), "docs": [], "source": source})
        f["docs"].append({"file": fname, "type": src.get("file_type", "")})
        if source == "watch":
            f["source"] = "watch"

    ciks = [by_ticker[w["ticker"]]["cik"] for w in watch if w["ticker"] in by_ticker]
    missing = [w["ticker"] for w in watch if w["ticker"] not in by_ticker]
    if missing:
        log(f"  watch-list tickers not in the SEC list (check spelling): {', '.join(missing)}")
    log(f"Searching EDGAR for Cantor in filings by {len(ciks)} watch-list companies")
    for i in range(0, len(ciks), 1):
        cik = ciks[i]
        hits = search_hits('"Cantor Fitzgerald"', ciks=[cik])
        kept = [h for h in hits if cik in [int(c) for c in h.get("_source", {}).get("ciks", [])]]
        if len(kept) < len(hits):
            log(f"  ! {len(hits) - len(kept)} search hits for CIK {cik} were for other companies; dropped")
        for h in kept:
            add(h, "watch")
    log("Keyword searches for companies not on the watch list")
    for q in DISCOVERY_QUERIES:
        hits = search_hits(q, max_hits=DISCOVERY_MAX_HITS)
        n = 0
        for h in hits:
            src = h.get("_source", {})
            if set(src.get("sics", [])) & DISCOVERY_SICS:
                add(h, "keyword")
                n += 1
        log(f"  {q}: {len(hits)} hits, {n} from tech, mining or power companies")

    fetched = 0
    for adsh, f in sorted(filings.items(), key=lambda kv: kv[1]["date"] or "", reverse=True):
        if adsh in store and store[adsh].get("checked") and store[adsh].get("v") == DEAL_VERSION:
            store[adsh]["source"] = "watch" if f["source"] == "watch" else store[adsh].get("source", "keyword")
            continue
        if fetched >= max_docs:
            continue
        cik = int(f["ciks"][0]) if f["ciks"] else 0
        # Exhibit 1.x is usually the sales or underwriting agreement itself.
        docs = sorted(f["docs"], key=lambda d: (not d["type"].upper().startswith("EX-1"), d["type"].upper().startswith("EX")))
        info = None
        used = None
        read_any = False
        for d in docs[:2]:
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{d['file']}"
            text = sec_get(url)
            fetched += 1
            if not text:
                continue
            read_any = True
            got = extract_deal(text)
            if got and (info is None or (info["role"] in ("Named in filing", "Not a deal") and got["role"] not in ("Named in filing", "Not a deal"))):
                info, used = got, url
            if info and info["role"] not in ("Named in filing", "Not a deal") and info["size"]:
                break
        co = by_cik.get(cik, {})
        name = co.get("title") or re.sub(r"\s*\(.*$", "", (f["names"] or [""])[0]).strip()
        store[adsh] = {"id": adsh, "date": f["date"], "form": f["form"], "cik": cik, "company": name,
                       "ticker": co.get("ticker"), "category": cat_of.get(co.get("ticker"), ""),
                       "source": f["source"], "url": used or f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/",
                       "index_url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{adsh}-index.html",
                       "checked": read_any, "v": DEAL_VERSION}
        if info:
            store[adsh].update(info)
    if fetched >= max_docs:
        log(f"  read {fetched} documents (the limit for one run); the rest will be read next run")
    write_json(CACHE / "deals.json", store)
    deals = [d for d in store.values() if d.get("role") and d["role"] != "Not a deal"]
    deals.sort(key=lambda d: d["date"] or "", reverse=True)
    for d in deals:
        d.pop("checked", None)
        d.pop("v", None)
    return deals


def check_filers():
    """Every 13F filer with Cantor in its name, as a cross-check on FILERS."""
    seen = {}
    start = 0
    while start < 400:
        res = efts({"q": '"Cantor Fitzgerald"', "forms": "13F-HR", "dateRange": "custom",
                    "startdt": START_PERIOD, "enddt": date.today().isoformat(), "from": start})
        page = ((res or {}).get("hits") or {}).get("hits") or []
        if not page:
            break
        for h in page:
            src = h.get("_source", {})
            for cik, nm in zip(src.get("ciks", []), src.get("display_names", [])):
                if "CANTOR" in nm.upper():
                    seen[int(cik)] = re.sub(r"\s*\(CIK.*$", "", nm).strip()
        start += len(page)
    known = {f["cik"] for f in FILERS}
    log("Cantor 13F filers on EDGAR:")
    for cik, nm in sorted(seen.items()):
        log(f"  {cik}: {nm}{'' if cik in known else '   <-- NOT TRACKED; consider adding to FILERS'}")
    return [{"cik": c, "name": n, "tracked": c in known} for c, n in sorted(seen.items())]


# ---- Main ------------------------------------------------------------------

def main():
    global UA
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-holdings", action="store_true")
    ap.add_argument("--skip-deals", action="store_true")
    ap.add_argument("--max-docs", type=int, default=250, help="filing documents to read per run")
    args = ap.parse_args()

    UA = os.environ.get("SEC_USER_AGENT", "").strip()
    if not UA:
        log("! SEC_USER_AGENT is empty. In the repo, go to Settings > Secrets and variables > Actions > Variables")
        log("  and make sure SEC_USER_AGENT exists, set to \"Your Name you@example.com\". The SEC blocks requests without one.")
        return 1
    if "@" not in UA:
        log("! SEC_USER_AGENT has no email address; the SEC may block requests. Use \"Your Name you@example.com\".")
    log(f"Using SEC_USER_AGENT \"{UA}\"")
    CACHE.mkdir(parents=True, exist_ok=True)

    old = read_json(OUT, {})
    watch = load_watchlist()
    try:
        sec_list = load_sec_tickers()
    except Exception:
        log("! couldn't load the SEC company list:\n" + traceback.format_exc())
        sec_list = []
    out = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "filers": [{"cik": f["cik"], "name": f["name"], "short": f.get("short", f["name"]), "note": f["note"]} for f in FILERS],
           "watchlist": watch}

    try:
        out["filers_on_edgar"] = check_filers()
    except Exception as e:  # a lookup problem shouldn't stop the run
        log(f"! filer check failed: {e}")
        out["filers_on_edgar"] = old.get("filers_on_edgar", [])

    problems = []
    for k in ("reports", "positions", "complete_tickers", "deals"):
        out[k] = old.get(k, [])   # kept if a section below fails

    if not args.skip_holdings:
        try:
            reports, rows = collect_holdings()
            cusips = map_cusips(rows, sec_list)
            keep = {w["ticker"] for w in watch} | official_tickers()
            out["reports"] = reports
            out["positions"] = build_positions(rows, cusips, keep)
            out["complete_tickers"] = sorted(keep)   # every quarter recorded for these, held or not
            unmapped = sorted({(r["cusip"], r["issuer"]) for r in rows if r["cusip"] not in cusips and r["value"] > 5e6})
            with (CACHE / "unmapped_cusips.csv").open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["cusip", "issuer"])
                w.writerows(unmapped)
            log(f"Kept {len(out['positions']):,} positions; {len(unmapped)} CUSIPs over $5M have no ticker yet (oge_data/cantor/unmapped_cusips.csv)")
        except Exception:
            problems.append("holdings")
            log("! The holdings step failed; keeping the previous holdings data. Details:")
            log(traceback.format_exc())

    if not args.skip_deals:
        try:
            out["deals"] = collect_deals(watch, sec_list, args.max_docs)
            log(f"{len(out['deals'])} filings name Cantor in a deal role")
        except Exception:
            problems.append("deals")
            log("! The deals step failed; keeping the previous deals data. Details:")
            log(traceback.format_exc())

    write_json(OUT, out, compact=True)
    log(f"Wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size/1024:,.0f} KB)")
    if problems:
        log(f"! Finished with problems in: {', '.join(problems)}. Search this log for '!' lines.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
