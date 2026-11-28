"""Referral letter PDF, English or Hindi. WeasyPrint like the prescription. The note is printed as the doctor wrote it."""
import html
from zoneinfo import ZoneInfo

from weasyprint import HTML

from app.prescriptions import pdftext
from app.referrals.models import Referral

pdftext.install()
IST = ZoneInfo("Asia/Kolkata")

L = {
    "en": {"title": "Referral letter", "date": "Date", "patient": "Patient", "from": "Referring doctor", "to": "Referred to", "urgency": "Urgency",
           "reason": "Reason", "note": "Clinical note", "attach": "Attached", "reply": "Reply from the specialist", "status": "Status",
           "u": {"routine": "Routine", "soon": "Soon", "urgent": "Urgent"}, "none": "None",
           "foot": "Prepared with Niramaya. Shared only with the patient's consent."},
    "hi": {"title": "रेफ़रल पत्र", "date": "तारीख़", "patient": "मरीज़", "from": "रेफ़र करने वाले डॉक्टर", "to": "इन्हें भेजा गया", "urgency": "प्राथमिकता",
           "reason": "कारण", "note": "चिकित्सकीय टिप्पणी", "attach": "संलग्न", "reply": "विशेषज्ञ का उत्तर", "status": "स्थिति",
           "u": {"routine": "सामान्य", "soon": "जल्दी", "urgent": "तुरंत"}, "none": "कोई नहीं",
           "foot": "निरामय से तैयार। केवल मरीज़ की सहमति से साझा।"},
}
CSS = ("@page{size:A4;margin:18mm 16mm}body{font-family:'Noto Sans','Noto Sans Devanagari',sans-serif;font-size:11pt;color:#17201b;line-height:1.5}"
       "h1{font-size:19pt;color:#256640;border-bottom:2px solid #2f7d4f;padding-bottom:6px}.k{color:#5b6a62;font-size:9pt;margin-top:10px}"
       ".v{white-space:pre-wrap}.small{font-size:8.5pt;color:#5b6a62;margin-top:20px}")


def render(ref: Referral, *, lang: str, patient_name: str, from_name: str, to_name: str) -> bytes:
    t, e = L[lang], html.escape
    rows = [(t["date"], ref.created_at.astimezone(IST).strftime("%d %b %Y")), (t["patient"], patient_name), (t["from"], from_name),
            (t["to"], to_name + (f" ({ref.ext_specialty})" if ref.ext_specialty else "")), (t["urgency"], t["u"].get(ref.urgency, ref.urgency)),
            (t["reason"], ref.reason), (t["note"], ref.note),
            (t["attach"], ", ".join(a["label"] for a in ref.attachments or []) or t["none"])]
    if ref.reply_text:
        rows.append((t["reply"], ref.reply_text))
    body = "".join(f"<div class='k'>{e(k)}</div><div class='v'>{e(v)}</div>" for k, v in rows)
    return HTML(string=f"<html><head><meta charset='utf-8'><style>{CSS}</style></head><body><h1>{e(t['title'])}</h1>{body}<div class='small'>{e(t['foot'])}</div></body></html>").write_pdf()
