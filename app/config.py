from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET = "dev-only-secret-change-me-dev-only-secret"
DEV_FIELD_KEY = "dev-only-field-key-dev-only-field-key"
LANGUAGES = ["en", "hi", "ml", "ta", "te", "kn", "bn", "mr"]


class Settings(BaseSettings):
    """All configuration comes from environment variables, named like the SSM parameters."""

    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    env: str = "dev"
    database_url: str = "postgresql://niramaya:niramaya@postgres:5432/niramaya"
    neo4j_uri: str = "bolt://neo4j:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: str = "niramaya-dev"
    s3_bucket: str = "niramaya-files-dev"
    s3_endpoint_url: str | None = None
    aws_region: str = "ap-south-1"
    jwt_secret: str = DEV_SECRET
    field_key: str = ""
    gemini_api_key: str = ""  # optional and deprecated: only a last resort fallback for chat when OpenRouter fails. Nothing requires it.
    sarvam_api_key: str = ""
    tts_provider: str = "auto"  # auto (Cartesia, then Sarvam, then offline), cartesia, or sarvam
    cartesia_api_key: str = ""
    cartesia_model: str = "sonic-3"
    openfda_api_key: str = ""
    resend_api_key: str = ""
    mail_from: str = "Niramaya <niramaya@omrajpal.in>"
    mail_only_to: str = "orajpal_be23@thapar.edu"  # testing guard: only this inbox (and its plus addresses) gets mail. Empty opens it up.
    sarvam_stt_model: str = "saaras:v3"
    sarvam_translate_model: str = "mayura:v1"
    sarvam_tts_model: str = "bulbul:v3"
    sarvam_tts_speaker: str = "ritu"
    gemini_model: str = "gemini-2.5-flash"
    llm_provider: str = "auto"  # auto (OpenRouter, then direct Gemini if its optional key is set, then offline), openrouter, gemini or fake
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "google/gemini-2.5-flash"  # chat. Any OpenRouter model id; it must support tool calling for the tool loop
    openrouter_ocr_model: str = "google/gemini-2.5-flash"  # lab report reading. Must accept images and PDFs
    openrouter_embed_model: str = "openai/text-embedding-3-small"  # must honour `dimensions`: vectors are 256 wide. Changing it needs a full reindex
    llm_timeout_s: float = 30.0  # read timeout of one model call
    llm_cache_s: int = 120  # identical model calls inside this window are answered from memory (0 turns it off)
    agent_log_days: int = 365  # how long the agent interaction log keeps rows (0 keeps them forever)

    bot_api_key: str = ""  # shared secret of the Telegram bot service. Empty turns the /api/bot routes off
    telegram_bot_username: str = ""  # used only to build the t.me link shown with a link code
    telegram_link_days: int = 90  # a link ends this many days after it was last used

    erasure_execute_enabled: bool = False  # a real account erasure only runs when this is true (dry runs always work)
    erasure_job_enabled: bool = False  # the loop that picks up erasures whose grace has ended
    erasure_grace_days: int = 7

    consult_stale_hours: int = 8  # a consult left open this long is closed automatically (0 turns it off)
    access_ttl_min: int = 15
    refresh_ttl_days: int = 30
    otp_ttl_s: int = 300
    otp_resend_s: int = 30
    otp_max_attempts: int = 5
    otp_max_per_hour: int = 10
    otp_return_code: bool | None = None

    @model_validator(mode="after")
    def _finish(self) -> "Settings":
        if not self.s3_endpoint_url:
            self.s3_endpoint_url = None
        if not self.field_key:
            self.field_key = DEV_FIELD_KEY if self.env == "dev" else ""
        if self.otp_return_code is None:
            # In dev the code comes back in the response only when no email provider is set up.
            self.otp_return_code = self.env == "dev" and not self.resend_api_key
        if self.env != "dev":
            if self.jwt_secret == DEV_SECRET or len(self.jwt_secret) < 32:
                raise ValueError("JWT_SECRET must be set to a random value of 32+ characters outside dev")
            if len(self.field_key) < 32:
                raise ValueError("FIELD_KEY must be set to a random value of 32+ characters outside dev")
        return self

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        for prefix in ("postgresql://", "postgres://"):
            if url.startswith(prefix):
                return "postgresql+asyncpg://" + url[len(prefix):]
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
