"""SQLite repository: sessions, messages, memories, personality state, events, usage.

Design notes for study:
- `isolation_level=None` turns off Python's implicit transactions; we issue
  BEGIN/COMMIT/ROLLBACK ourselves in `transaction()`, so it's obvious what is atomic.
- `transaction()` is re-entrant: only the outermost block commits. That lets the
  orchestrator wrap "save messages + apply event" into ONE atomic unit.
- All SQL is parameterized (`?`). Values never get pasted into SQL strings.
- Any sqlite3.Error is converted to StorageError after rolling back.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fido.core.clock import ensure_utc
from fido.core.contracts import ChatMessage, Frozen, Role
from fido.core.events import Event
from fido.core.interests import Interest, InterestRules, decayed
from fido.core.personality import CoreState, Transition

MIGRATION_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")


class StorageError(Exception):
    """A database operation failed; the surrounding transaction was rolled back."""


class MemoryRecord(Frozen):
    id: str
    key: str
    value: str
    source: Literal["owner_explicit", "model_suggestion"]
    created_at: datetime
    updated_at: datetime


class EventRecord(Frozen):
    event: Event
    processed_at: datetime
    reason: str
    rule_version: str
    before: CoreState | None
    after: CoreState


class MemoryRevision(Frozen):
    id: int
    memory_id: str
    change: Literal["created", "edited", "imported"]
    old_value: str | None
    new_value: str
    changed_at: datetime


MAX_REVISIONS_PER_MEMORY = 20


class UsageRecord(Frozen):
    id: str
    request_id: str
    provider: str
    model: str
    billable: bool
    status: Literal["reserved", "completed", "failed"]
    created_at: datetime
    reserved_micro_usd: int
    input_tokens: int | None
    output_tokens: int | None
    cost_micro_usd: int | None
    cost_basis: Literal["reported_usage", "reservation"] | None
    pricing_ref: str | None


def _iso(value: datetime) -> str:
    return value.isoformat()


def _split_sql(script: str) -> list[str]:
    """Split a migration into complete statements using SQLite's own parser check."""
    statements, buffer = [], ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer.strip())
            buffer = ""
    if buffer.strip() and not all(
        ln.strip().startswith("--") or not ln.strip() for ln in buffer.splitlines()
    ):
        raise StorageError("migration contains an incomplete SQL statement")
    return statements


def available_migrations() -> list[tuple[int, str, str]]:
    folder = resources.files("fido.memory") / "migrations"
    found = []
    for entry in folder.iterdir():
        match = MIGRATION_NAME.match(entry.name)
        if match:
            found.append((int(match.group(1)), match.group(2), entry.read_text("utf-8")))
    return sorted(found)


class SQLiteRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._conn.row_factory = sqlite3.Row
        self._depth = 0

    # ------------------------------------------------------------------ lifecycle

    @classmethod
    def open(cls, path: Path | str) -> SQLiteRepository:
        try:
            if str(path) == ":memory:":
                conn = sqlite3.connect(":memory:", isolation_level=None)
            else:
                db = Path(path).expanduser()
                db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                conn = sqlite3.connect(db, isolation_level=None)
                os.chmod(db, 0o600)  # owner-only read/write
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA secure_delete = ON")  # overwrite deleted content
            conn.execute("PRAGMA busy_timeout = 5000")
        except (sqlite3.Error, OSError) as exc:
            raise StorageError(f"cannot open database at {path}: {exc}") from exc
        repo = cls(conn)
        repo.migrate()
        return repo

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        outermost = self._depth == 0
        try:
            if outermost:
                self._conn.execute("BEGIN")
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            if outermost:
                self._conn.execute("COMMIT")
        except BaseException as exc:
            if outermost and self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            if isinstance(exc, sqlite3.Error):
                raise StorageError(f"database error: {exc}") from exc
            raise

    def migrate(self) -> list[int]:
        """Apply pending migrations, each in its own transaction. Returns versions applied."""
        known = available_migrations()
        applied_now: list[int] = []
        try:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            applied = {r[0] for r in self._conn.execute("SELECT version FROM schema_migrations")}
        except sqlite3.Error as exc:
            raise StorageError(f"cannot read schema version: {exc}") from exc

        newest_known = max((v for v, _, _ in known), default=0)
        if applied and max(applied) > newest_known:
            raise StorageError(
                f"database schema v{max(applied)} is newer than this FIDO (v{newest_known}); "
                "refusing to run to avoid corrupting it"
            )
        for version, name, sql in known:
            if version in applied:
                continue
            with self.transaction():
                for statement in _split_sql(sql):
                    self._conn.execute(statement)
                self._conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) "
                    "VALUES (?, ?, datetime('now'))",
                    (version, name),
                )
            applied_now.append(version)
        return applied_now

    def schema_versions(self) -> list[int]:
        with self.transaction():
            rows = self._conn.execute("SELECT version FROM schema_migrations ORDER BY version")
            return [r[0] for r in rows]

    # ------------------------------------------------------------------ sessions & messages

    def start_session(self, provider: str, now: datetime) -> str:
        session_id = uuid4().hex
        with self.transaction():
            self._conn.execute(
                "INSERT INTO sessions (id, provider, started_at) VALUES (?, ?, ?)",
                (session_id, provider, _iso(now)),
            )
        return session_id

    def end_session(self, session_id: str, now: datetime) -> None:
        with self.transaction():
            self._conn.execute(
                "UPDATE sessions SET ended_at = ? WHERE id = ? AND ended_at IS NULL",
                (_iso(now), session_id),
            )

    def add_message(
        self, session_id: str, role: Role, content: str, now: datetime, *, simulated: bool
    ) -> str:
        message_id = uuid4().hex
        with self.transaction():
            self._conn.execute(
                "INSERT INTO messages (id, session_id, role, content, simulated, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (message_id, session_id, role.value, content, int(simulated), _iso(now)),
            )
        return message_id

    def recent_messages(self, session_id: str, limit: int) -> list[ChatMessage]:
        if limit <= 0:
            return []
        with self.transaction():
            rows = self._conn.execute(
                "SELECT role, content FROM ("
                "  SELECT seq, role, content FROM messages WHERE session_id = ? "
                "  ORDER BY seq DESC LIMIT ?"
                ") ORDER BY seq ASC",
                (session_id, limit),
            ).fetchall()
        return [ChatMessage(role=Role(r["role"]), content=r["content"]) for r in rows]

    def all_messages(self) -> list[dict[str, object]]:
        """Every stored message, oldest first (for full exports only)."""
        with self.transaction():
            rows = self._conn.execute(
                "SELECT session_id, role, content, simulated, created_at FROM messages ORDER BY seq"
            ).fetchall()
        return [
            {
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "simulated": bool(r["simulated"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def count_messages(self) -> int:
        with self.transaction():
            return self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    def prune_messages(self, keep: int) -> int:
        with self.transaction():
            cur = self._conn.execute(
                "DELETE FROM messages WHERE seq NOT IN "
                "(SELECT seq FROM messages ORDER BY seq DESC LIMIT ?)",
                (keep,),
            )
            return cur.rowcount

    # ------------------------------------------------------------------ memories

    @staticmethod
    def _memory(row: sqlite3.Row) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"],
            key=row["key"],
            value=row["value"],
            source=row["source"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def remember(self, key: str, value: str, now: datetime) -> tuple[MemoryRecord, str | None]:
        """Create or edit an owner-approved memory. Returns (record, previous value)."""
        with self.transaction():
            row = self._conn.execute(
                "SELECT id, value FROM memories WHERE key = ?", (key,)
            ).fetchone()
            if row:
                previous = row["value"]
                memory_id = row["id"]
                self._conn.execute(
                    "UPDATE memories SET value = ?, source = 'owner_explicit', updated_at = ? "
                    "WHERE id = ?",
                    (value, _iso(now), memory_id),
                )
                if previous != value:
                    self._add_revision(memory_id, "edited", previous, value, now)
            else:
                previous = None
                memory_id = "m-" + uuid4().hex[:8]
                self._conn.execute(
                    "INSERT INTO memories (id, key, value, source, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'owner_explicit', ?, ?)",
                    (memory_id, key, value, _iso(now), _iso(now)),
                )
                self._add_revision(memory_id, "created", None, value, now)
            record = self._conn.execute(
                "SELECT * FROM memories WHERE id = ?", (memory_id,)
            ).fetchone()
        return self._memory(record), previous

    def list_memories(self, limit: int | None = None) -> list[MemoryRecord]:
        """Active, owner-approved memories, most recently updated first."""
        with self.transaction():
            rows = self._conn.execute(
                "SELECT * FROM memories WHERE source = 'owner_explicit' "
                "ORDER BY updated_at DESC, key ASC LIMIT ?",
                (-1 if limit is None else limit,),
            ).fetchall()
        return [self._memory(r) for r in rows]

    def get_memory(self, memory_id: str) -> MemoryRecord | None:
        with self.transaction():
            row = self._conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return self._memory(row) if row else None

    def _add_revision(
        self, memory_id: str, change: str, old: str | None, new: str, now: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO memory_revisions (memory_id, change, old_value, new_value, changed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (memory_id, change, old, new, _iso(now)),
        )
        # Bounded history: keep only the newest revisions per memory.
        self._conn.execute(
            "DELETE FROM memory_revisions WHERE memory_id = ? AND id NOT IN ("
            "SELECT id FROM memory_revisions WHERE memory_id = ? ORDER BY id DESC LIMIT ?)",
            (memory_id, memory_id, MAX_REVISIONS_PER_MEMORY),
        )

    def memory_history(self, memory_id: str) -> list[MemoryRevision]:
        """Revisions of one memory, oldest first. Empty if the memory doesn't exist."""
        with self.transaction():
            rows = self._conn.execute(
                "SELECT * FROM memory_revisions WHERE memory_id = ? ORDER BY id",
                (memory_id,),
            ).fetchall()
        return [
            MemoryRevision(
                id=r["id"],
                memory_id=r["memory_id"],
                change=r["change"],
                old_value=r["old_value"],
                new_value=r["new_value"],
                changed_at=datetime.fromisoformat(r["changed_at"]),
            )
            for r in rows
        ]

    def forget(self, memory_id: str) -> MemoryRecord | None:
        """Hard-delete a memory and (via ON DELETE CASCADE) its whole edit history.
        Returns the deleted record, or None if absent."""
        with self.transaction():
            row = self._conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if row is None:
                return None
            self._conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        return self._memory(row)

    # ------------------------------------------------------------------ interests

    @staticmethod
    def _interest(row: sqlite3.Row, now: datetime, rules: InterestRules) -> Interest:
        updated = datetime.fromisoformat(row["updated_at"])
        return Interest(
            topic=row["topic"],
            weight=decayed(row["weight"], updated, now, rules),
            updated_at=updated,
            first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
            conversation_sessions=row["conversation_sessions"],
            discoveries=row["discoveries"],
            provenance=row["provenance"],
        )

    def bump_interest(
        self,
        topic: str,
        *,
        increment: float,
        now: datetime,
        rules: InterestRules,
        provenance: str,
        session_id: str | None = None,
        discovery: bool = False,
    ) -> bool:
        """Decay the stored weight to `now`, then add `increment`.

        Conversation bumps (session_id given) count at most once per session.
        Returns False when skipped for that reason.
        """
        with self.transaction():
            row = self._conn.execute("SELECT * FROM interests WHERE topic = ?", (topic,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO interests (topic, weight, updated_at, first_seen_at, "
                    "conversation_sessions, discoveries, last_session_id, provenance) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        topic,
                        increment,
                        _iso(now),
                        _iso(now),
                        0 if discovery else 1,
                        1 if discovery else 0,
                        None if discovery else session_id,
                        provenance,
                    ),
                )
                return True
            if not discovery and session_id is not None and row["last_session_id"] == session_id:
                return False
            weight = decayed(row["weight"], datetime.fromisoformat(row["updated_at"]), now, rules)
            self._conn.execute(
                "UPDATE interests SET weight = ?, updated_at = ?, provenance = ?, "
                "conversation_sessions = conversation_sessions + ?, "
                "discoveries = discoveries + ?, "
                "last_session_id = COALESCE(?, last_session_id) WHERE topic = ?",
                (
                    weight + increment,
                    _iso(now),
                    provenance,
                    0 if discovery else 1,
                    1 if discovery else 0,
                    None if discovery else session_id,
                    topic,
                ),
            )
            return True

    def list_interests(self, now: datetime, rules: InterestRules) -> list[Interest]:
        """All tracked topics with weights decayed to `now`, strongest first."""
        with self.transaction():
            rows = self._conn.execute("SELECT * FROM interests").fetchall()
        items = [self._interest(r, now, rules) for r in rows]
        return sorted(items, key=lambda i: (-i.weight, i.topic))

    def prune_interests(self, now: datetime, rules: InterestRules) -> int:
        """Drop faded topics and keep at most `max_topics`. Returns rows deleted."""
        with self.transaction():
            items = self.list_interests(now, rules)
            doomed = [i.topic for i in items[rules.max_topics :]]
            doomed += [i.topic for i in items[: rules.max_topics] if i.weight < rules.prune_below]
            self._conn.executemany("DELETE FROM interests WHERE topic = ?", [(t,) for t in doomed])
        return len(doomed)

    def forget_interest(self, topic: str) -> bool:
        with self.transaction():
            cur = self._conn.execute("DELETE FROM interests WHERE topic = ?", (topic,))
        return cur.rowcount == 1

    def reset_interests(self) -> int:
        with self.transaction():
            cur = self._conn.execute("DELETE FROM interests")
        return cur.rowcount

    # ------------------------------------------------------------------ state & events

    def load_state(self) -> CoreState | None:
        with self.transaction():
            row = self._conn.execute(
                "SELECT state_json FROM personality_state WHERE id = 1"
            ).fetchone()
        return CoreState.model_validate_json(row["state_json"]) if row else None

    def event_exists(self, event_id: str) -> bool:
        with self.transaction():
            row = self._conn.execute(
                "SELECT 1 FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return row is not None

    def record_transition(self, transition: Transition) -> bool:
        """Insert the event and save the new state atomically. False if duplicate."""
        e = transition.event
        with self.transaction():
            try:
                self._conn.execute(
                    "INSERT INTO events (event_id, type, source, occurred_at, processed_at, "
                    "payload_json, reason, rule_version, before_json, after_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        e.event_id,
                        e.type.value,
                        e.source.value,
                        _iso(e.occurred_at),
                        _iso(transition.processed_at),
                        json.dumps(e.payload, sort_keys=True),
                        transition.reason,
                        transition.rule_version,
                        transition.before.model_dump_json() if transition.before else None,
                        transition.after.model_dump_json(),
                    ),
                )
            except sqlite3.IntegrityError:
                return False  # same event_id already applied
            self._conn.execute(
                "INSERT INTO personality_state (id, state_json, rule_version, updated_at) "
                "VALUES (1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "state_json = excluded.state_json, rule_version = excluded.rule_version, "
                "updated_at = excluded.updated_at",
                (
                    transition.after.model_dump_json(),
                    transition.rule_version,
                    _iso(transition.processed_at),
                ),
            )
        return True

    def recent_events(self, limit: int = 10) -> list[EventRecord]:
        """Most recent applied events, newest first."""
        with self.transaction():
            rows = self._conn.execute(
                "SELECT * FROM events ORDER BY rowid DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            EventRecord(
                event=Event(
                    event_id=r["event_id"],
                    type=r["type"],
                    source=r["source"],
                    occurred_at=datetime.fromisoformat(r["occurred_at"]),
                    payload=json.loads(r["payload_json"]),
                ),
                processed_at=datetime.fromisoformat(r["processed_at"]),
                reason=r["reason"],
                rule_version=r["rule_version"],
                before=CoreState.model_validate_json(r["before_json"])
                if r["before_json"]
                else None,
                after=CoreState.model_validate_json(r["after_json"]),
            )
            for r in rows
        ]

    def count_events(self) -> int:
        with self.transaction():
            return self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # ------------------------------------------------------------------ usage accounting

    @staticmethod
    def _usage(row: sqlite3.Row) -> UsageRecord:
        return UsageRecord(
            id=row["id"],
            request_id=row["request_id"],
            provider=row["provider"],
            model=row["model"],
            billable=bool(row["billable"]),
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
            reserved_micro_usd=row["reserved_micro_usd"],
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cost_micro_usd=row["cost_micro_usd"],
            cost_basis=row["cost_basis"],
            pricing_ref=row["pricing_ref"],
        )

    def reserve_usage(
        self,
        *,
        request_id: str,
        session_id: str | None,
        provider: str,
        model: str,
        billable: bool,
        est_input_tokens: int,
        reserved_output_tokens: int,
        reserved_micro_usd: int,
        pricing_ref: str | None,
        now: datetime,
    ) -> str:
        usage_id = "u-" + uuid4().hex[:12]
        with self.transaction():
            self._conn.execute(
                "INSERT INTO usage_records (id, request_id, session_id, provider, model, "
                "billable, status, created_at, est_input_tokens, reserved_output_tokens, "
                "reserved_micro_usd, pricing_ref) "
                "VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?)",
                (
                    usage_id,
                    request_id,
                    session_id,
                    provider,
                    model,
                    int(billable),
                    _usage_ts(now),
                    est_input_tokens,
                    reserved_output_tokens,
                    reserved_micro_usd,
                    pricing_ref,
                ),
            )
        return usage_id

    def finalize_usage(
        self,
        usage_id: str,
        *,
        status: Literal["completed", "failed"],
        input_tokens: int | None,
        output_tokens: int | None,
        cost_micro_usd: int,
        cost_basis: Literal["reported_usage", "reservation"],
        now: datetime,
    ) -> None:
        with self.transaction():
            cur = self._conn.execute(
                "UPDATE usage_records SET status = ?, completed_at = ?, input_tokens = ?, "
                "output_tokens = ?, cost_micro_usd = ?, cost_basis = ? "
                "WHERE id = ? AND status = 'reserved'",
                (
                    status,
                    _usage_ts(now),
                    input_tokens,
                    output_tokens,
                    cost_micro_usd,
                    cost_basis,
                    usage_id,
                ),
            )
            if cur.rowcount != 1:
                raise StorageError(f"usage record {usage_id} is not an open reservation")

    def usage_totals(self, since: datetime) -> tuple[int, int]:
        """(µUSD spent or still reserved, number of calls) since `since` (inclusive).

        Open reservations count at their reserved amount: a crash mid-call must not
        make money disappear from the books.
        """
        with self.transaction():
            row = self._conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN status = 'reserved' THEN reserved_micro_usd "
                "ELSE cost_micro_usd END), 0), COUNT(*) FROM usage_records WHERE created_at >= ?",
                (_usage_ts(since),),
            ).fetchone()
        return int(row[0]), int(row[1])

    def recent_usage(self, limit: int = 10) -> list[UsageRecord]:
        with self.transaction():
            rows = self._conn.execute(
                "SELECT * FROM usage_records ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._usage(r) for r in rows]


def _usage_ts(value: datetime) -> str:
    """Fixed-width UTC timestamp so string comparison == time comparison."""
    return ensure_utc(value).isoformat(timespec="microseconds")
