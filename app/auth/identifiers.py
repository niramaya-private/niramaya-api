import re

from app.core.errors import ValidationError

_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def normalize_identifier(raw: str) -> tuple[str, str]:
    """Return (kind, canonical identifier). Phones become +E.164, a bare 10 digit number is taken as India."""
    v = (raw or "").strip()
    if not v:
        raise ValidationError("INVALID_IDENTIFIER", "Enter an email address or a phone number.")
    if "@" in v:
        v = v.lower()
        if len(v) > 160 or not _EMAIL.match(v):
            raise ValidationError("INVALID_IDENTIFIER", "That email address does not look right.")
        return "email", v
    digits = re.sub(r"[\s\-().]", "", v)
    if re.fullmatch(r"\d{10}", digits):
        digits = "+91" + digits
    elif re.fullmatch(r"91\d{10}", digits):
        digits = "+" + digits
    if not re.fullmatch(r"\+\d{10,15}", digits):
        raise ValidationError("INVALID_IDENTIFIER", "That phone number does not look right.")
    return "phone", digits


def mask(identifier: str) -> str:
    if "@" in identifier:
        name, _, domain = identifier.partition("@")
        return f"{name[:1]}***@{domain}"
    return f"{identifier[:3]}******{identifier[-2:]}"
