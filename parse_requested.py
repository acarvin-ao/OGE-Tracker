"""Parse OGE documents received by request (PDFs kept outside GitHub).

Usage:
    python parse_requested.py PDF_FOLDER OUT_FOLDER --received YYYY-MM-DD [--table oge_table_since_2025.csv]

OUT_FOLDER holds three CSVs that are safe to commit (no PDFs, no requester details):
    parse_log.csv                one row per parse (appended; re-parses add rows)
    requested_documents.csv      facts from each document, one row per document
    requested_transactions.csv   trades from 278-T reports (and Part 7 of 278e reports)

Each PDF is identified by doc_id, the first 16 hex digits of the SHA-256 of its
bytes, so the files never depend on where the PDFs are stored.
"""
import argparse
import csv
import hashlib
import re
import sys
from datetime import datetime, date
from pathlib import Path

import pdfplumber
from pypdf import PdfReader

PARSER_VERSION = "2026-12-17"

LOG_COLS = ["doc_id", "file_name", "received", "parsed_at", "parser_version", "pages",
            "read_by", "result", "notes"]
DOC_COLS = ["doc_id", "file_name", "received", "person", "report_type", "report_year",
            "title", "agency", "appointment_type", "appointment_month", "termination_date",
            "filer_signed", "oge_certified", "transactions", "matches_oge_entry",
            "reviewer_comments", "details", "check"]
TX_COLS = ["doc_id", "file_name", "person", "report_type", "filer_signed", "row", "description", "ticker",
           "type", "date", "amount_min", "amount_max", "amount_text",
           "notified_over_30_days_late", "check"]

DATE = r"(\d{1,2})/(\d{1,2})/(\d{4})"


def iso(m_d_y):
    m = re.search(DATE, m_d_y or "")
    if not m:
        return ""
    mo, d, y = map(int, m.groups())
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return ""


def month(text):
    m = re.search(r"(\d{1,2})/(\d{4})", text or "")
    return f"{m.group(2)}-{int(m.group(1)):02d}" if m else ""


def doc_id(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def clean_agency(a):
    # "DoD - Department of Defense -- DAEO Agency" -> "Department of Defense"
    a = re.sub(r"\s+--\s+.*$", "", a).strip()
    a = re.sub(r"^[A-Za-z&.]{2,10}\s+-\s+", "", a).strip()
    return a


def page_texts(pdf):
    return [(p.extract_text() or "") for p in pdf.pages]


def header_facts(text):
    """Facts from the first pages of an Integrity.gov 278e or 278-T."""
    f = {}
    lines = [l.strip() for l in text.splitlines()]
    if "Periodic Transaction Report" in text:
        f["report_type"] = "278-T"
    else:
        m = re.search(r"Report Type:\s*(.+)", text)
        if m:
            f["report_type"] = "278e " + m.group(1).strip()
    m = re.search(r"Year \(Annual Report only\):[ \t]*(\d{4})", text)
    f["report_year"] = m.group(1) if m else ""
    m = re.search(r"Date of Appointment:[ \t]*(\d{1,2}/\d{4})", text)
    f["appointment_month"] = month(m.group(1)) if m else ""
    m = re.search(r"Date of Termination:[ \t]*(" + DATE + ")", text)
    f["termination_date"] = iso(m.group(1)) if m else ""
    m = re.search(r"Appointment Type:[ \t]*(\S+)", text)
    f["appointment_type"] = m.group(1) if m else ""
    if "Filer's Information" in lines:
        i = lines.index("Filer's Information")
        f["person"] = lines[i + 1]
        pos = lines[i + 2]
        if ", " in pos:
            t, a = pos.rsplit(", ", 1)
            # Agency names can themselves contain " - "; title never ends in "DoD".
            if " - " in a or "--" in a:
                f["title"], f["agency"] = t.strip(), clean_agency(a)
            else:
                f["title"], f["agency"] = t.strip(), a.strip()
        else:
            f["title"], f["agency"] = pos, ""
    m = re.search(r"electronically signed on (" + DATE + r") by ([^\]]+)\]", text)
    f["filer_signed"] = iso(m.group(1)) if m else ""
    m = re.search(r"Office of Government Ethics Certification\s*\n/s/[^\[]*\[electronically signed on (" + DATE + ")", text)
    f["oge_certified"] = iso(m.group(1)) if m else ""
    m = re.search(r"COMMENT\n(.*?)\n(?:Transactions|1\. Filer|Data Revised|Filer's Information|[A-Z][a-z]+, [^\n]* - Page \d)", text, re.S)
    if m:
        body = re.sub(r"^N/A N/A General\s*", "", m.group(1).strip())
        f["reviewer_comments"] = " ".join(body.split())
    return f


# ---------------------------------------------------------------- transactions

HEAD_WORDS = ("DESCRIPTION", "TYPE", "DATE", "AMOUNT")
STOP = re.compile(r"^(Endnotes|Summary of Contents|8\.|Liabilities)$")


def transactions(pdf):
    """Read transaction tables by column position, so wrapped lines stay with their row."""
    out, cols = [], None
    for pno, page in enumerate(pdf.pages, 1):
        words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
        by_line = {}
        for w in words:
            by_line.setdefault(round(w["top"]), []).append(w)
        tops = sorted(by_line)
        start = None
        for t in tops:
            texts = [w["text"] for w in by_line[t]]
            if all(h in texts for h in HEAD_WORDS):
                ws = {w["text"]: w["x0"] for w in by_line[t]}
                cols = {"desc": ws["DESCRIPTION"], "type": ws["TYPE"], "date": ws["DATE"],
                        "notif": ws.get("NOTIFICATION"), "amount": ws["AMOUNT"]}
                start = t + 25 if cols["notif"] else t + 5
                break
        if start is None:
            continue
        body = [w for w in words if w["top"] > start]
        end = None
        for w in sorted(body, key=lambda w: w["top"]):
            if w["x0"] < cols["desc"] - 2 and STOP.match(w["text"]) or w["text"] in ("Endnotes", "Summary"):
                end = w["top"]
                break
            if re.match(r"^- Page \d+$", w["text"]):
                end = w["top"]
                break
        body = [w for w in body if end is None or w["top"] < end - 1]
        # drop running footer "Name - Page N"
        body = [w for w in body if w["top"] < page.height - 40]
        anchors = sorted((w for w in body if w["x0"] < cols["desc"] - 2 and re.fullmatch(r"\d+", w["text"])),
                         key=lambda w: w["top"])
        for k, a in enumerate(anchors):
            top = a["top"] - 2
            bottom = anchors[k + 1]["top"] - 2 if k + 1 < len(anchors) else 1e9
            cell = {"desc": [], "type": [], "date": [], "notif": [], "amount": []}
            for w in sorted(body, key=lambda w: (round(w["top"]), w["x0"])):
                if not (top <= w["top"] < bottom) or w is a:
                    continue
                x = w["x0"]
                if x >= cols["amount"] - 2:
                    cell["amount"].append(w["text"])
                elif cols["notif"] and x >= cols["notif"] - 2:
                    cell["notif"].append(w["text"])
                elif x >= cols["date"] - 2:
                    cell["date"].append(w["text"])
                elif x >= cols["type"] - 2:
                    cell["type"].append(w["text"])
                elif x >= cols["desc"] - 2:
                    cell["desc"].append(w["text"])
            out.append({"row": int(a["text"]), "page": pno,
                        **{c: " ".join(v) for c, v in cell.items()}})
    return out


def parse_amount(text):
    nums = [int(n.replace(",", "")) for n in re.findall(r"\$([\d,]+)", text)]
    if "Over" in text and nums:
        return nums[0], ""
    if len(nums) >= 2:
        return nums[0], nums[1]
    return (nums[0], nums[0]) if nums else ("", "")


def tx_rows(raw, person, rtype, signed, did):
    rows = []
    for r in raw:
        lo, hi = parse_amount(r["amount"])
        t = re.findall(r"\(([A-Z][A-Z.]{0,9})\)", r["desc"])
        problems = []
        if not iso(r["date"]):
            problems.append("date not read")
        if lo == "":
            problems.append("amount not read")
        if not r["type"]:
            problems.append("type not read")
        rows.append({"doc_id": did, "file_name": "", "person": person, "report_type": rtype, "filer_signed": signed,
                     "row": r["row"], "description": r["desc"], "ticker": t[-1] if t else "",
                     "type": r["type"], "date": iso(r["date"]), "amount_min": lo, "amount_max": hi,
                     "amount_text": r["amount"], "notified_over_30_days_late": r["notif"],
                     "check": "; ".join(problems)})
    return rows


# ---------------------------------------------------------------- divestiture

def divestiture(path):
    fields = {k: (v.get("/V") if isinstance(v, dict) else None)
              for k, v in (PdfReader(str(path)).get_fields() or {}).items()}
    def val(k):
        v = fields.get(k)
        return "" if v in (None, "None") else str(v).strip()
    assets = []
    for k in sorted((k for k in fields if k.startswith("AssetRow")), key=lambda k: int(k[8:])):
        a, s = val(k), val("Share Row" + k[8:])
        if a:
            assets.append(f"{a} ({s})" if s else a)
    issued = val("Time & Date")
    try:
        issued = datetime.strptime(issued, "%B %d, %Y").date().isoformat()
    except ValueError:
        pass
    elig = val("Eligible Person")
    return {"report_type": "Certificate of Divestiture " + val("CD NO"),
            "eligible": elig, "issued": issued, "assets": assets}


# ---------------------------------------------------------------- matching

def name_key(n):
    return re.sub(r"[^a-z]", "", n.split(",")[0].lower())


def match_table(table, person, rtype, signed, year, cd_no=""):
    """Find the OGE table entry this document fills (OGE lists it as request-only)."""
    if not table or not person:
        return ""
    last = name_key(person)
    first = person.split(",", 1)[1].strip().split()[0].lower() if "," in person else ""
    rows = [r for r in table if name_key(r["Name"]) == last and
            (not first or first in r["Name"].lower())]
    t = rtype.lower()
    def kind(r):
        ty = r["Type"].lower()
        if "278-t" in t:
            return "278 transaction" in ty
        if "divestiture" in t:
            return cd_no and cd_no.lower() in ty
        if "annual" in t:
            return "annual" in ty and (not year or year in ty)
        if "nominee" in t:
            return "nominee" in ty
        if "termination" in t:
            return "termination" in ty
        if "new entrant" in t:
            return "new entrant" in ty
        return False
    cands = [r for r in rows if kind(r)]
    if signed:
        after = [r for r in cands if r["Date Added"] >= signed]
        cands = sorted(after, key=lambda r: r["Date Added"])[:1] or cands
    if not cands:
        return ""
    r = cands[0]
    return f'{r["Date Added"]} | {r["Type"]}'


# ---------------------------------------------------------------- main

def read_csv(p):
    return list(csv.DictReader(open(p, encoding="utf-8"))) if p.exists() else []


def write_csv(p, cols, rows):
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdfs")
    ap.add_argument("out")
    ap.add_argument("--received", required=True, help="date the batch arrived from OGE, YYYY-MM-DD")
    ap.add_argument("--table", default="")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    table = read_csv(Path(a.table)) if a.table else []
    log = read_csv(out / "parse_log.csv")
    docs = {d["doc_id"]: d for d in read_csv(out / "requested_documents.csv")}
    txs = read_csv(out / "requested_transactions.csv")
    now = datetime.now().astimezone().isoformat(timespec="seconds")

    for path in sorted(Path(a.pdfs).glob("*.pdf")):
        did = doc_id(path)
        name = re.sub(r"^[0-9a-f]{8}-", "", path.name)  # drop the upload prefix
        notes, result, read_by = [], "parsed", "text"
        with pdfplumber.open(path) as pdf:
            texts = page_texts(pdf)
            npages = len(texts)
            low = [i + 1 for i, t in enumerate(texts) if len(t.strip()) < 80]
            first = "\n".join(texts[:2])
            rec = {"doc_id": did, "file_name": name,
                   "received": docs.get(did, {}).get("received") or a.received}
            tx = []
            if "CERTIFICATE OF DIVESTITURE" in first:
                d = divestiture(path)
                elig = d["eligible"]
                # "Pedro Allende, Jennifer Cohen [spouse of Pedro Allende], Department of ..."
                filer = elig.split(",")[0].strip()
                parts = filer.split()
                person = f"{parts[-1]}, {' '.join(parts[:-1])}" if len(parts) > 1 else filer
                rec.update(person=person, report_type=d["report_type"], filer_signed="",
                           oge_certified=d["issued"],
                           details=f"Eligible: {elig}. Assets: " + "; ".join(d["assets"]))
                read_by = "form fields"
                if not d["assets"]:
                    result, notes = "needs review", notes + ["no assets read from form"]
                low = [p for p in low if p != npages]  # attachment page is form fields only
            elif "Filer's Information" in first:
                h = header_facts(first)
                rec.update({k: h.get(k, "") for k in DOC_COLS if k in h})
                raw = transactions(pdf)
                tx = tx_rows(raw, h.get("person", ""), h.get("report_type", ""), h.get("filer_signed", ""), did)
                for t in tx:
                    t["file_name"] = name
                bad = [r for r in tx if r["check"]]
                if bad:
                    result = "needs review"
                    notes.append(f"{len(bad)} transaction rows incomplete")
                if h.get("report_type") == "278-T" and not tx:
                    result = "needs review"
                    notes.append("no transactions read")
            else:
                result = "failed"
                notes.append("not a recognized OGE report (cover letter?) - skipped")
            if low and result != "failed":
                notes.append(f"pages with little text: {low}")
        if result == "failed":
            log.append({"doc_id": did, "file_name": name, "received": rec["received"], "parsed_at": now,
                        "parser_version": PARSER_VERSION, "pages": npages, "read_by": read_by,
                        "result": result, "notes": "; ".join(notes)})
            continue
        cd = re.search(r"OGE-\d{4}-\d+", rec.get("report_type", ""))
        rec["matches_oge_entry"] = match_table(table, rec.get("person", ""), rec.get("report_type", ""),
                                               rec.get("filer_signed", ""), rec.get("report_year", ""),
                                               cd.group(0) if cd else "")
        if table and not rec["matches_oge_entry"]:
            notes.append("no matching OGE table entry found")
        rec["transactions"] = len(tx)
        rec["check"] = "; ".join(notes)
        docs[did] = rec
        txs = [t for t in txs if t["doc_id"] != did] + tx
        log.append({"doc_id": did, "file_name": name, "received": rec["received"], "parsed_at": now,
                    "parser_version": PARSER_VERSION, "pages": npages, "read_by": read_by,
                    "result": result, "notes": "; ".join(notes)})

    doc_rows = sorted(docs.values(), key=lambda d: (d.get("person", ""), d.get("filer_signed") or d.get("oge_certified", "")))
    txs.sort(key=lambda t: (t["person"], t["filer_signed"], t["file_name"], int(t["row"])))
    write_csv(out / "parse_log.csv", LOG_COLS, log)
    write_csv(out / "requested_documents.csv", DOC_COLS, doc_rows)
    write_csv(out / "requested_transactions.csv", TX_COLS, txs)
    print(f"{len(doc_rows)} documents, {len(txs)} transactions, {len(log)} log rows")


if __name__ == "__main__":
    sys.exit(main())
