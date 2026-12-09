"""Application settings.

Normative reference: ``docs/CONTRACT.md`` §2 — the variable names and defaults in
that table are the contract. Every optional integration value defaults to an empty
string so importing this module (and therefore the whole app) never fails just
because Google/Gemini credentials have not been configured yet. Missing
credentials become a clearly worded ``503`` at call time instead.

Settings are cached: use :func:`get_settings` everywhere rather than constructing
``Settings()`` directly, so a single instance (and a single ``.env`` read) is
shared by the whole process.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["Settings", "get_settings"]

#: Default values from CONTRACT §2. Kept as module constants so they can be
#: referenced in documentation/tests without instantiating ``Settings``.
DEFAULT_DATABASE_URL = "postgresql+asyncpg://pickleball:pickleball@localhost:5432/pickleball"
DEFAULT_GOOGLE_OAUTH_REDIRECT_URI = "http://localhost:8000/api/auth/google/callback"
DEFAULT_GOOGLE_CALENDAR_ID = "primary"
DEFAULT_GEMINI_MODEL = "gemini-2.0-flash"
DEFAULT_TIMEZONE = "Asia/Manila"
DEFAULT_FRONTEND_ORIGIN = "http://localhost:5173"
DEFAULT_CORS_ALLOW_ORIGINS = "http://localhost:5173"


class Settings(BaseSettings):
    """Runtime configuration loaded from the environment and/or ``backend/.env``."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Database ---------------------------------------------------------
    # Accepts both ``postgresql+asyncpg://…`` and ``sqlite+aiosqlite:///…``.
    DATABASE_URL: str = Field(default=DEFAULT_DATABASE_URL)

    # --- Single-user auth -------------------------------------------------
    ALLOWED_EMAIL: str = Field(default="you@example.com")
    SESSION_SECRET: str = Field(default="dev-only-change-me")

    # --- Google OAuth (login) --------------------------------------------
    GOOGLE_OAUTH_CLIENT_ID: str = Field(default="")
    GOOGLE_OAUTH_CLIENT_SECRET: str = Field(default="")
    GOOGLE_OAUTH_REDIRECT_URI: str = Field(default=DEFAULT_GOOGLE_OAUTH_REDIRECT_URI)

    # --- Google Calendar sync --------------------------------------------
    GOOGLE_CALENDAR_REFRESH_TOKEN: str = Field(default="")
    GOOGLE_CALENDAR_ID: str = Field(default=DEFAULT_GOOGLE_CALENDAR_ID)

    # --- Gemini -----------------------------------------------------------
    GEMINI_API_KEY: str = Field(default="")
    GEMINI_MODEL: str = Field(default=DEFAULT_GEMINI_MODEL)

    # --- Misc -------------------------------------------------------------
    DEFAULT_TIMEZONE: str = Field(default=DEFAULT_TIMEZONE)
    FRONTEND_ORIGIN: str = Field(default=DEFAULT_FRONTEND_ORIGIN)
    COOKIE_SECURE: bool = Field(default=False)
    CORS_ALLOW_ORIGINS: str = Field(default=DEFAULT_CORS_ALLOW_ORIGINS)

    @field_validator(
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_REDIRECT_URI",
        "GOOGLE_CALENDAR_REFRESH_TOKEN",
        "GOOGLE_CALENDAR_ID",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "DEFAULT_TIMEZONE",
        "FRONTEND_ORIGIN",
        "CORS_ALLOW_ORIGINS",
        "SESSION_SECRET",
        "ALLOWED_EMAIL",
        "DATABASE_URL",
        mode="before",
    )
    @classmethod
    def _strip_strings(cls, value: object) -> object:
        """Trim surrounding whitespace; tolerate ``None`` from an empty env var.

        ``pydantic-settings`` reads an env var that is set but empty as ``""``,
        which is what we want for the optional credentials — but a compose file
        can also inject ``None``, and ``None`` must not blow up validation for
        values that only ever gate a ``503``.
        """

        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @property
    def cors_allow_origins_list(self) -> list[str]:
        """``CORS_ALLOW_ORIGINS`` split into a list, whitespace and empties removed."""

        return [origin for origin in (part.strip() for part in self.CORS_ALLOW_ORIGINS.split(",")) if origin]

    # --- Integration readiness helpers ------------------------------------
    # These keep the "is it configured?" question in one place so routers and
    # services can raise a 503 without re-deriving the rules.

    @property
    def google_oauth_configured(self) -> bool:
        return bool(self.GOOGLE_OAUTH_CLIENT_ID and self.GOOGLE_OAUTH_CLIENT_SECRET)

    @property
    def google_calendar_configured(self) -> bool:
        return bool(self.google_oauth_configured and self.GOOGLE_CALENDAR_REFRESH_TOKEN)

    @property
    def gemini_configured(self) -> bool:
        return bool(self.GEMINI_API_KEY)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` instance."""

    return Settings()
