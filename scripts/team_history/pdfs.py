"""Synthetic sample PDFs (lab report, discharge summary, prescription copy, vaccination record, radiology report, insurance letter).
WeasyPrint renders them, Noto fonts cover the Indic scripts. Every page says in its footer that it is synthetic sample data."""
import html
from datetime import datetime
from zoneinfo import ZoneInfo

from weasyprint import HTML

from app.prescriptions.labels import label

TZ = ZoneInfo("Asia/Kolkata")
E = html.escape
FOOT = "Synthetic sample data for a university project. Not a real medical record."
CSS = """
@page { size: A4; margin: 16mm 15mm 20mm 15mm; @bottom-left { content: "%s"; font-size: 7pt; color: #7a867f; } @bottom-right { content: "Page " counter(page) " of " counter(pages); font-size: 7pt; color: #7a867f; } }
body { font-family: 'Noto Sans', 'Noto Sans Devanagari', 'Noto Sans Malayalam', 'Noto Sans Tamil', sans-serif; font-size: 10.5pt; color: #17201b; line-height: 1.45; }
.head { border-bottom: 2px solid #2f7d4f; padding-bottom: 6px; margin-bottom: 10px; display: flex; justify-content: space-between; }
h1 { font-size: 17pt; margin: 0; color: #256640; } h2 { font-size: 11.5pt; margin: 14px 0 4px; color: #256640; border-bottom: 1px solid #dbe3de; }
.org { font-size: 9pt; color: #5b6a62; text-align: right; } .k { color: #5b6a62; font-size: 8.5pt; } .meta { display: flex; flex-wrap: wrap; gap: 4px 26px; margin-bottom: 8px; } .meta div { min-width: 30%%; }
table { width: 100%%; border-collapse: collapse; margin-top: 4px; } th { text-align: left; font-size: 8.5pt; color: #5b6a62; border-bottom: 1px solid #b7c4bc; padding: 3px 4px; }
td { padding: 5px 4px; border-bottom: 1px solid #e6ece8; vertical-align: top; } .H, .L { color: #b91c1c; font-weight: 700; } .small { font-size: 8.5pt; color: #5b6a62; } ul { margin: 4px 0 0 18px; padding: 0; }
.sig { margin-top: 28px; border-top: 1px solid #17201b; width: 200px; padding-top: 3px; font-size: 9pt; }
""" % FOOT


def _wrap(title: str, org: str, sub: str, meta: list, body: str) -> bytes:
    m = "".join(f"<div><span class='k'>{E(k)}</span><br>{E(str(v))}</div>" for k, v in meta)
    return HTML(string=f"<html><head><meta charset='utf-8'><style>{CSS}</style></head><body><div class='head'><div><h1>{E(title)}</h1><div class='small'>{E(sub)}</div></div>"
                f"<div class='org'><b>{E(org)}</b><br>Sample address, Patiala, Punjab<br>Phone 0175-0000000</div></div><div class='meta'>{m}</div>{body}</body></html>").write_pdf()


def _d(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%d %b %Y")


def _who(p: dict, when: datetime, extra=()) -> list:
    return [("Patient", p["name"]), ("Age / Sex", f"{p['age']} years / {p['sex'].title()}"), ("Date", _d(when)), ("Patient ID", p["uhid"]), *extra]


def _rng(v) -> str:
    lo, hi = v['lo'], v['hi']
    return f"{lo:g} to {hi:g}" if lo is not None and hi is not None else (f"up to {hi:g}" if hi is not None else (f"{lo:g} or more" if lo is not None else ""))


def lab_report(p, doc, when, values, doctor) -> bytes:
    rows = "".join(f"<tr><td>{E(v['analyte'])}</td><td><b>{v['value']:g}</b></td><td>{E(v['unit'] or '')}</td><td>{_rng(v)}</td>"
                   f"<td class='{'H' if v['flag'] == 'high' else 'L' if v['flag'] == 'low' else ''}'>{'High' if v['flag'] == 'high' else 'Low' if v['flag'] == 'low' else ''}</td></tr>" for v in values)
    body = (f"<h2>{E(doc['title'])}</h2><table><tr><th>Test</th><th>Result</th><th>Unit</th><th>Reference range</th><th>Flag</th></tr>{rows}</table>"
            f"<p class='small'>Sample collected {_d(when)}, 07:30. Reported {_d(when)}, 17:10. Method: automated analyser. Reference ranges are illustrative.</p><div class='sig'>Lab technologist<br><span class='small'>Sample Diagnostics Laboratory</span></div>")
    return _wrap("Laboratory report", "Sample Diagnostics Laboratory", "Pathology and biochemistry", _who(p, when, [("Referred by", doctor), ("Sample no.", f"S{when.strftime('%y%m%d')}{p['n']:03d}")]), body)


def discharge(p, doc, when, doctor) -> bytes:
    adv = "".join(f"<li>{E(a)}</li>" for a in doc["advice"])
    body = (f"<h2>Reason for admission</h2><div>{E(doc['reason'])}</div><h2>Hospital course</h2><div>{E(doc['course'])}</div><h2>Advice at discharge</h2><ul>{adv}</ul>"
            f"<div class='sig'>{E(doctor)}<br><span class='small'>Consultant</span></div>")
    return _wrap("Discharge summary", "Sample City Hospital", "Department of Medicine", _who(p, when, [("Length of stay", doc["stay"]), ("Consultant", doctor)]), body)


def radiology(p, doc, when, doctor) -> bytes:
    body = f"<h2>Examination</h2><div>{E(doc['modality'])}</div><h2>Findings</h2><div>{E(doc['findings'])}</div><h2>Impression</h2><div><b>{E(doc['impression'])}</b></div><div class='sig'>Radiologist<br><span class='small'>Sample Imaging Centre</span></div>"
    return _wrap("Radiology report", "Sample Imaging Centre", "Diagnostic imaging", _who(p, when, [("Referred by", doctor)]), body)


def rx_copy(p, doc, when, lang) -> bytes:
    L = label(lang)
    rows = "".join(f"<tr><td><b>{E(n)}</b></td><td>{E(d)}</td><td>{E(h)}</td></tr>" for n, d, h in doc["items"])
    body = (f"<h2>{E(L['diagnosis'])}</h2><div>{E(doc['dx'])}</div><h2>&#8478; {E(L['medicines'])}</h2><table><tr><th>{E(L['medicines'])}</th><th>{E(L['dose'])}</th><th>{E(L['how'])}</th></tr>{rows}</table>"
            "<p class='small'>Copy of a prescription issued by another clinic and uploaded by the patient.</p>")
    return _wrap(f"{L['title']} (copy)", doc["clinic"], "Outpatient department", _who(p, when), body)


def vaccine(p, doc, when) -> bytes:
    rows = "".join(f"<tr><td>{E(a)}</td><td>{E(b)}</td><td>{E(c)}</td></tr>" for a, b, c in doc["rows"])
    body = f"<h2>Immunisation history</h2><table><tr><th>Vaccine</th><th>Given</th><th>Dose</th></tr>{rows}</table><p class='small'>Entries copied from the clinic immunisation register.</p>"
    return _wrap("Vaccination record", "Sample Primary Health Centre", "Immunisation register", _who(p, when), body)


def insurance(p, doc, when) -> bytes:
    body = (f"<p>Dear {E(p['name'])},</p><p>{E(doc['note'])}</p><p>Policy number: SAMPLE-{p['n']:04d}-2026. Please quote it in any correspondence.</p>"
            f"<div class='sig'>Claims desk<br><span class='small'>{E(doc['insurer'])}</span></div>")
    return _wrap("Insurance letter", doc["insurer"], "Customer service", _who(p, when, [("Policy", f"SAMPLE-{p['n']:04d}-2026")]), body)
