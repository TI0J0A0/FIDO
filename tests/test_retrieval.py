from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fido.cli import CommandLoop
from fido.config import FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.core.text import tokenize
from fido.memory.repository import MemoryRecord
from fido.memory.retrieval import select_memories
from tests.test_agent import RecordingProvider

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def mem(key: str, value: str, age_days: int = 0) -> MemoryRecord:
    when = T0 - timedelta(days=age_days)
    return MemoryRecord(
        id=f"m-{key[:8]}",
        key=key,
        value=value,
        source="owner_explicit",
        created_at=when,
        updated_at=when,
    )


def test_tokenize_folds_case_accents_plurals_and_stopwords() -> None:
    assert tokenize("Minhas MEMÓRIAS sobre robôs") == {"memoria", "robo"}
    assert tokenize("Tell me about the robots") == {"robot"}
    assert tokenize("o que é isso?") == set()


def test_small_sets_send_everything_relevant_first() -> None:
    memories = [mem("coffee", "black, no sugar"), mem("project", "pocket robot Zebra-42", 5)]
    picks = select_memories(memories, "how is the robot going?", limit=20)
    assert [p.memory.key for p in picks] == ["project", "coffee"]
    assert picks[0].reason == "matched: robot"
    assert picks[1].reason == "recent"


def test_old_relevant_memory_beats_recent_noise_when_over_limit() -> None:
    noise = [mem(f"note_{i}", f"random fact number {i}", age_days=i) for i in range(30)]
    old = mem("dog", "Rex is a golden retriever", age_days=400)
    picks = select_memories([*noise, old], "como está o Rex?", limit=5)
    keys = [p.memory.key for p in picks]
    assert keys[0] == "dog" and len(keys) == 5
    assert keys[1:] == ["note_0", "note_1", "note_2", "note_3"]  # recency fills the rest


def test_rare_words_outweigh_common_ones() -> None:
    memories = [
        mem("a", "project alpha uses python"),
        mem("b", "project beta uses python"),
        mem("c", "project gamma uses rust"),
    ]
    picks = select_memories(memories, "rust project", limit=1)
    assert picks[0].memory.key == "c"  # "rust" is rare (1/3), "project" is everywhere


def test_pinned_keys_always_included() -> None:
    noise = [mem(f"n{i}", f"robot fact {i}") for i in range(10)]
    lang = mem("preferred_language", "pt-BR", age_days=999)
    picks = select_memories([*noise, lang], "robot", limit=3)
    assert picks[0].memory.key == "preferred_language" and picks[0].reason == "pinned"
    assert len(picks) == 3


def test_history_keeps_follow_up_on_topic() -> None:
    memories = [mem(f"n{i}", f"unrelated thing {i}") for i in range(10)]
    memories.append(mem("trip", "Lisbon trip in March", age_days=90))
    no_history = select_memories(memories, "and when do I leave?", limit=3)
    with_history = select_memories(
        memories, "and when do I leave?", history=["I'm planning the Lisbon trip"], limit=3
    )
    assert "trip" not in [p.memory.key for p in no_history]
    assert with_history[0].memory.key == "trip"
    assert with_history[0].score < 1.0 * 3  # history counts at half weight


def test_zero_limit_and_empty() -> None:
    assert select_memories([mem("a", "b")], "a", limit=0) == []
    assert select_memories([], "anything") == []


def _many_memories_core(config: FidoConfig, clock: FixedClock) -> FidoCore:
    core = FidoCore.create(config, clock=clock, provider=RecordingProvider())
    core.remember("dog", "Rex is a golden retriever")
    for i in range(25):
        clock.advance(minutes=1)
        core.remember(f"note_{i}", f"random fact number {i}")
    return core


def test_relevant_old_memory_reaches_provider_after_restart(db_path, clock: FixedClock) -> None:  # type: ignore[no-untyped-def]
    config = load_config(env={}, db_path=db_path, log_path=None)
    _many_memories_core(config, clock).close()

    provider = RecordingProvider()
    core = FidoCore.create(config, clock=clock, provider=provider)
    try:
        assert core.handle_user_input("What breed is Rex?").ok
        sent = [m.key for m in provider.requests[-1].context.memories]
        assert sent[0] == "dog"
        assert len(sent) == config.memory_context_limit == 20
    finally:
        core.close()


def test_context_command_explains_selection(config: FidoConfig, clock: FixedClock) -> None:
    core = _many_memories_core(config, clock)
    try:
        out: list[str] = []
        CommandLoop(core, out=out.append).handle("/context tell me about Rex")
        assert out[0] == "20 of 26 memories would be sent (limit 20):"
        assert "dog = Rex is a golden retriever" in out[1] and "matched: rex" in out[1]
        assert out[-1].startswith("  (6 left out")
    finally:
        core.close()
