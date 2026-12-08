"""Local structured logging (JSON lines).

Logs record *metadata* only: event names, IDs, latency, error types. They never
contain message text, memory values, prompts, or secrets.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

LOGGER_NAME = "fido"
_REDACT_KEYS = ("key", "token", "secret", "password", "authorization", "content", "value")


def redact(fields: dict[str, Any]) -> dict[str, Any]:
    return {
        k: "[redacted]" if any(part in k.lower() for part in _REDACT_KEYS) else v
        for k, v in fields.items()
    }


class JsonLinesFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "event": record.getMessage(),
            **redact(getattr(record, "fido", {})),
        }
        return json.dumps(entry, default=str)


def configure_logging(path: Path | None) -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    if path is None:
        logger.addHandler(logging.NullHandler())
        return logger
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(JsonLinesFormatter())
    logger.addHandler(handler)
    os.chmod(path, 0o600)
    return logger


def log_event(event: str, **fields: Any) -> None:
    logging.getLogger(LOGGER_NAME).info(event, extra={"fido": fields})
