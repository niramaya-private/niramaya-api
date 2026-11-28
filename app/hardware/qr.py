import hashlib
import re
import secrets
import uuid
from datetime import date, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db import utcnow
from app.models import AccessGrant, Patient, QrToken, User

# Current form: NP1: plus 10 characters from an uppercase alphabet with no 0, O, 1 or I (50 bits). 14 characters in total,
# so the QR is small (version 2, 25x25 modules at error correction H) and a small fixed focus camera can read it. The code is only valid for 10 minutes,
# can only be used by a registered signed device or a signed in doctor, and is retired by the next code.
# Older forms still work until they expire: NQ: plus 24 base32 characters, and niramaya:patient:<token>.
SHORT_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
QR_RE = re.compile(r"^(?:niramaya:patient:([A-Za-z0-9_\-]{32,128})|NQ:([A-Z2-7]{24})|NP1:([A-HJ-NP-Z2-9]{10}))$")
SCAN_WINDOW_MIN = 10


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def create_qr(session: AsyncSession, patient: Patient, scopes: list[str], grant_minutes: int) -> tuple[str, QrToken]:
    """One live QR per patient: making a new one retires the old one (and any access it already granted)."""
    await revoke_qr(session, patient.id)
    token = "".join(secrets.choice(SHORT_ALPHABET) for _ in range(10))
    row = QrToken(patient_id=patient.id, token_hash=_hash(token), scopes=scopes, grant_minutes=grant_minutes,
                  expires_at=utcnow() + timedelta(minutes=SCAN_WINDOW_MIN))
    session.add(row)
    return f"NP1:{token}", row


async def revoke_qr(session: AsyncSession, patient_id: uuid.UUID) -> int:
    now = utcnow()
    ids = (await session.scalars(select(QrToken.id).where(
        QrToken.patient_id == patient_id, QrToken.revoked_at.is_(None)))).all()
    if not ids:
        return 0
    await session.execute(update(QrToken).where(QrToken.id.in_(ids)).values(revoked_at=now))
    await session.execute(update(AccessGrant).where(
        AccessGrant.qr_token_id.in_(ids), AccessGrant.revoked_at.is_(None)).values(revoked_at=now))
    return len(ids)


async def resolve_qr(session: AsyncSession, qr_string: str) -> tuple[QrToken, Patient, User]:
    text = (qr_string or "").strip()
    if text[:4].upper() == "NP1:":
        text = text.upper()   # a typed or pasted short code may be lower case
    m = QR_RE.match(text)
    if not m:
        raise AppError("QR_INVALID", "That is not a Niramaya patient QR code.")
    qr = await session.scalar(select(QrToken).where(QrToken.token_hash == _hash(m.group(1) or m.group(2) or m.group(3))))
    if qr is None:
        raise AppError("QR_INVALID", "That QR code is not recognised.")
    if qr.revoked_at is not None:
        raise AppError("QR_REVOKED", "The patient has cancelled this QR code.")
    if qr.expires_at < utcnow():
        raise AppError("QR_EXPIRED", "This QR code has expired. Ask the patient to show a new one.")
    patient = await session.get(Patient, qr.patient_id)
    user = await session.get(User, patient.user_id)
    return qr, patient, user


async def grant_from_qr(session: AsyncSession, qr: QrToken, doctor_id: uuid.UUID,
                        patient_user_id: uuid.UUID, *, device_id: uuid.UUID | None = None,
                        via: str | None = None) -> tuple[AccessGrant, bool]:
    """Scanning is the consent moment. Returns (grant, created). Rescanning the same code reuses the grant."""
    now = utcnow()
    g = await session.scalar(select(AccessGrant).where(
        AccessGrant.qr_token_id == qr.id, AccessGrant.grantee_user_id == doctor_id,
        AccessGrant.revoked_at.is_(None), AccessGrant.expires_at > now))
    qr.scan_count += 1
    if g is not None:
        return g, False
    g = AccessGrant(patient_id=qr.patient_id, grantee_user_id=doctor_id, scopes=qr.scopes, source="qr",
                    qr_token_id=qr.id, device_id=device_id, via=via, granted_by_user_id=patient_user_id,
                    expires_at=now + timedelta(minutes=qr.grant_minutes))
    session.add(g)
    return g, True


def age_of(dob: date | None) -> int | None:
    if dob is None:
        return None
    t = date.today()
    return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))


def first_name(user: User) -> str:
    return (user.name or "Patient").split()[0]
