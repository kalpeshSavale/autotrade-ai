"""Application settings, loaded from the .env file.

Secrets are stored as SecretStr so they are hidden ("**********") if a
settings object is ever printed or logged.

SAFETY: EXECUTION_MODE only accepts "paper". Any other value (e.g. "live")
makes Settings() raise a validation error, so the program stops at startup.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator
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

    # --- EMA + VWAP + RSI strategy (Phase 3) ---
    strategy_ema_fast: int = Field(default=9, ge=2)
    strategy_ema_slow: int = Field(default=21, ge=3)
    strategy_rsi_period: int = Field(default=14, ge=2)
    strategy_volume_avg_period: int = Field(default=20, ge=2)
    strategy_rsi_long_min: float = Field(default=55.0, ge=0, le=100)
    strategy_rsi_long_max: float = Field(default=70.0, ge=0, le=100)
    strategy_rsi_short_min: float = Field(default=30.0, ge=0, le=100)  # mirror of 55-70
    strategy_rsi_short_max: float = Field(default=45.0, ge=0, le=100)
    strategy_volume_multiplier: float = Field(default=1.5, gt=0)
    # Candles needed before any signal (EMAs need time to settle after start).
    strategy_warmup_bars: int = Field(default=50, ge=0)
    allow_short: bool = False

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

    @field_validator(
        "mongodb_db", "log_level",
        "strategy_ema_fast", "strategy_ema_slow", "strategy_rsi_period",
        "strategy_volume_avg_period", "strategy_rsi_long_min", "strategy_rsi_long_max",
        "strategy_rsi_short_min", "strategy_rsi_short_max", "strategy_volume_multiplier",
        "strategy_warmup_bars", "allow_short",
        mode="before",
    )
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
