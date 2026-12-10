"""Owner data export (M2): a plain JSON snapshot of what FIDO knows.

Design notes for study:
- The file is created with os.open(O_CREAT | O_EXCL, 0o600): it can never overwrite
  an existing file, and it is owner-only from the very first byte (no window where
  a default 0644 file exists before a chmod).
- The export is PLAINTEXT. It is git-ignored (exports/), but anything you copy it to
  (cloud drives, email) gets a copy of your memories. FIDO's /forget cannot reach it.
- "basic" = identity, memories with history, current state, usage summary.
  "full" adds every stored conversation message and the event log.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fido import __version__

EXPORT_SCHEMA_VERSION = 1
ExportScope = Literal["basic", "full"]


def write_export(data: dict[str, Any], directory: Path, now: datetime) -> Path:
    directory = directory.expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    for attempt in range(100):
        suffix = "" if attempt == 0 else f"-{attempt}"
        path = directory / f"fido-export-{stamp}{suffix}.json"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        return path
    raise FileExistsError(f"too many exports with timestamp {stamp} in {directory}")


def export_header(scope: ExportScope, now: datetime) -> dict[str, Any]:
    return {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "fido_version": __version__,
        "scope": scope,
        "exported_at": now.isoformat(),
        "notice": (
            "Plaintext copy of FIDO's local data. Keep it private. Deleting memories in "
            "FIDO later does not change this file."
        ),
    }
