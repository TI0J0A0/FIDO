"""Explicit configuration. Offline mock by default; unsupported settings fail loudly.

Values come from environment variables (FIDO_*) or keyword overrides. `.env` files
are intentionally NOT auto-loaded, so nothing is configured behind your back.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from fido.providers import SUPPORTED_PROVIDERS

_PACKAGE_ROOT_IDENTITY = Path(__file__).resolve().parents[2] / "config" / "identity.json"


class ConfigError(Exception):
    pass


def default_identity_path() -> Path:
    local = Path.cwd() / "config" / "identity.json"
    return local if local.exists() else _PACKAGE_ROOT_IDENTITY


class FidoConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["mock"] = "mock"
    db_path: Path = Path("data/fido.db")
    log_path: Path | None = Path("data/fido.log")
    identity_path: Path = Field(default_factory=default_identity_path)
    timezone: str = "America/New_York"
    history_limit: int = Field(default=12, ge=0, le=100)
    max_stored_messages: int = Field(default=2000, ge=10, le=100_000)
    memory_context_limit: int = Field(default=20, ge=0, le=200)
    provider_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    max_output_chars: int = Field(default=4000, gt=0, le=20_000)
    # Real network features do not exist in M0. This is a hard "no", not a toggle.
    network_enabled: Literal[False] = False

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
    "FIDO_NETWORK_ENABLED": "network_enabled",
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
    provider = values.get("provider", "mock")
    if provider not in SUPPORTED_PROVIDERS:
        raise ConfigError(
            f"Unsupported provider {provider!r}. v0.0.1 supports only: "
            f"{', '.join(SUPPORTED_PROVIDERS)} (offline, no cost)."
        )
    if str(values.get("network_enabled", "false")).lower() not in {"false", "0", "no"}:
        raise ConfigError("Network features are not available in v0.0.1 (M0 is fully offline).")
    values.pop("network_enabled", None)

    try:
        return FidoConfig(**values)
    except ValidationError as exc:
        raise ConfigError(f"Invalid FIDO configuration:\n{exc}") from exc
