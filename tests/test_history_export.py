from __future__ import annotations

import json
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from fido.cli import CommandLoop
from fido.config import load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.memory.repository import MAX_REVISIONS_PER_MEMORY, SQLiteRepository


@pytest.fixture
def xcore(tmp_path: Path, clock: FixedClock) -> Iterator[FidoCore]:
    config = load_config(
        env={}, db_path=tmp_path / "f.db", log_path=None, export_dir=tmp_path / "exports"
    )
    core = FidoCore.create(config, clock=clock)
    yield core
    core.close()


def _revision_count(repo: SQLiteRepository) -> int:
    with repo.transaction():
        return repo._conn.execute("SELECT COUNT(*) FROM memory_revisions").fetchone()[0]


# ---------------------------------------------------------------------- history


def test_create_edit_and_noop_edit(xcore: FidoCore, clock: FixedClock) -> None:
    record, _ = xcore.remember("coffee", "black")
    clock.advance(minutes=5)
    xcore.remember("coffee", "black, no sugar")
    clock.advance(minutes=5)
    xcore.remember("coffee", "black, no sugar")  # same value: no new revision

    _, history = xcore.memory_history(record.id)
    assert [(r.change, r.old_value, r.new_value) for r in history] == [
        ("created", None, "black"),
        ("edited", "black", "black, no sugar"),
    ]
    assert history[1].changed_at > history[0].changed_at


def test_history_is_bounded(xcore: FidoCore) -> None:
    record, _ = xcore.remember("counter", "0")
    for i in range(1, 40):
        xcore.remember("counter", str(i))
    _, history = xcore.memory_history(record.id)
    assert len(history) == MAX_REVISIONS_PER_MEMORY
    assert history[-1].new_value == "39"  # newest kept, oldest dropped


def test_forget_removes_history_too(xcore: FidoCore) -> None:
    record, _ = xcore.remember("first_crush", "Alex")
    xcore.remember("first_crush", "Sam")
    xcore.remember("coffee", "black")
    assert _revision_count(xcore.repo) == 3

    xcore.forget(record.id)
    assert _revision_count(xcore.repo) == 1  # only coffee's revision remains
    assert xcore.memory_history(record.id) == (None, [])


def test_migration_backfills_existing_memories(db_path: Path, clock: FixedClock) -> None:
    repo = SQLiteRepository.open(db_path)
    with repo.transaction():  # simulate a database created before migration 0003
        repo._conn.execute("DROP TABLE memory_revisions")
        repo._conn.execute("DELETE FROM schema_migrations WHERE version = 3")
        repo._conn.execute(
            "INSERT INTO memories (id, key, value, source, created_at, updated_at) "
            "VALUES ('m-old00001', 'pet', 'Rex', 'owner_explicit', ?, ?)",
            (clock.now().isoformat(), clock.now().isoformat()),
        )
    repo.close()

    repo = SQLiteRepository.open(db_path)  # migration 0003 runs again
    try:
        [rev] = repo.memory_history("m-old00001")
        assert (rev.change, rev.old_value, rev.new_value) == ("imported", None, "Rex")
    finally:
        repo.close()


# ---------------------------------------------------------------------- export


def test_basic_export_is_owner_only_and_complete(xcore: FidoCore) -> None:
    xcore.remember("coffee", "black")
    xcore.remember("coffee", "black, no sugar")
    xcore.handle_user_input("hi")

    path, counts = xcore.export()
    assert counts == {"memories": 1, "interests": 0}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.parent == xcore.config.export_dir

    data = json.loads(path.read_text("utf-8"))
    assert data["schema_version"] == 1 and data["scope"] == "basic"
    [memory] = data["memories"]
    assert memory["key"] == "coffee" and memory["value"] == "black, no sugar"
    assert [h["change"] for h in memory["history"]] == ["created", "edited"]
    assert "messages" not in data and "events" not in data
    assert data["state"]["values"]["familiarity"] >= 0


def test_full_export_adds_messages_and_events(xcore: FidoCore) -> None:
    xcore.handle_user_input("hello there")
    path, counts = xcore.export("full")
    data = json.loads(path.read_text("utf-8"))
    assert counts["messages"] == 2 and counts["events"] >= 2
    assert data["messages"][0]["content"] == "hello there"
    assert data["events"][0]["type"] == "core.initialized"  # oldest first


def test_export_never_overwrites(xcore: FidoCore) -> None:
    first, _ = xcore.export()
    second, _ = xcore.export()  # same frozen clock -> same timestamp
    assert first != second and second.name.endswith("-1.json")
    assert first.exists() and second.exists()


def test_forgotten_memory_absent_from_later_export(xcore: FidoCore) -> None:
    record, _ = xcore.remember("old_phone", "1234")
    before, _ = xcore.export()
    xcore.forget(record.id)
    after, _ = xcore.export()
    assert "old_phone" in before.read_text("utf-8")  # past exports are untouched (documented)
    assert "old_phone" not in after.read_text("utf-8")


# ---------------------------------------------------------------------- CLI


def test_history_and_export_commands(xcore: FidoCore) -> None:
    out: list[str] = []
    loop = CommandLoop(xcore, out=out.append)
    record, _ = xcore.remember("city", "Boston")
    xcore.remember("city", "New York")

    loop.handle(f"/history {record.id}")
    assert out[0] == f"History of {record.id} (city), oldest first:"
    assert "created  'Boston'" in out[1] and "edited   'Boston' -> 'New York'" in out[2]

    out.clear()
    loop.handle("/history m-nope")
    assert out == ["No memory with id 'm-nope'."]

    out.clear()
    loop.handle("/export")
    assert out[0].startswith("Exported 1 memories, 0 interests to ") and "owner-only" in out[0]

    out.clear()
    loop.handle("/export everything")
    assert out == ["Usage: /export [full]"]

    out.clear()
    loop.handle(f"/forget {record.id}")
    assert "and its edit history" in out[0] and "exports you made" in out[0]
