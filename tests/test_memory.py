from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

import pytest

from fido.core.contracts import Role
from fido.memory.repository import SQLiteRepository, StorageError, available_migrations
from fido.policy.rules import PolicyViolation, validate_memory
from tests.conftest import START


def test_migrations_apply_once_and_are_recorded(db_path: Path) -> None:
    repo = SQLiteRepository.open(db_path)
    versions = [v for v, _, _ in available_migrations()]
    assert repo.schema_versions() == versions
    assert repo.migrate() == []  # idempotent: nothing left to apply
    repo.close()
    repo = SQLiteRepository.open(db_path)
    assert repo.schema_versions() == versions
    repo.close()


def test_refuses_database_from_newer_fido(db_path: Path) -> None:
    SQLiteRepository.open(db_path).close()
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO schema_migrations VALUES (9999, 'future', 'x')")
    with pytest.raises(StorageError, match="newer"):
        SQLiteRepository.open(db_path)


def test_database_file_is_owner_only(db_path: Path) -> None:
    SQLiteRepository.open(db_path).close()
    mode = stat.S_IMODE(db_path.stat().st_mode)
    assert mode == 0o600


def test_unopenable_path_raises_storage_error(tmp_path: Path) -> None:
    with pytest.raises(StorageError):
        SQLiteRepository.open(tmp_path)  # a directory, not a file


def test_save_list_edit_forget(repo: SQLiteRepository) -> None:
    record, previous = repo.remember("preferred_language", "pt-BR", START)
    assert previous is None
    assert record.source == "owner_explicit"
    assert [m.key for m in repo.list_memories()] == ["preferred_language"]

    edited, previous = repo.remember("preferred_language", "en-US", START)
    assert edited.id == record.id
    assert previous == "pt-BR"
    assert repo.get_memory(record.id).value == "en-US"

    forgotten = repo.forget(record.id)
    assert forgotten is not None and forgotten.key == "preferred_language"
    assert repo.list_memories() == []
    assert repo.forget(record.id) is None  # already gone


def test_memories_survive_reopen(db_path: Path) -> None:
    repo = SQLiteRepository.open(db_path)
    record, _ = repo.remember("project", "FIDO Core", START)
    repo.close()
    repo = SQLiteRepository.open(db_path)
    assert repo.get_memory(record.id).value == "FIDO Core"
    repo.close()


def test_model_suggestions_are_not_returned_as_active_memories(repo: SQLiteRepository) -> None:
    # Simulate a future (M2) unapproved suggestion row written directly.
    with repo.transaction():
        repo._conn.execute(
            "INSERT INTO memories VALUES ('m-sugg', 'guess', 'likes jazz', 'model_suggestion', "
            "?, ?)",
            (START.isoformat(), START.isoformat()),
        )
    assert repo.list_memories() == []


def test_transaction_rolls_back_everything_on_error(repo: SQLiteRepository) -> None:
    session = repo.start_session("mock", START)
    with pytest.raises(RuntimeError), repo.transaction():
        repo.add_message(session, Role.USER, "hello", START, simulated=False)
        raise RuntimeError("boom")
    assert repo.count_messages() == 0


def test_sqlite_errors_become_storage_errors(repo: SQLiteRepository) -> None:
    with pytest.raises(StorageError):
        repo.add_message("no-such-session", Role.USER, "hi", START, simulated=False)  # FK


def test_recent_messages_are_bounded_and_ordered(repo: SQLiteRepository) -> None:
    session = repo.start_session("mock", START)
    for i in range(6):
        repo.add_message(session, Role.USER, f"m{i}", START, simulated=False)
    assert [m.content for m in repo.recent_messages(session, 3)] == ["m3", "m4", "m5"]
    assert repo.recent_messages(session, 0) == []


def test_prune_keeps_newest(repo: SQLiteRepository) -> None:
    session = repo.start_session("mock", START)
    for i in range(15):
        repo.add_message(session, Role.USER, f"m{i}", START, simulated=False)
    assert repo.prune_messages(keep=10) == 5
    assert repo.count_messages() == 10
    assert repo.recent_messages(session, 1)[0].content == "m14"


@pytest.mark.parametrize(
    ("key", "value", "code"),
    [
        ("Bad Key", "x", "invalid_memory_key"),
        ("1starts_with_digit", "x", "invalid_memory_key"),
        ("ok", "   ", "empty_memory_value"),
        ("ok", "x" * 501, "memory_value_too_long"),
        ("wifi_password", "hunter2", "sensitive_memory_refused"),
        ("minha_senha", "123", "sensitive_memory_refused"),
        ("note", "my key is sk-abcdefghijklmnopqrstuvwx", "sensitive_memory_refused"),
        ("note", "AKIAABCDEFGHIJKLMNOP", "sensitive_memory_refused"),
        ("note", "4111 1111 1111 1111", "sensitive_memory_refused"),
    ],
)
def test_memory_policy_rejections(key: str, value: str, code: str) -> None:
    with pytest.raises(PolicyViolation) as info:
        validate_memory(key, value)
    assert info.value.code == code


def test_memory_policy_normalizes() -> None:
    assert validate_memory("  Preferred_Language ", "  pt-BR ") == ("preferred_language", "pt-BR")
