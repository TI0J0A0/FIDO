"""Model providers behind one small interface. Only 'mock' exists in v0.0.1."""

from __future__ import annotations

from fido.providers.base import TextProvider
from fido.providers.mock import MockProvider

SUPPORTED_PROVIDERS = ("mock",)


def build_provider(name: str) -> TextProvider:
    if name == "mock":
        return MockProvider()
    raise ValueError(
        f"unsupported provider {name!r}; supported in v0.0.1: {', '.join(SUPPORTED_PROVIDERS)}"
    )
