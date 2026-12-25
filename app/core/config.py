"""Application settings loaded from environment variables and .env."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "POS"
    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str | None = None
    test_database_url: str | None = None
    database_pool_size: int = 5
    database_max_overflow: int = 10
    database_pool_recycle_seconds: int = 1800
    business_timezone: str = "Asia/Bahrain"
    currency: str = "BHD"

    # Public URL used in emailed links (verification, notifications).
    public_base_url: str = "http://127.0.0.1:8000"

    # Sessions: server-side rows; the cookie holds only a random token.
    session_cookie_name: str = "pos_session"
    admin_session_cookie_name: str = "pos_admin_session"
    session_ttl_hours: int = 12
    admin_session_ttl_minutes: int = 60
    # None means "secure everywhere except development and test".
    session_cookie_secure: bool | None = None

    # Authentication hardening.
    email_verification_ttl_hours: int = 24
    max_failed_logins: int = 5
    login_lockout_minutes: int = 15

    # Email delivery: console (development only), memory (tests) or smtp.
    email_backend: str = "console"
    email_from: str = "no-reply@pos.invalid"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = True

    # Days a customer receipt link stays valid (0 = no expiry).
    receipt_link_ttl_days: int = 90

    # Plan assigned to newly submitted businesses.
    default_plan_code: str = "starter"

    @property
    def cookies_secure(self) -> bool:
        if self.session_cookie_secure is not None:
            return self.session_cookie_secure
        return self.app_env.lower() not in {"development", "test"}

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
