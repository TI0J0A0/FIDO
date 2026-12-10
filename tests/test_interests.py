from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from fido.cli import CommandLoop
from fido.config import FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.core.events import EventSource, EventType, new_event
from fido.core.interests import InterestRules, conversation_topics, decayed, normalize_topic
from fido.core.prompting import PROMPT_VERSION
from tests.test_agent import BrokenProvider, RecordingProvider

RULES = InterestRules()


def new_session(config: FidoConfig, clock: FixedClock, provider: object | None = None) -> FidoCore:
    return FidoCore.create(config, clock=clock, provider=provider or RecordingProvider())  # type: ignore[arg-type]


def chat_in_new_session(config: FidoConfig, clock: FixedClock, *texts: str) -> None:
    core = new_session(config, clock)
    try:
        for text in texts:
            assert core.handle_user_input(text).ok
    finally:
        core.close()


# ---------------------------------------------------------------------- pure rules


def test_conversation_topics_skip_short_words_digits_and_stopwords() -> None:
    topics = conversation_topics("Meu telefone é 5551234 e adoro robôs e astronomia, ok?", RULES)
    assert topics == {"telefone", "robo", "astronomia"}  # "adoro" is a verb, not a topic
    assert conversation_topics("pin a1b2c3d4 now", RULES) == set()


def test_normalize_topic_keeps_phrase_order() -> None:
    assert normalize_topic("Quantum Computing") == "quantum computing"
    assert normalize_topic("Robôs da NASA") == "robos nasa"
    assert normalize_topic("Volcanoes") == "volcanoe"  # one word: same as conversation
    assert normalize_topic("James Webb") == "james webb"  # names are not "de-pluralized"


def test_decay_halves_per_half_life_and_never_inflates() -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    assert decayed(4.0, t0, t0 + timedelta(days=14), RULES) == pytest.approx(2.0)
    assert decayed(4.0, t0, t0 + timedelta(days=28), RULES) == pytest.approx(1.0)
    assert decayed(4.0, t0, t0 - timedelta(days=3), RULES) == 4.0


# ---------------------------------------------------------------------- learning


def test_word_counts_once_per_session_and_promotes_across_sessions(
    config: FidoConfig, clock: FixedClock
) -> None:
    chat_in_new_session(config, clock, "astronomy is cool", "more astronomy please")
    core = new_session(config, clock)
    try:
        [astro] = [i for i in core.interests() if i.topic == "astronomy"]
        assert astro.weight == pytest.approx(1.0) and astro.conversation_sessions == 1
        assert core.active_interests() == []
    finally:
        core.close()

    chat_in_new_session(config, clock, "astronomy again")
    chat_in_new_session(config, clock, "astronomy tonight")

    provider = RecordingProvider()
    core = new_session(config, clock, provider)
    try:
        [astro] = [i for i in core.interests() if i.topic == "astronomy"]
        assert astro.conversation_sessions == 3 and astro.is_interest(RULES)
        assert core.handle_user_input("hello").ok
        sent = provider.requests[-1].context.interests
        assert [i.topic for i in sent] == ["astronomy"]
        assert "tonight" not in [i.topic for i in sent]  # emerging topics stay local
    finally:
        core.close()


def test_discovery_is_strong_idempotent_and_has_provenance(core: FidoCore) -> None:
    event = new_event(
        EventType.INTEREST_DISCOVERY,
        EventSource.SIMULATION,
        core.clock.now(),
        {"topic": "Quantum Computing", "provenance": "article from nature.com"},
    )
    assert core.submit_event(event).applied
    assert not core.submit_event(event).applied  # same event_id: no double bump
    [topic] = core.interests()
    assert topic.topic == "quantum computing" and topic.weight == pytest.approx(2.0)
    assert topic.discoveries == 1 and topic.provenance == "discovery: article from nature.com"

    core.handle_user_input("tell me about quantum stuff")  # one conversation mention
    assert not core.interests()[0].is_interest(RULES)  # "quantum" alone is its own topic


def test_interest_fades_from_context_then_is_pruned(config: FidoConfig, clock: FixedClock) -> None:
    for _ in range(3):
        chat_in_new_session(config, clock, "gardening")
    core = new_session(config, clock)
    try:
        assert [i.topic for i in core.active_interests()] == ["gardening"]
        clock.advance(days=20)  # 3 * 0.5^(20/14) ≈ 1.11 < 2.5
        assert core.active_interests() == []
        assert core.interests()[0].topic == "gardening"  # still tracked, just weaker
        clock.advance(days=70)  # ≈ 0.04 < prune_below
        core.repo.prune_interests(clock.now(), RULES)
        assert core.interests() == []
    finally:
        core.close()


def test_topic_count_is_capped(config: FidoConfig, clock: FixedClock) -> None:
    core = new_session(config, clock)
    try:
        core.interest_rules = RULES.model_copy(update={"max_topics": 5})
        words = " ".join(f"topic{chr(97 + i)}word" for i in range(12))
        assert core.handle_user_input(words).ok
        assert len(core.interests()) == 5
    finally:
        core.close()


def test_learning_can_be_turned_off(tmp_path: Path, clock: FixedClock) -> None:
    config = load_config(
        env={"FIDO_INTEREST_LEARNING": "off"}, db_path=tmp_path / "f.db", log_path=None
    )
    assert config.interest_learning is False
    chat_in_new_session(config, clock, "astronomy astronomy astronomy")
    core = new_session(config, clock)
    try:
        assert core.interests() == []
        core.simulate_discovery("birds")  # explicit discoveries still count
        assert [i.topic for i in core.interests()] == ["bird"]
    finally:
        core.close()


def test_failed_turn_learns_nothing(config: FidoConfig, clock: FixedClock) -> None:
    core = new_session(config, clock, BrokenProvider("raise"))
    try:
        assert not core.handle_user_input("astronomy").ok
        assert core.interests() == []
    finally:
        core.close()


# ---------------------------------------------------------------------- owner controls


def test_cli_list_forget_and_confirmed_reset(core: FidoCore) -> None:
    out: list[str] = []
    loop = CommandLoop(core, out=out.append)
    loop.handle("/interests")
    assert out == ["No topics yet (learning from conversation: on)."]

    core.simulate_discovery("volcanoes")
    core.handle_user_input("volcanoes and chess")
    out.clear()
    loop.handle("/interests")
    assert out[1].lstrip().startswith("volcanoe ") and "1 discovery(ies)" in out[1]
    assert out[2].startswith("Emerging (not sent to the model): chess 1.0")

    out.clear()
    loop.handle("/interests forget chess")
    assert out == ["Forgot topic 'chess'."]

    out.clear()
    loop.handle("/interests reset")
    assert "Type: /interests reset yes" in out[0] and len(core.interests()) == 1
    loop.handle("/interests reset yes")
    assert out[-1] == "Dropped 1 topics. Curiosity starts fresh." and core.interests() == []


def test_export_includes_interests_and_prompt_mentions_them(core: FidoCore) -> None:
    core.simulate_discovery("tides")
    path, counts = core.export()
    assert counts["interests"] == 1 and '"topic": "tide"' in path.read_text("utf-8")
    assert PROMPT_VERSION == "system-prompt/2"
    assert "context.interests" in core._system_instructions
