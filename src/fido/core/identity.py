"""FIDO's stable identity, loaded from a versioned file owned by the user.

The identity lives in FIDO's own system (config/identity.json), not inside any
provider's conversation thread, so it survives provider changes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from fido.core.character import Character
from fido.core.contracts import Frozen, Language
from fido.core.personality import PersonalityValues


class IdentityError(Exception):
    pass


class LanguageConfig(Frozen):
    supported: tuple[Language, ...] = Field(min_length=1)
    default: Language

    @model_validator(mode="after")
    def _default_is_supported(self) -> LanguageConfig:
        if self.default not in self.supported:
            raise ValueError("default language must be in the supported list")
        return self


class Identity(Frozen):
    schema_version: Literal[1]
    identity_version: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=40)
    formerly: tuple[str, ...] = ()
    nature: str = Field(min_length=1, max_length=500)
    languages: LanguageConfig
    traits: tuple[str, ...] = Field(min_length=1)
    principles: tuple[str, ...] = Field(min_length=1)
    baseline: PersonalityValues
    character: Character | None = None  # D35; absent = traits-only (older identity files)


def load_identity(path: Path) -> Identity:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise IdentityError(f"identity file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise IdentityError(f"identity file is not valid JSON: {path} ({exc})") from exc
    try:
        return Identity.model_validate(raw)
    except ValidationError as exc:
        raise IdentityError(f"identity file is invalid: {path}\n{exc}") from exc
