import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

log = logging.getLogger("niramaya.db")


def utcnow() -> datetime:
    return datetime.now(UTC)


# create_all never alters existing tables, so additive changes go here. Every statement must be idempotent.
MIGRATIONS = [
    "ALTER TABLE access_grants ADD COLUMN IF NOT EXISTS qr_token_id UUID",
    "ALTER TABLE prescriptions ADD COLUMN IF NOT EXISTS tests JSON",
    "ALTER TABLE refresh_tokens ADD COLUMN IF NOT EXISTS mfa BOOLEAN DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret_enc VARCHAR(200)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_pending_enc VARCHAR(200)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_last_step BIGINT",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS prev_hash VARCHAR(64)",
    "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS row_hash VARCHAR(64)",
    "ALTER TABLE consults ADD COLUMN IF NOT EXISTS planned_procedure VARCHAR(160)",
    "ALTER TABLE consults ADD COLUMN IF NOT EXISTS planned_procedure_id VARCHAR(40)",
    "ALTER TABLE consults ADD COLUMN IF NOT EXISTS body_area JSON",
    "ALTER TABLE consults ADD COLUMN IF NOT EXISTS plan_confirmed BOOLEAN DEFAULT FALSE",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS height_cm DOUBLE PRECISION",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS weight_kg DOUBLE PRECISION",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS avatar_seed VARCHAR(24)",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS health_prompted_at TIMESTAMPTZ",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS notifications_prompted_at TIMESTAMPTZ",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS onboarding_done BOOLEAN NOT NULL DEFAULT TRUE",
    "ALTER TABLE patients ALTER COLUMN sex TYPE VARCHAR(16)",
    "ALTER TABLE transcript_segments ADD COLUMN IF NOT EXISTS speaker_by VARCHAR(8) NOT NULL DEFAULT 'typed'",
    "ALTER TABLE patient_messages ADD COLUMN IF NOT EXISTS prescription_id UUID",
    "ALTER TABLE prescription_items ADD COLUMN IF NOT EXISTS prn BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE transcript_segments ADD COLUMN IF NOT EXISTS text_en TEXT",
    "ALTER TABLE transcript_segments ADD COLUMN IF NOT EXISTS voice JSON",
    "CREATE SEQUENCE IF NOT EXISTS prescription_number_seq",
    "ALTER TABLE access_grants ADD COLUMN IF NOT EXISTS device_id UUID",
    "ALTER TABLE access_grants ADD COLUMN IF NOT EXISTS via VARCHAR(10)",
    "CREATE INDEX IF NOT EXISTS ix_access_grants_device_id ON access_grants (device_id)",
    "ALTER TABLE patients ADD COLUMN IF NOT EXISTS health_synced_at TIMESTAMPTZ",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_appointment_slot ON appointments (doctor_user_id, starts_at) WHERE status <> 'cancelled'",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS confirmation VARCHAR(10) NOT NULL DEFAULT 'confirmed'",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS decline_note VARCHAR(300)",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS rescheduled_from TIMESTAMPTZ",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS rescheduled_by VARCHAR(10)",
    "ALTER TABLE visit_summaries ADD COLUMN IF NOT EXISTS is_draft BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE visit_summaries ADD COLUMN IF NOT EXISTS released_at TIMESTAMPTZ",
    "ALTER TABLE visit_summaries ADD COLUMN IF NOT EXISTS released_by UUID",
    "ALTER TABLE visit_summaries ADD COLUMN IF NOT EXISTS edited BOOLEAN NOT NULL DEFAULT FALSE",
]


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    get_settings().async_database_url, pool_pre_ping=True, pool_size=5, max_overflow=5,
    connect_args={"timeout": 5, "command_timeout": 30},
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session():
    async with SessionLocal() as session:
        try:
            yield session
        except BaseException:
            await session.rollback()
            raise


async def init_db(retries: int = 30, delay: float = 2.0) -> None:
    """Wait for Postgres, enable pgvector, create tables. Raises after the retries run out."""
    import app.models  # noqa: F401  (register tables)
    import app.caregivers.models, app.dataportability.models, app.emergency.models, app.vaccines.models  # noqa: F401,E401

    last: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            async with engine.begin() as conn:
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                await conn.run_sync(Base.metadata.create_all)
                for stmt in MIGRATIONS:
                    await conn.execute(text(stmt))
            return
        except Exception as exc:  # connection refused, starting up, and so on
            last = exc
            log.warning("database not ready (attempt %s/%s): %s", attempt, retries, type(exc).__name__)
            await asyncio.sleep(delay)
    raise RuntimeError("database never became ready") from last
