"""Model providers behind one small interface.

`mock` (offline, default) and `gemini` (real, explicit opt-in via FIDO_PROVIDER=gemini
plus GEMINI_API_KEY in the environment). API keys are read here, at the edge, and are
never stored in FidoConfig, logs, or the database.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING

from fido.providers.base import TextProvider
from fido.providers.mock import MockProvider

if TYPE_CHECKING:
    from fido.config import FidoConfig

SUPPORTED_PROVIDERS = ("mock", "gemini")
API_KEY_ENV = {"gemini": "GEMINI_API_KEY"}


class ProviderSetupError(Exception):
    pass


def build_provider(config: FidoConfig, env: Mapping[str, str] | None = None) -> TextProvider:
    env = os.environ if env is None else env
    if config.provider == "mock":
        return MockProvider()
    if config.provider == "gemini":
        from fido.providers.gemini import GeminiProvider

        key = env.get(API_KEY_ENV["gemini"], "").strip()
        if not key:
            raise ProviderSetupError(
                "FIDO_PROVIDER=gemini but GEMINI_API_KEY is not set in this terminal. "
                "See docs/providers.md (store it in the macOS Keychain, never in the repo)."
            )
        return GeminiProvider(
            api_key=key,
            model=config.gemini_model,
            thinking_level=config.gemini_thinking_level,
            speech_model=config.gemini_tts_model,
            speech_voice=config.gemini_tts_voice,
        )
    raise ProviderSetupError(
        f"unsupported provider {config.provider!r}; supported: {', '.join(SUPPORTED_PROVIDERS)}"
    )
