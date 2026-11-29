"""Printable prescription. HTML to PDF with WeasyPrint. Pango shapes the Indic scripts, Noto fonts cover them."""
import base64
import html
import io
from datetime import date, datetime
from zoneinfo import ZoneInfo

import qrcode
import qrcode.image.svg
from weasyprint import HTML

from app.prescriptions import pdftext
from app.prescriptions.labels import label, schedule

pdftext.install()
IST = ZoneInfo("Asia/Kolkata")  # every date on a printed page is clinic time, never UTC

CSS = """
@page { size: A4; margin: 16mm 14mm 18mm 14mm; }
body { font-family: 'Noto Sans', 'Noto Sans Devanagari', 'Noto Sans Malayalam', 'Noto Sans Tamil', 'Noto Sans Telugu',
       'Noto Sans Kannada', 'Noto Sans Bengali', sans-serif; font-size: 11pt; color: #17201b; line-height: 1.45; }
header { border-bottom: 2px solid #2f7d4f; padding-bottom: 6px; display: flex; justify-content: space-between; }
h1 { font-size: 20pt; margin: 0; color: #256640; } .clinic { font-size: 9pt; color: #5b6a62; }
.meta { display: flex; flex-wrap: wrap; gap: 4px 28px; margin: 10px 0; }
.meta div { min-width: 40%; } .k { color: #5b6a62; font-size: 9pt; }
h2 { font-size: 12pt; margin: 14px 0 4px; color: #256640; border-bottom: 1px solid #dbe3de; }
table { width: 100%; border-collapse: collapse; } th { text-align: left; font-size: 9pt; color: #5b6a62; padding: 3px 4px; }
td { padding: 6px 4px; border-top: 1px solid #dbe3de; vertical-align: top; }
.rx { font-size: 22pt; color: #2f7d4f; margin-right: 6px; } .name { font-weight: 600; } .stop td { color: #b91c1c; }
ul { margin: 4px 0 0 18px; padding: 0; } .foot { margin-top: 22px; display: flex; justify-content: space-between; align-items: flex-end; }
.small { font-size: 8.5pt; color: #5b6a62; } .sig { border-top: 1px solid #17201b; padding-top: 3px; min-width: 190px; text-align: center; }
"""


def _qr(text: str) -> str:
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=6, border=1)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def _age(dob: date | None) -> int | None:
    if not dob:
        return None
    t = datetime.now(IST).date()
    return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))


def _ist(dt: datetime) -> datetime:
    return (dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo("UTC"))).astimezone(IST)


def render(*, rx, items, patient, patient_name: str, doctor_name: str, lang: str, translated_note: bool, doctor_reg: str | None = None) -> bytes:
    L = label(lang)
    e = html.escape
    age = _age(patient.date_of_birth)
    sex = L.get(f"sex_{patient.sex}") if patient.sex else None
    start = [i for i in items if i.action == "start"]
    stop = [i for i in items if i.action == "stop"]
    rows = "".join(
        f"<tr><td class='name'>{e(i.name)}</td><td style='white-space:nowrap'>{e(i.dose_text or '')}</td><td>{e(schedule(lang, i.times, i.food, i.duration_days))}"
        f"{'<br><span class=small>' + e(i.instructions) + '</span>' if i.instructions else ''}</td></tr>" for i in start)
    stops = "".join(f"<tr class='stop'><td class='name'>{e(i.name)}</td></tr>" for i in stop)
    meta = [(L["patient"], e(patient_name)), (L["age"], L["years"].format(n=age) if age is not None else "-"),
            (L["sex"], e(sex or "-")), (L["date"], _ist(rx.signed_at or rx.created_at).strftime("%d %b %Y")),
            (L["number"], e(rx.number or "DRAFT")), (L["doctor"], e(doctor_name))]
    advice = "".join(f"<li>{e(a)}</li>" for a in (rx.advice or []))
    diag = ", ".join(e(d) for d in (rx.diagnosis or []))
    body = f"""<html lang="{lang}"><head><meta charset='utf-8'><style>{CSS}</style></head><body>
<header><div><h1>{e(L['title'])}</h1><div class='clinic'>Niramaya Clinic (demo) &middot; OPD</div></div>
<div class='clinic' style='text-align:right'>{e(doctor_name)}{'<br>Reg. ' + e(doctor_reg) if doctor_reg else ''}</div></header>
<div class='meta'>{''.join(f"<div><span class='k'>{k}</span><br>{v}</div>" for k, v in meta)}</div>
{f"<h2>{e(L['diagnosis'])}</h2><div>{diag}</div>" if diag else ""}
<h2><span class='rx'>&#8478;</span>{e(L['medicines'])}</h2>
<table><tr><th>{e(L['medicines'])}</th><th>{e(L['dose'])}</th><th>{e(L['how'])}</th></tr>{rows}</table>
{f"<h2>{e(L['stop_title'])}</h2><table>{stops}</table>" if stops else ""}
{f"<h2>{e(L['advice'])}</h2><ul>{advice}</ul>" + (f"<div class='small'>{e(L['note_original'])}</div>" if not translated_note and lang != 'en' else "") if advice else ""}
{f"<h2>{e(L['follow_up'])}</h2><div>{e(L['come_back'].format(n=rx.follow_up_days))}</div>" if rx.follow_up_days else ""}
<div class='foot'><div><img src='{_qr('niramaya:rx:' + (rx.number or 'draft'))}' width='70'><div class='small'>{e(L['verify'])}<br>{e(rx.number or '')}</div></div>
<div class='sig'>{e(doctor_name)}<br><span class='small'>{e(L['signature'])}</span></div></div></body></html>"""
    return HTML(string=body).write_pdf()
