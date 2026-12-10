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
    """Fail any test that tries to reach the network. Loopback (this machine) is allowed,
    so the gateway can be tested with a real local HTTP server."""
    real_connect = socket.socket.connect
    real_create = socket.create_connection
    loopback = {"127.0.0.1", "::1", "localhost"}

    def is_loopback(address: object) -> bool:
        return isinstance(address, tuple) and bool(address) and address[0] in loopback

    def guard_connect(sock: socket.socket, address: object) -> None:
        if not is_loopback(address):
            raise RuntimeError("network access is forbidden in FIDO tests")
        real_connect(sock, address)  # type: ignore[arg-type]

    def guard_create(address: object, *args: object, **kwargs: object) -> socket.socket:
        if not is_loopback(address):
            raise RuntimeError("network access is forbidden in FIDO tests")
        return real_create(address, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", guard_connect)
    monkeypatch.setattr(socket, "create_connection", guard_create)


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
