"""Application settings, loaded from the .env file.

Secrets are stored as SecretStr so they are hidden ("**********") if a
settings object is ever printed or logged.

SAFETY: EXECUTION_MODE only accepts "paper". Any other value (e.g. "live")
makes Settings() raise a validation error, so the program stops at startup.
"""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_EXECUTION_MODE = "paper"


class Settings(BaseSettings):
    """All configuration for AutoTrade AI. Field names map to .env keys."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    execution_mode: Literal["paper"] = "paper"

    angel_api_key: SecretStr | None = None
    angel_client_code: str | None = None
    angel_pin: SecretStr | None = None
    angel_totp_secret: SecretStr | None = None

    mongodb_uri: SecretStr | None = None
    mongodb_db: str = "autotrade"

    log_level: str = "INFO"
    display_timezone: str = "Asia/Kolkata"

    @field_validator("execution_mode", mode="before")
    @classmethod
    def _only_paper(cls, value: object) -> str:
        """Reject every execution mode except "paper" (fail closed)."""
        normalised = str(value).strip().lower()
        if normalised != ALLOWED_EXECUTION_MODE:
            raise ValueError(
                f"EXECUTION_MODE={value!r} is not allowed. Phase 1 is paper "
                "trading only; live trading needs a separate reviewed phase."
            )
        return normalised

    @field_validator("mongodb_db", "log_level", mode="before")
    @classmethod
    def _blank_means_default(cls, value: object, info: ValidationInfo) -> object:
        """Treat an empty value in .env (e.g. `LOG_LEVEL=`) as 'use the default'."""
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load settings once and reuse them. Raises if EXECUTION_MODE != paper."""
    return Settings()
