"""Email through Resend. Without a key it is an offline fake that sends nothing.

While MAIL_ONLY_TO is set (the default during testing) only that inbox, and any plus address of it, may receive mail.
"""
import logging

import httpx

from app.config import get_settings
from app.core.errors import DependencyUnavailable, Forbidden

log = logging.getLogger("niramaya.email")
RESEND = "https://api.resend.com/emails"


def _base(addr: str) -> str:
    """orajpal_be23+doctor@thapar.edu -> orajpal_be23@thapar.edu"""
    name, _, domain = addr.strip().lower().partition("@")
    return f"{name.split('+')[0]}@{domain}"


def configured() -> bool:
    return bool(get_settings().resend_api_key)


def check_recipient(to: str) -> None:
    allowed = [_base(a) for a in get_settings().mail_only_to.split(",") if a.strip()]
    if allowed and _base(to) not in allowed:
        raise Forbidden("OTP_RECIPIENT_NOT_ALLOWED", "Email is limited to the test inbox right now. Ask the team lead to open it up.")


async def send(to: str, subject: str, text: str, html: str) -> bool:
    """True when a real email was handed to Resend. False for the offline fake. Raises when Resend fails."""
    s = get_settings()
    if not s.resend_api_key:
        log.info("email fake (no RESEND_API_KEY): would send '%s'", subject)
        return False
    check_recipient(to)
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(RESEND, headers={"Authorization": f"Bearer {s.resend_api_key}"},
                             json={"from": s.mail_from, "to": [to], "subject": subject, "text": text, "html": html})
        if r.status_code >= 400:
            log.warning("resend refused: %s %s", r.status_code, r.text[:200])
            raise DependencyUnavailable("EMAIL_UNAVAILABLE", "The code could not be emailed right now. Try again in a minute.")
    except httpx.HTTPError as exc:
        log.warning("resend unreachable: %s", type(exc).__name__)
        raise DependencyUnavailable("EMAIL_UNAVAILABLE", "The code could not be emailed right now. Try again in a minute.")
    return True


async def send_otp(to: str, code: str, minutes: int) -> bool:
    text = (f"Your Niramaya sign-in code is {code}.\n\nIt works for {minutes} minutes and only once. "
            "If you did not ask for it, ignore this email.\n\nNiramaya is decision support only and runs on synthetic data.")
    html = ("<div style=\"font-family:system-ui,sans-serif;max-width:420px;margin:auto;padding:24px\">"
            "<p style=\"font-size:15px;color:#1a1a1a\">Your Niramaya sign-in code</p>"
            f"<p style=\"font-size:36px;letter-spacing:8px;font-weight:600;margin:12px 0;font-family:ui-monospace,monospace\">{code}</p>"
            f"<p style=\"font-size:14px;color:#555\">It works for {minutes} minutes and only once. If you did not ask for it, ignore this email.</p>"
            "<p style=\"font-size:12px;color:#888;margin-top:24px\">Niramaya is decision support only and runs on synthetic data.</p></div>")
    return await send(to, "Your Niramaya sign-in code", text, html)
