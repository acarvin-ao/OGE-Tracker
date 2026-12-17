#!/usr/bin/env python3
"""
oge_documents.py: read the documents behind OGE's disclosures table to find
each person's position title, when they started (date confirmed), and when
they left (termination date).

Input: oge_data/table_export/oge_table_since_2025.csv (from export_oge_table.py)

For each person it reads, where OGE posts them as PDFs:
  * their most recent filing,
  * every Certification of Ethics Agreement Compliance (Senate-confirmed
    appointees: gives Position Title, Agency, Date Ethics Agreement Signed
    and Date Confirmed),
  * every Termination report (gives the termination date).
Documents OGE only releases by request (Form 201) cannot be read here; they
are listed as such.

Each PDF is read on its first two pages: fillable form fields first, then
the text layer with word positions, then OCR for scans.

Output (oge_data/documents/):
  documents.csv   one row per document read: what it says
  people.csv      one row per person: title, agency, date confirmed,
                  termination date, each with the document it came from
  doc_text.jsonl  the extracted fields and text of each document, kept so
                  the parsing can be checked and improved without the PDFs
  run_info.json   counts

Usage:
    python oge_documents.py               # everything
    python oge_documents.py --limit 40    # a quick sample
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import sys
import time
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pdfplumber

import oge_watch

SRC = Path("oge_data/table_export/oge_table_since_2025.csv")
OUT = Path("oge_data/documents")
CACHE = OUT / "parsed_cache"          # results per PDF, so reruns skip finished ones
PARSER_VERSION = 1

MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
DATE_RE = (r"(\d{1,2}\s?\d?/\d{1,2}/\d{2,4}|\d{1,2}-\d{1,2}-\d{2,4}|" + MONTHS + r" \d{1,2}(?:st|nd|rd|th)?,? \d{4}"
           r"|\d{1,2} " + MONTHS + r",? \d{4})")


def kind_of(doc_type: str) -> str:
    t = doc_type.lower()
    if "certification of ethics agreement" in t:
        return "certification"
    if t.startswith("termination"):
        return "termination"
    if t.startswith("ethics agreement"):
        return "ethics agreement"
    if t.startswith("278 transaction"):
        return "transaction"
    if t.startswith("nominee"):
        return "nominee"
    if t.startswith("annual"):
        return "annual"
    return "other"


def posted(row: dict) -> bool:
    link = row.get("Type link", "")
    return bool(link) and "Request" not in link and "contact-list" not in link and "Request" not in row["Type"]


def to_iso(text: str) -> str:
    """A date as YYYY-MM-DD, or "" when it can't be read as a real date in
    2024-2027 (OCR misreadings such as "April 59 2025" stay blank)."""
    text = text.strip().rstrip(".,")
    text = re.sub(r"(?<=\d)\s(?=\d?/)", "", text)                  # OCR: "1 0/7/2025" -> "10/7/2025"
    text = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", text)              # "October 7th"
    text = re.sub(r"\bSept\b\.?", "Sep", text)
    text = re.sub(r"\b([A-Z][a-z]{2})[a-z]*\.?(?=\s)", lambda m: m.group(1), text)   # month names -> "Oct"
    text = re.sub(r"\s+", " ", text).replace(" ,", ",")
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%b %d, %Y", "%b %d %Y", "%d %b %Y", "%d %b, %Y"):
        try:
            d = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return d.strftime("%Y-%m-%d") if 2024 <= d.year <= 2027 else ""
    return ""


# --------------------------------------------------------------------------
# Reading a PDF
# --------------------------------------------------------------------------

def form_fields(data: bytes) -> dict:
    try:
        from pypdf import PdfReader
        fields = PdfReader(io.BytesIO(data)).get_fields() or {}
        out = {}
        for name, f in fields.items():
            v = f.get("/V") if hasattr(f, "get") else None
            if v not in (None, "", "/Off") and len(str(v)) <= 2000:
                out[str(name)] = str(v)
        return out
    except Exception:
        return {}


def lines_with_positions(page) -> list[str]:
    """Rebuild lines from word positions, keeping words that sit side by
    side on one line, so a label and the value printed beside it stay
    together."""
    words = page.extract_words(keep_blank_chars=False, use_text_flow=False, extra_attrs=["size"])
    words.sort(key=lambda w: (round(w["top"] / 3), w["x0"]))
    lines, cur, top = [], [], None
    for w in words:
        if top is None or abs(w["top"] - top) <= 3:
            cur.append(w)
            top = w["top"] if top is None else top
        else:
            lines.append(cur)
            cur, top = [w], w["top"]
    if cur:
        lines.append(cur)
    out = []
    for line in lines:
        line.sort(key=lambda w: w["x0"])
        text, last_x1 = "", None
        for w in line:
            gap = (w["x0"] - last_x1) if last_x1 is not None else 0
            text += ("   " if gap > 12 else " ") + w["text"] if text else w["text"]
            last_x1 = w["x1"]
        out.append(text.strip())
    return out


def ocr_text(page) -> str:
    try:
        import pytesseract
        img = page.to_image(resolution=300).original
        return pytesseract.image_to_string(img, config="--psm 6")
    except Exception as err:
        return f"[OCR failed: {err}]"


def read_pdf(data: bytes) -> dict:
    fields = form_fields(data)
    texts, ocr = [], False
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages[:2]:
            lines = lines_with_positions(page)
            text = "\n".join(lines)
            if len(re.sub(r"\s", "", text)) < 120 or not re.search(r"[A-Za-z]{4,}", text):
                text = ocr_text(page)
                ocr = True
            texts.append(text)
    return {"fields": fields, "text": "\n\f\n".join(texts), "ocr": ocr}


# --------------------------------------------------------------------------
# Finding the details
# --------------------------------------------------------------------------

LABELS = {
    "name": r"Appointee.?s Name|Filer.?s Name",
    "title": r"Position Title|Position(?=\s*:)",
    "agency": r"Agency(?: Name)?",
    "ea_signed": r"Date Ethics Agreement Signed",
    "confirmed": r"Date Confirmed|Date of Confirmation|Date Appointed|Date Entered (?:on )?Duty",
    "terminated": r"Termination Date|Date of Termination|Date Terminated",
}


# OGE's fillable certification names section 1's boxes "to be completed by
# OGE", "..._2" and so on, in the order the form lists them.
OGE_BOXES = {"to be completed by OGE": "name", "to be completed by OGE_2": "title",
             "to be completed by OGE_3": "agency", "to be completed by OGE_4": "ea_signed",
             "to be completed by OGE_5": "confirmed"}


def from_fields(fields: dict) -> dict:
    out = {key: fields[box].strip() for box, key in OGE_BOXES.items() if fields.get(box, "").strip()}
    for key, pattern in LABELS.items():
        if key in out:
            continue
        for name, value in fields.items():
            if re.search(pattern, name, re.I) and value.strip() and len(value) < 300:
                out[key] = value.strip()
                break
    return out


def value_after(lines: list[str], pattern: str, want_date: bool = False) -> str:
    """The value on the same line after a label, or on the next line if the
    label stands alone."""
    rx = re.compile(r"(?:^|\b)(?:[a-f]\.\s*)?(?:" + pattern + r")\s*:?\s*(.*)$", re.I)
    for i, line in enumerate(lines):
        m = rx.search(line)
        if not m:
            continue
        rest = m.group(1).strip(" :.-_")
        if want_date:
            d = re.search(DATE_RE, rest)
            if d:
                return d.group(1)
            if i + 1 < len(lines):
                d = re.match(r"\s*" + DATE_RE, lines[i + 1])
                if d:
                    return d.group(1)
            continue
        if rest and not is_label(rest):
            return rest
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if nxt and ":" not in nxt[:40] and not is_label(nxt) and not re.match(r"\s*" + DATE_RE, nxt):
            return nxt
    return ""


ANY_LABEL = re.compile(r"(?i)^\s*(?:[a-f]\.\s*)?(?:" + "|".join(LABELS.values()) +
                       r"|Due Date|Ethics Agreement Compliance|Appointee|Filer|Signature)\b")


def is_label(text: str) -> bool:
    return bool(ANY_LABEL.match(text)) or bool(re.search(r"(?i)\b(Agency|Date|Name|Title)\b\s*:", text))


def parse_certification(lines: list[str]) -> dict:
    out = {k: value_after(lines, LABELS[k]) for k in ("name", "title", "agency")}
    out["ea_signed"] = value_after(lines, LABELS["ea_signed"], want_date=True)
    out["confirmed"] = value_after(lines, LABELS["confirmed"], want_date=True)
    if not out["confirmed"]:
        # Labels and values sometimes come out in separate runs; the first
        # dates in section 1 are then, in order, signed / confirmed / due.
        head = "\n".join(lines[:60])
        dates = re.findall(DATE_RE, head)
        if len(dates) >= 2:
            out["ea_signed"] = out["ea_signed"] or dates[0]
            out["confirmed"] = dates[1]
            out["note"] = "dates matched to labels by order"
    return out


def parse_report(lines: list[str]) -> dict:
    """278e reports (termination, annual, transaction): filer, position,
    appointment month and termination date."""
    out = {"name": "", "title": "", "agency": "",
           "terminated": value_after(lines, LABELS["terminated"], want_date=True)}
    # Integrity.gov reports: "Filer's Information", then the name, then
    # "Position, Agency" on the next line.
    for i, line in enumerate(lines):
        if re.match(r"(?i)\s*Filer.?s Information\s*$", line) and i + 2 < len(lines):
            name, pos = lines[i + 1].strip(), lines[i + 2].strip()
            if not is_label(pos) and not re.search(DATE_RE, pos) and "Positions Held" not in pos:
                out["name"] = name
                title, _, agency = pos.rpartition(", ")
                out["title"], out["agency"] = (title, agency) if title else (pos, "")
            break
    if not out["title"]:
        out["title"] = value_after(lines, r"Position(?: Title)?(?=\s*:)")
        out["agency"] = out["agency"] or value_after(lines, r"Agency(?: Name)?(?=\s*:)")
    if not out["terminated"]:
        m = re.search(r"(?i)termination[^\n]{0,60}?" + DATE_RE, "\n".join(lines))
        if m:
            out["terminated"] = m.group(1)
    # "Date of Appointment: 03/2021" (month and year) in the report's header.
    m = re.search(r"(?i)Date of Appointment:\s*(\d{1,2})/(\d{4})", "\n".join(lines))
    if m:
        out["appointed_month"] = f"{m.group(2)}-{int(m.group(1)):02d}"
    return out


def parse_ethics_agreement(lines: list[str]) -> dict:
    text = " ".join(lines)
    m = re.search(r"(?i)(?:position of|as the|as)\s+([A-Z][A-Za-z ,&'\-()]{4,120}?)(?:,|\.|\s+at the|\s+of the|\s+in the|\s+with the)\s", text)
    return {"title": m.group(1).strip() if m else ""}


def parse(kind: str, doc: dict) -> dict:
    lines = [l for l in doc["text"].splitlines() if l.strip()]
    found = from_fields(doc["fields"])
    if kind == "certification":
        parsed = parse_certification(lines)
    elif kind == "ethics agreement":
        parsed = parse_ethics_agreement(lines)
    else:
        parsed = parse_report(lines)
    for k, v in parsed.items():
        found.setdefault(k, v)
    for k in ("ea_signed", "confirmed", "terminated"):
        if found.get(k):
            found[k + "_iso"] = to_iso(found[k])
            if not found[k + "_iso"]:
                found.pop(k + "_iso")
    posted_on = doc.get("posted", "")
    c, s_ = found.get("confirmed_iso"), found.get("ea_signed_iso")
    if c and ((s_ and c < s_) or (posted_on and c > posted_on)):
        found["note"] = (found.get("note", "") + "; " if found.get("note") else "") + \
            f"confirmed date {c} out of order with signed {s_ or '?'} / posted {posted_on or '?'}: dropped"
        found.pop("confirmed_iso")
    t = found.get("terminated_iso")
    if t and posted_on and t > posted_on:
        found["note"] = (found.get("note", "") + "; " if found.get("note") else "") + f"termination date {t} after posting: dropped"
        found.pop("terminated_iso")
    if doc.get("ocr") and any(found.get(k) for k in ("title", "confirmed_iso", "terminated_iso")):
        found["note"] = (found.get("note", "") + "; " if found.get("note") else "") + "read by OCR"
    return found


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def fetch(url: str) -> bytes | None:
    candidates = list(dict.fromkeys([url, url.replace("/$FILE/", "/%24FILE/"),
                                     url.replace("/PAS+Index/", "/PAS%20Index/")]))
    for c in candidates:
        for attempt in range(3):
            try:
                data = oge_watch.http_get(c, accept="application/pdf,*/*", timeout=120)
                if data[:5] == b"%PDF-":
                    return data
                break
            except Exception:
                time.sleep(3 * (attempt + 1))
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="read at most this many documents (0 = all)")
    args = ap.parse_args()

    rows = list(csv.DictReader(SRC.open(encoding="utf-8")))
    people = defaultdict(list)
    for r in rows:
        people[r["Name"]].append(r)

    # Which documents to read, and the person each belongs to.
    wanted: dict[str, dict] = {}
    newest_of: dict[str, dict] = {}
    for name, fl in people.items():
        fl.sort(key=lambda r: r["Date Added"], reverse=True)
        newest_of[name] = fl[0]
        for i, r in enumerate(fl):
            k = kind_of(r["Type"])
            if posted(r) and (i == 0 or k in ("certification", "termination")):
                wanted.setdefault(r["Type link"], {**r, "kind": k})
    todo = list(wanted.values())
    todo.sort(key=lambda r: ({"certification": 0, "termination": 1}.get(r["kind"], 2), r["Name"]))
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(people):,} people; {len(todo):,} posted documents to read", flush=True)

    OUT.mkdir(parents=True, exist_ok=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    results, failed = [], 0
    text_out = (OUT / "doc_text.jsonl").open("w", encoding="utf-8")
    for n, r in enumerate(todo, 1):
        key = hashlib.sha1(r["Type link"].encode()).hexdigest()[:16]
        cache = CACHE / f"{key}.json"
        doc = json.loads(cache.read_text()) if cache.exists() else None
        if not doc or doc.get("version") != PARSER_VERSION:
            data = fetch(r["Type link"])
            if data is None:
                failed += 1
                results.append({**r, "status": "could not download"})
                continue
            doc = {"version": PARSER_VERSION, **read_pdf(data)}
            cache.write_text(json.dumps(doc))
            time.sleep(0.5)
        found = parse(r["kind"], {**doc, "posted": r["Date Added"]})
        results.append({**r, **found, "status": "read", "ocr": doc["ocr"]})
        text_out.write(json.dumps({"name": r["Name"], "type": r["Type"], "date": r["Date Added"],
                                   "url": r["Type link"], "fields": doc["fields"], "text": doc["text"][:6000],
                                   "ocr": doc["ocr"], "found": found}, ensure_ascii=False) + "\n")
        if n % 50 == 0:
            print(f"  {n:,} of {len(todo):,}", flush=True)
    text_out.close()

    doc_cols = ["Name", "Date Added", "Type", "kind", "Title", "Agency", "status", "ocr",
                "title", "agency", "ea_signed_iso", "confirmed_iso", "appointed_month", "terminated_iso", "note", "Type link"]
    with (OUT / "documents.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=doc_cols, extrasaction="ignore")
        w.writeheader()
        for r in results:
            w.writerow(r)

    # One row per person: the best each kind of document says.
    by_person = defaultdict(list)
    for r in results:
        if r["status"] == "read":
            by_person[r["Name"]].append(r)
    people_cols = ["Name", "Newest filing", "Newest filing date", "Newest filing posted",
                   "Title from documents", "Title source", "Agency from documents",
                   "Date confirmed", "Confirmed source", "Appointed (month)", "Termination date", "Termination source"]
    with (OUT / "people.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=people_cols)
        w.writeheader()
        for name in sorted(people):
            newest = newest_of[name]
            docs = sorted(by_person.get(name, []), key=lambda r: r["Date Added"], reverse=True)
            row = {"Name": name, "Newest filing": newest["Type"], "Newest filing date": newest["Date Added"],
                   "Newest filing posted": "yes" if posted(newest) else "no"}
            for r in docs:          # newest first
                if r.get("title") and not row.get("Title from documents"):
                    row["Title from documents"], row["Title source"] = r["title"], r["Type link"]
                    row["Agency from documents"] = r.get("agency", "")
                if r.get("confirmed_iso") and not row.get("Date confirmed"):
                    row["Date confirmed"], row["Confirmed source"] = r["confirmed_iso"], r["Type link"]
                if r.get("appointed_month") and not row.get("Appointed (month)"):
                    row["Appointed (month)"] = r["appointed_month"]
                if r.get("terminated_iso") and not row.get("Termination date"):
                    row["Termination date"], row["Termination source"] = r["terminated_iso"], r["Type link"]
            w.writerow(row)

    counts = Counter(r["kind"] for r in results if r["status"] == "read")
    info = {
        "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "people": len(people),
        "documents_to_read": len(todo),
        "documents_read": sum(1 for r in results if r["status"] == "read"),
        "could_not_download": failed,
        "read_by_kind": dict(counts),
        "ocr_used": sum(1 for r in results if r.get("ocr")),
        "titles_found": sum(1 for r in results if r.get("title")),
        "confirmed_dates_found": sum(1 for r in results if r.get("confirmed_iso")),
        "termination_dates_found": sum(1 for r in results if r.get("terminated_iso")),
    }
    (OUT / "run_info.json").write_text(json.dumps(info, indent=1))
    print(json.dumps(info, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
