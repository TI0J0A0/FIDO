"""Deterministic policy checks. The model can never change these at runtime.

The secret detection here is a best-effort *guardrail* against accidentally saving
credentials as memories; it is not a guarantee. Don't rely on it as a vault.
"""

from __future__ import annotations

import re

MAX_INPUT_CHARS = 4000
MAX_MEMORY_VALUE_CHARS = 500
MEMORY_KEY = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "senha",
    "secret",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "credit_card",
    "card_number",
    "cvv",
    "ssn",
    "cpf",
    "pin_code",
)

SECRET_VALUE_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),  # OpenAI/Anthropic-style keys
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),  # Google API key
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),  # GitHub tokens
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),  # Slack tokens
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),  # card-number-like digit runs
)

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class PolicyViolation(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_user_input(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise PolicyViolation("empty_input", "Input is empty.")
    if len(cleaned) > MAX_INPUT_CHARS:
        raise PolicyViolation(
            "input_too_long", f"Input is too long ({len(cleaned)} > {MAX_INPUT_CHARS} chars)."
        )
    if _CONTROL_CHARS.search(cleaned):
        raise PolicyViolation("control_characters", "Input contains control characters.")
    return cleaned


def looks_like_secret(text: str) -> bool:
    return any(p.search(text) for p in SECRET_VALUE_PATTERNS)


def validate_memory(key: str, value: str) -> tuple[str, str]:
    """Normalize and check an owner-requested memory. Returns (key, value)."""
    key = key.strip().lower()
    value = value.strip()
    if not MEMORY_KEY.match(key):
        raise PolicyViolation(
            "invalid_memory_key",
            "Memory keys must start with a letter and use only a-z, 0-9, '_', '.', '-' "
            "(max 64 chars), e.g. preferred_language.",
        )
    if not value:
        raise PolicyViolation("empty_memory_value", "Memory value is empty.")
    if len(value) > MAX_MEMORY_VALUE_CHARS:
        raise PolicyViolation(
            "memory_value_too_long", f"Memory value exceeds {MAX_MEMORY_VALUE_CHARS} chars."
        )
    if _CONTROL_CHARS.search(value):
        raise PolicyViolation("control_characters", "Memory value contains control characters.")
    if any(part in key for part in SENSITIVE_KEY_PARTS) or looks_like_secret(value):
        raise PolicyViolation(
            "sensitive_memory_refused",
            "That looks like a password, key, token, or card number. FIDO does not store "
            "secrets as memories; use a password manager instead.",
        )
    return key, value
