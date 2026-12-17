"""Build the OGE disclosures spreadsheet (the "OGE disclosures since 2025" Sheet).

Run from the top of the repo:
    python build_sheet.py
which reads
    oge_data/table_export/oge_table_since_2025.csv   OGE's table, copied by export_oge_table.py
    oge_data/documents/documents.csv                 facts read from posted documents (oge_documents.py)
    oge_data/requested/requested_documents.csv       documents received from OGE by request (parse_requested.py)
and writes oge_data/sheet/OGE_disclosures.xlsx with two tabs:
  Individuals  one row per person (OGE's "Last, First" name): title, agency,
               status, start and departure dates with their sources, filing
               counts, documents received by request, then each filing
               (date and linked type), newest first.
  All filings  OGE's table as copied, newest first, Type linked to its document.

Start dates come from the newest Certification of Ethics Agreement Compliance
(date confirmed), or else the month of appointment on a 278e. A person is
"Left" when their newest filing is a termination report (including combined
annual/termination reports); the departure date comes from that report when it
was posted or received, otherwise the cell says it is available by request.
"""
import argparse
import csv
import re
from collections import defaultdict
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--table", default="oge_data/table_export/oge_table_since_2025.csv")
ap.add_argument("--documents", default="oge_data/documents/documents.csv")
ap.add_argument("--requested", default="oge_data/requested/requested_documents.csv")
ap.add_argument("--out", default="oge_data/sheet/OGE_disclosures.xlsx")
args = ap.parse_args()


def read_csv(path):
    p = Path(path)
    return list(csv.DictReader(p.open(encoding="utf-8"))) if p.exists() else []


def report_label(t):
    t = re.sub(r"\s*\(.*?\)", "", t).strip()
    return t + " report"

def compute_dates(people, docs_by_name):
    """people: name -> table rows newest first; docs_by_name: name -> documents.csv rows."""
    out = {}
    for name, fl in people.items():
        dt = {"status": "", "started": "", "started_src": None, "left": "", "left_src": None}
        # "Termination" and "Annual Term" (combined annual/termination) both mean they left.
        if re.search(r"\bterm(ination)?\b", fl[0]["Type"].lower()):
            dt["status"] = "Left"
        pd = sorted(docs_by_name.get(name, []), key=lambda d: d["Date Added"], reverse=True)
        certs = [d for d in pd if d["kind"] == "certification" and d.get("confirmed_iso")]
        if certs:
            c = certs[0]
            checks = []
            if c.get("ocr") == "True":
                checks.append("read by OCR")
            if "matched to labels by order" in (c.get("note") or ""):
                checks.append("date matched by position")
            src = f"Ethics agreement compliance certification, posted {c['Date Added']}"
            if checks:
                src += "; check: " + ", ".join(checks)
            dt["started"], dt["started_src"] = c["confirmed_iso"], [src, c["Type link"]]
        else:
            ap = [d for d in pd if d.get("appointed_month")]
            if ap:
                a = ap[0]
                dt["started"] = a["appointed_month"]
                dt["started_src"] = [f"{report_label(a['Type'])}, posted {a['Date Added']} (month only)", a["Type link"]]
        if dt["status"] == "Left":
            terms = [d for d in pd if d.get("terminated_iso")]
            if terms:
                t = terms[0]
                dt["left"], dt["left_src"] = t["terminated_iso"], [f"Termination report, posted {t['Date Added']}", t["Type link"]]
            else:
                t = fl[0]
                dt["left_src"] = [f"{report_label(t['Type'])} posted {t['Date Added']}; date available by request only",
                                  t.get("Type link") or None]
        out[name] = dt
    return out


# Documents received from OGE by request. Each records the OGE table entry
# it fills as "Date Added | Type".
requested = read_csv(args.requested)
received_by_entry = defaultdict(list)   # (name, date added, type) -> received docs
received_by_person = defaultdict(list)
for q in requested:
    received_by_person[q["person"]].append(q)
    m = q.get("matches_oge_entry") or ""
    if " | " in m:
        added, typ = m.split(" | ", 1)
        received_by_entry[(q["person"], added.strip(), typ.strip())].append(q)
rows = read_csv(args.table)
link_col = next((c for c in rows[0] if c.startswith("Type link")), None) if rows else None
out = args.out
Path(out).parent.mkdir(parents=True, exist_ok=True)


def d(s):
    y, m, dd = map(int, s.split("-"))
    return date(y, m, dd)


def sort_key(name):
    return (name.split(",")[0].strip().lower(), name.lower())


HEADER_FILL = PatternFill("solid", fgColor="F3F3F3")
LINK_FONT = Font(color="1155CC", underline="single")

wb = Workbook()

# ---------------- Individuals ----------------
people = defaultdict(list)
for r in rows:
    people[r["Name"]].append(r)
for name in people:
    people[name].sort(key=lambda r: r["Date Added"], reverse=True)

docs_by_name = defaultdict(list)
for r in read_csv(args.documents):
    docs_by_name[r["Name"]].append(r)
dates = compute_dates(people, docs_by_name)
max_filings = max(len(v) for v in people.values())

ws = wb.active
ws.title = "Individuals"
head = ["Name", "Title", "Agency", "Status", "Most recent filing", "Started", "Started source", "Left", "Left source",
        "Filings", "Received by request", "Last received", "Other titles"]
FIRST_FILING_COL = len(head) + 1
for i in range(1, max_filings + 1):
    head += [f"Filing {i} date", f"Filing {i}"]
ws.append(head)
# OGE puts a filing label instead of an office title on some entries.
LABELS = {"conflict of interest waiver", "certificate of divestiture", "waiver"}
NO_TITLE = "Not listed by OGE"
def is_label(t):
    return t.strip().lower() in LABELS
for name in sorted(people, key=sort_key):
    fl = people[name]
    real = [r for r in fl if not is_label(r["Title"])]
    latest = real[0] if real else fl[0]
    title = latest["Title"] if real else NO_TITLE
    others = []
    for r in real[1:]:
        t = f"{r['Title']} ({r['Agency']})"
        if (r["Title"], r["Agency"]) != (latest["Title"], latest["Agency"]) and t not in others:
            others.append(t)
    dt = dict(dates.get(name, {}))
    got = received_by_person.get(name, [])
    # Received documents fill dates the posted documents couldn't.
    for q in sorted(got, key=lambda q: q.get("filer_signed") or "", reverse=True):
        note = f"{q['report_type'].replace('278e ', '')}, received from OGE on request {q['received']} ({q['file_name']})"
        if q.get("termination_date") and (not dt.get("left") or len(dt["left"]) < 10):
            dt.update(status="Left", left=q["termination_date"], left_src=[note, None])
        if q.get("appointment_month") and not dt.get("started"):
            dt.update(started=q["appointment_month"], started_src=[note, None])
    def as_date(v):
        return d(v) if v and len(v) == 10 else (v or None)
    ws.append([name, title, latest["Agency"], dt.get("status") or None, d(fl[0]["Date Added"]), as_date(dt.get("started")), None,
               as_date(dt.get("left")), None, len(fl), len(got) or None,
               d(max(q["received"] for q in got)) if got else None, "; ".join(others) or None])
    row = ws.max_row
    for col in (5, 6, 8, 12):
        c = ws.cell(row=row, column=col)
        if c.value is not None and not isinstance(c.value, str):
            c.number_format = "yyyy-mm-dd"
    for col, key in ((7, "started_src"), (9, "left_src")):
        if dt.get(key):
            c = ws.cell(row=row, column=col, value=dt[key][0])
            if dt[key][1]:
                c.hyperlink = dt[key][1]
                c.font = LINK_FONT
    for i, r in enumerate(fl):
        dc = ws.cell(row=row, column=FIRST_FILING_COL + 2 * i, value=d(r["Date Added"]))
        dc.number_format = "yyyy-mm-dd"
        tc = ws.cell(row=row, column=FIRST_FILING_COL + 1 + 2 * i, value=r["Type"])
        rec = received_by_entry.get((name, r["Date Added"], r["Type"]))
        if rec:
            typ = r["Type"].replace(" (Request this Document)", "")
            n = f"{len(rec)} reports " if len(rec) > 1 else ""
            tc.value = f"{typ}: {n}received from OGE on request {max(q['received'] for q in rec)}"
        elif link_col and r[link_col]:
            tc.hyperlink = r[link_col]
            tc.font = LINK_FONT
n_people = ws.max_row - 1
last_col = get_column_letter(len(head))
ws.add_table(Table(displayName="Individuals", ref=f"A1:{last_col}{ws.max_row}",
                   tableStyleInfo=TableStyleInfo(name="TableStyleLight1", showRowStripes=False)))
for c in ws[1]:
    c.fill = HEADER_FILL
ws.freeze_panes = "B2"
widths = {"A": 26, "B": 34, "C": 30, "D": 8, "E": 13, "F": 13, "G": 34, "H": 13, "I": 34, "J": 8, "K": 10, "L": 13, "M": 40}
for col, w in widths.items():
    ws.column_dimensions[col].width = w
for i in range(max_filings):
    ws.column_dimensions[get_column_letter(FIRST_FILING_COL + 2 * i)].width = 12
    ws.column_dimensions[get_column_letter(FIRST_FILING_COL + 1 + 2 * i)].width = 34
for row in ws.iter_rows(min_row=2, min_col=2, max_col=FIRST_FILING_COL - 1):
    for c in row:
        c.alignment = Alignment(wrap_text=True, vertical="top")

# ---------------- All filings ----------------
ws2 = wb.create_sheet("All filings")
cols = ["Date Added", "Title", "Type", "Name", "Agency", "Level"]
ws2.append(cols)
for r in sorted(rows, key=lambda r: (r["Date Added"], r["Name"]), reverse=True):
    ws2.append([d(r["Date Added"]), r["Title"], r["Type"], r["Name"], r["Agency"], r["Level"]])
    rr = ws2.max_row
    ws2.cell(row=rr, column=1).number_format = "yyyy-mm-dd"
    if link_col and r[link_col]:
        c = ws2.cell(row=rr, column=3)
        c.hyperlink = r[link_col]
        c.font = LINK_FONT
ws2.add_table(Table(displayName="AllFilings", ref=f"A1:F{ws2.max_row}",
                    tableStyleInfo=TableStyleInfo(name="TableStyleLight1", showRowStripes=False)))
for c in ws2[1]:
    c.fill = HEADER_FILL
ws2.freeze_panes = "A2"
for col, w in {"A": 12, "B": 38, "C": 42, "D": 26, "E": 38, "F": 10}.items():
    ws2.column_dimensions[col].width = w

wb.save(out)
print(f"{len(rows)} filings, {n_people} individuals, up to {max_filings} filings per person, "
      f"{sum(1 for r in rows if link_col and r[link_col])} links")
