from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from fido.core.clock import FixedClock
from fido.core.contracts import Expression, OperationalState
from fido.core.events import Event, EventSource, EventType, new_event
from fido.core.personality import (
    CoreState,
    InvalidEventError,
    PersonalityEngine,
    PersonalityRules,
    PersonalityValues,
    Telemetry,
    apply_effect,
    derive_visual_state,
    initial_state,
    recover,
)
from fido.memory.repository import SQLiteRepository
from tests.conftest import START

BASELINE = PersonalityValues(mood=65, energy=75, curiosity=80, familiarity=0)
RULES = PersonalityRules()


def make_engine(repo: SQLiteRepository, clock: FixedClock) -> PersonalityEngine:
    engine = PersonalityEngine(repo, clock, BASELINE, RULES)
    engine.ensure_initialized()
    return engine


def convo(clock: FixedClock, event_id: str | None = None) -> Event:
    return new_event(
        EventType.CONVERSATION_COMPLETED,
        EventSource.SYSTEM,
        clock.now(),
        {"session_id": "s1"},
        event_id=event_id,
    )


# ---------------------------------------------------------------- pure reducer


def test_values_are_clamped_to_bounds() -> None:
    state = CoreState(
        values=PersonalityValues(mood=99.5, energy=0.5, curiosity=98, familiarity=100),
        last_recovery_at=START,
    )
    rules = PersonalityRules(
        conversation_mood_delta=5, conversation_energy_delta=-5, discovery_curiosity_delta=20
    )
    event = new_event(
        EventType.CONVERSATION_COMPLETED, EventSource.SYSTEM, START, {"session_id": "s"}
    )
    after, _ = apply_effect(state, event, rules, START)
    assert after.values.mood == 100
    assert after.values.energy == 0
    assert after.values.familiarity == 100

    discovery = new_event(
        EventType.INTEREST_DISCOVERY,
        EventSource.SIMULATION,
        START,
        {"topic": "AI", "provenance": "test"},
    )
    after, _ = apply_effect(state, discovery, rules, START)
    assert after.values.curiosity == 100


def test_values_out_of_range_are_rejected_by_the_model() -> None:
    with pytest.raises(ValidationError):
        PersonalityValues(mood=101, energy=50, curiosity=50, familiarity=0)


def test_event_payload_is_validated_per_type() -> None:
    with pytest.raises(ValidationError):
        new_event(
            EventType.DEVICE_BATTERY_UPDATED, EventSource.SIMULATION, START, {"level_percent": 150}
        )
    with pytest.raises(ValidationError):
        new_event(
            EventType.DEVICE_BATTERY_UPDATED,
            EventSource.SIMULATION,
            START,
            {"level_percent": 50, "voltage": 3.7},
        )  # unknown field


def test_naive_timestamps_are_rejected() -> None:
    with pytest.raises(ValidationError):
        new_event(EventType.TIME_TICK, EventSource.SYSTEM, START.replace(tzinfo=None))


def test_recovery_is_reproducible_and_composable() -> None:
    tired = CoreState(
        values=PersonalityValues(mood=40, energy=20, curiosity=95, familiarity=7),
        last_recovery_at=START,
    )
    later = START + timedelta(hours=3)  # exactly one half-life
    once, note = recover(tired, BASELINE, later, RULES)
    again, _ = recover(tired, BASELINE, later, RULES)
    assert once == again  # deterministic
    assert once.values.mood == pytest.approx(52.5)  # halfway from 40 to 65
    assert once.values.energy == pytest.approx(47.5)
    assert once.values.curiosity == pytest.approx(87.5)
    assert once.values.familiarity == 7  # familiarity never decays
    assert "recovered toward baseline" in note

    step1, _ = recover(tired, BASELINE, START + timedelta(hours=1), RULES)
    step2, _ = recover(step1, BASELINE, later, RULES)
    assert step2.values.mood == pytest.approx(once.values.mood)
    assert step2.values.energy == pytest.approx(once.values.energy)


def test_recovery_never_overshoots_baseline() -> None:
    low = CoreState(
        values=PersonalityValues(mood=10, energy=10, curiosity=10, familiarity=0),
        last_recovery_at=START,
    )
    far, _ = recover(low, BASELINE, START + timedelta(days=365), RULES)
    assert far.values.mood <= BASELINE.mood
    assert far.values.energy <= BASELINE.energy


def test_recovery_ignores_small_backwards_clock_and_reanchors_big_ones() -> None:
    state = initial_state(PersonalityValues(mood=40, energy=40, curiosity=40, familiarity=0), START)
    same, note = recover(state, BASELINE, START - timedelta(minutes=10), RULES)
    assert same == state and note == ""

    rewound, note = recover(state, BASELINE, START - timedelta(days=2), RULES)
    assert rewound.values == state.values  # no recovery credited
    assert rewound.last_recovery_at == START - timedelta(days=2)
    assert "clock moved backwards" in note


def test_battery_event_does_not_touch_personality_and_marks_simulation() -> None:
    state = initial_state(BASELINE, START)
    event = new_event(
        EventType.DEVICE_BATTERY_UPDATED, EventSource.SIMULATION, START, {"level_percent": 10}
    )
    after, reason = apply_effect(state, event, RULES, START)
    assert after.values == state.values
    assert after.telemetry.battery_percent == 10
    assert after.telemetry.simulated is True
    assert "simulated" in reason


def test_charging_does_not_assume_full_battery() -> None:
    state = initial_state(BASELINE, START)
    event = new_event(EventType.DEVICE_CHARGING_STARTED, EventSource.SIMULATION, START)
    after, _ = apply_effect(state, event, RULES, START)
    assert after.telemetry.charging is True
    assert after.telemetry.battery_percent is None


def test_default_telemetry_is_unknown() -> None:
    state = initial_state(BASELINE, START)
    assert state.telemetry == Telemetry()
    assert state.telemetry.battery_percent is None
    assert state.telemetry.charging is None


@pytest.mark.parametrize(
    ("telemetry", "resting", "expected_op", "expected_expr"),
    [
        (Telemetry(), False, OperationalState.IDLE, Expression.NEUTRAL),
        (Telemetry(battery_percent=10), False, OperationalState.LOW_BATTERY, Expression.TIRED),
        (
            Telemetry(battery_percent=10, charging=True),
            False,
            OperationalState.CHARGING,
            Expression.HAPPY,
        ),
        (Telemetry(battery_percent=90), True, OperationalState.RESTING, Expression.CALM),
        (Telemetry(battery_percent=None), True, OperationalState.RESTING, Expression.CALM),
    ],
)
def test_visual_state_priority(
    telemetry: Telemetry, resting: bool, expected_op: OperationalState, expected_expr: Expression
) -> None:
    state = CoreState(values=BASELINE, telemetry=telemetry, resting=resting, last_recovery_at=START)
    visual = derive_visual_state(state, RULES)
    assert visual.operational_state is expected_op
    assert visual.expression is expected_expr


def test_low_simulated_energy_never_creates_low_battery_state() -> None:
    exhausted = CoreState(
        values=PersonalityValues(mood=10, energy=1, curiosity=10, familiarity=0),
        last_recovery_at=START,
    )
    visual = derive_visual_state(exhausted, RULES)
    assert visual.operational_state is OperationalState.IDLE
    assert visual.expression is Expression.TIRED
    assert exhausted.telemetry.battery_percent is None


# ---------------------------------------------------------------- engine + storage


def test_same_event_twice_changes_state_only_once(
    repo: SQLiteRepository, clock: FixedClock
) -> None:
    engine = make_engine(repo, clock)
    event = convo(clock, event_id="evt-1")
    first = engine.process(event)
    second = engine.process(event)
    assert first.applied and not second.applied
    assert second.reason == "duplicate event ignored"
    assert engine.current().values.familiarity == 1
    assert repo.count_events() == 2  # core.initialized + evt-1


def test_familiarity_cooldown(repo: SQLiteRepository, clock: FixedClock) -> None:
    engine = make_engine(repo, clock)
    engine.process(convo(clock))
    clock.advance(minutes=1)
    outcome = engine.process(convo(clock))
    assert "cooldown" in outcome.reason
    assert engine.current().values.familiarity == 1
    clock.advance(minutes=10)
    engine.process(convo(clock))
    assert engine.current().values.familiarity == 2


def test_recovery_is_not_double_counted_after_restart(db_path, clock: FixedClock) -> None:
    repo = SQLiteRepository.open(db_path)
    engine = make_engine(repo, clock)
    for _ in range(10):  # tire FIDO out a bit
        engine.process(convo(clock))
    clock.advance(hours=2)
    engine.process(new_event(EventType.TIME_TICK, EventSource.SYSTEM, clock.now()))
    energy_after_tick = engine.current().values.energy
    repo.close()

    # "Reboot": new repository + engine on the same file, at the same instant.
    repo2 = SQLiteRepository.open(db_path)
    engine2 = PersonalityEngine(repo2, clock, BASELINE, RULES)
    assert engine2.preview().values.energy == pytest.approx(energy_after_tick)
    engine2.process(new_event(EventType.TIME_TICK, EventSource.SYSTEM, clock.now()))
    assert engine2.current().values.energy == pytest.approx(energy_after_tick)
    repo2.close()


def test_future_events_are_rejected(repo: SQLiteRepository, clock: FixedClock) -> None:
    engine = make_engine(repo, clock)
    future = new_event(EventType.TIME_TICK, EventSource.SYSTEM, clock.now() + timedelta(hours=1))
    with pytest.raises(InvalidEventError):
        engine.process(future)


def test_transition_records_provenance(repo: SQLiteRepository, clock: FixedClock) -> None:
    engine = make_engine(repo, clock)
    engine.process(convo(clock, event_id="evt-x"))
    latest = repo.recent_events(1)[0]
    assert latest.event.event_id == "evt-x"
    assert latest.event.source is EventSource.SYSTEM
    assert latest.rule_version == RULES.rule_version
    assert latest.before is not None
    assert latest.before.values.familiarity == 0
    assert latest.after.values.familiarity == 1
    assert "familiarity +1" in latest.reason
