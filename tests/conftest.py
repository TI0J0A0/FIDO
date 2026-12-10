from __future__ import annotations

import socket
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fido.config import FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.memory.repository import SQLiteRepository

START = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that tries to open a network connection."""

    def guard(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("network access is forbidden in FIDO tests")

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run each test inside its tmp dir so relative default paths (data/, exports/)
    can never write into the repository."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(START)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "fido.db"


@pytest.fixture
def config(db_path: Path, tmp_path: Path) -> FidoConfig:
    # Every path a test can write to lives under tmp_path, never in the repo.
    return load_config(env={}, db_path=db_path, log_path=None, export_dir=tmp_path / "exports")


@pytest.fixture
def repo(db_path: Path) -> Iterator[SQLiteRepository]:
    r = SQLiteRepository.open(db_path)
    yield r
    r.close()


@pytest.fixture
def core(config: FidoConfig, clock: FixedClock) -> Iterator[FidoCore]:
    c = FidoCore.create(config, clock=clock)
    yield c
    c.close()
