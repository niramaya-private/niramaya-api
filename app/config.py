from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_SECRET = "dev-only-secret-change-me-dev-only-secret"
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
    gemini_api_key: str = ""
    sarvam_api_key: str = ""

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
        if self.otp_return_code is None:
            self.otp_return_code = self.env == "dev"
        if self.env != "dev":
            if self.jwt_secret == DEV_SECRET or len(self.jwt_secret) < 32:
                raise ValueError("JWT_SECRET must be set to a random value of 32+ characters outside dev")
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
