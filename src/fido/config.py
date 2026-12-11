"""Explicit configuration. Offline mock by default; unsupported settings fail loudly.

Values come from environment variables (FIDO_*) or keyword overrides. `.env` files
are intentionally NOT auto-loaded, so nothing is configured behind your back.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from fido.providers import SUPPORTED_PROVIDERS

_PACKAGE_ROOT_CONFIG = Path(__file__).resolve().parents[2] / "config"


class ConfigError(Exception):
    pass


def _config_file(name: str) -> Path:
    local = Path.cwd() / "config" / name
    return local if local.exists() else _PACKAGE_ROOT_CONFIG / name


def default_identity_path() -> Path:
    return _config_file("identity.json")


def default_pricing_path() -> Path:
    return _config_file("pricing.json")


class FidoConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["mock", "gemini"] = "mock"
    # Gemini settings (used only when provider == "gemini"; the API key is NOT config).
    gemini_model: str = Field(
        default="gemini-3.5-flash-lite", pattern=r"^[a-z0-9][a-z0-9.\-]{2,63}$"
    )
    gemini_thinking_level: Literal["MINIMAL", "LOW", "MEDIUM", "HIGH", ""] = "MINIMAL"
    gemini_tier: Literal["free", "paid"] = "free"
    # Text-to-speech (voice_tts == "gemini"). Owner-chosen sample on 2026-12-09: Flash TTS, Achird.
    gemini_tts_model: str = Field(
        default="gemini-3.8-flash-tts", pattern=r"^[a-z0-9][a-z0-9.\-]{2,63}$"
    )
    gemini_tts_voice: str = Field(default="Achird", pattern=r"^[A-Za-z][A-Za-z0-9_\-]{1,40}$")
    db_path: Path = Path("data/fido.db")
    log_path: Path | None = Path("data/fido.log")
    identity_path: Path = Field(default_factory=default_identity_path)
    timezone: str = "America/New_York"
    history_limit: int = Field(default=12, ge=0, le=100)
    max_stored_messages: int = Field(default=2000, ge=10, le=100_000)
    memory_context_limit: int = Field(default=20, ge=0, le=200)
    provider_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    max_output_chars: int = Field(default=4000, gt=0, le=20_000)
    max_output_tokens: int = Field(default=1024, gt=0, le=32_000)
    # Tool rounds per turn (each is a separately budgeted provider call). 0 disables tools.
    max_tool_rounds: int = Field(default=3, ge=0, le=5)
    # Voice (M3): push-to-talk limits. Audio is never stored.
    voice_max_seconds: int = Field(default=15, ge=1, le=60)
    voice_max_turns_per_session: int = Field(default=40, ge=1, le=500)
    voice_tts: Literal["gemini", "say", "off"] = "say"
    # Mood-based speaking style for cloud TTS (D35). Off until verified that the voice model
    # follows the style prefix instead of reading it aloud (docs/providers.md).
    voice_style: bool = False
    topic_min_minutes: float = Field(default=20.0, ge=1, le=1440)  # FIDO speaks first (D39)
    # Owner's birthday as "MM-DD" for the board's confetti (D47). Personal data: set it in the
    # git-ignored data/owner.env (read by scripts/run-gateway.sh) or the environment, never in git.
    owner_birthday: str | None = Field(
        default=None, pattern=r"^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"
    )
    # Device gateway (M5). Loopback by default; the board reaches it via Tailscale Funnel (D34).
    gateway_host: str = Field(default="127.0.0.1", pattern=r"^[0-9a-fA-F.:]{2,45}$")
    gateway_port: int = Field(default=8787, ge=1024, le=65535)
    # Budget (application-side guard; also set limits in the provider console).
    pricing_path: Path = Field(default_factory=default_pricing_path)
    export_dir: Path = Path("exports")
    # Learn interests from recurring words in the owner's messages (stored locally).
    interest_learning: bool = True
    budget_monthly_usd: float = Field(default=10.0, ge=0, le=1000)
    budget_daily_usd: float = Field(default=0.50, ge=0, le=1000)
    budget_per_request_usd: float = Field(default=0.05, ge=0, le=100)
    budget_max_calls_per_day: int = Field(default=500, ge=0, le=100_000)

    @model_validator(mode="after")
    def _budget_caps_nest(self) -> FidoConfig:
        if not (self.budget_per_request_usd <= self.budget_daily_usd <= self.budget_monthly_usd):
            raise ValueError("budget caps must satisfy per_request <= daily <= monthly")
        return self

    @property
    def network_enabled(self) -> bool:
        """Network is used only when a real provider is explicitly chosen."""
        return self.provider != "mock"

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {value!r}") from exc
        return value


_ENV_MAP = {
    "FIDO_PROVIDER": "provider",
    "FIDO_DB_PATH": "db_path",
    "FIDO_LOG_PATH": "log_path",
    "FIDO_IDENTITY_PATH": "identity_path",
    "FIDO_TIMEZONE": "timezone",
    "FIDO_HISTORY_LIMIT": "history_limit",
    "FIDO_MAX_STORED_MESSAGES": "max_stored_messages",
    "FIDO_GEMINI_MODEL": "gemini_model",
    "FIDO_GEMINI_THINKING_LEVEL": "gemini_thinking_level",
    "FIDO_GEMINI_TIER": "gemini_tier",
    "FIDO_GEMINI_TTS_MODEL": "gemini_tts_model",
    "FIDO_GEMINI_TTS_VOICE": "gemini_tts_voice",
    "FIDO_MAX_OUTPUT_TOKENS": "max_output_tokens",
    "FIDO_MAX_TOOL_ROUNDS": "max_tool_rounds",
    "FIDO_VOICE_MAX_SECONDS": "voice_max_seconds",
    "FIDO_VOICE_MAX_TURNS": "voice_max_turns_per_session",
    "FIDO_VOICE_TTS": "voice_tts",
    "FIDO_VOICE_STYLE": "voice_style",
    "FIDO_TOPIC_MIN_MINUTES": "topic_min_minutes",
    "FIDO_OWNER_BIRTHDAY": "owner_birthday",
    "FIDO_GATEWAY_HOST": "gateway_host",
    "FIDO_GATEWAY_PORT": "gateway_port",
    "FIDO_PRICING_PATH": "pricing_path",
    "FIDO_EXPORT_DIR": "export_dir",
    "FIDO_INTEREST_LEARNING": "interest_learning",
    "FIDO_BUDGET_MONTHLY_USD": "budget_monthly_usd",
    "FIDO_BUDGET_DAILY_USD": "budget_daily_usd",
    "FIDO_BUDGET_PER_REQUEST_USD": "budget_per_request_usd",
    "FIDO_BUDGET_MAX_CALLS_PER_DAY": "budget_max_calls_per_day",
}


def load_config(env: Mapping[str, str] | None = None, **overrides: Any) -> FidoConfig:
    import os

    env = os.environ if env is None else env
    values: dict[str, Any] = {}
    for var, field in _ENV_MAP.items():
        if var in env and env[var] != "":
            values[field] = env[var]
    values.update(overrides)

    if str(values.get("log_path", "")).lower() in {"off", "none", "false"}:
        values["log_path"] = None
    if str(values.get("gemini_thinking_level", "")).lower() in {"off", "none"}:
        values["gemini_thinking_level"] = ""  # omit thinkingConfig from requests
    provider = values.get("provider", "mock")
    if provider not in SUPPORTED_PROVIDERS:
        raise ConfigError(
            f"Unsupported provider {provider!r}. Supported: {', '.join(SUPPORTED_PROVIDERS)}."
        )
    if "FIDO_NETWORK_ENABLED" in env:
        raise ConfigError(
            "FIDO_NETWORK_ENABLED is not a setting. Network is used only when you choose a "
            "real provider with FIDO_PROVIDER (the default 'mock' is fully offline)."
        )

    try:
        return FidoConfig(**values)
    except ValidationError as exc:
        raise ConfigError(f"Invalid FIDO configuration:\n{exc}") from exc
