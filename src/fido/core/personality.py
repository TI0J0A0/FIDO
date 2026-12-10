"""Event-driven simulated personality.

Three kinds of state are kept apart on purpose:

1. Identity/traits  -> config/identity.json (stable, owner-edited). Not in this module.
2. Simulated values -> PersonalityValues (mood, energy, curiosity, familiarity).
3. Operational facts -> Telemetry + `resting` (battery, charging). Never invented.

How it works, in one sentence: an Event goes into a *pure* reducer function
(`apply_effect`), after time-based recovery (`recover`), producing a new CoreState
and a human-readable reason; the engine persists both atomically.

These numbers are a game-like simulation, not a model of real emotions.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import Field

from fido.core.clock import Clock
from fido.core.contracts import Expression, Frozen, OperationalState
from fido.core.events import (
    BatteryPayload,
    Event,
    EventSource,
    EventType,
    InterestPayload,
    new_event,
)

RULE_VERSION = "personality-rules/2"

# Familiarity is deliberately NOT here: it never decays, so absence is never punished.
RECOVERING_FIELDS = ("mood", "energy", "curiosity")

# A clock jump backwards larger than this re-anchors recovery instead of freezing it.
CLOCK_REWIND_TOLERANCE = timedelta(hours=1)
# Events claiming to happen further in the future than this are rejected.
MAX_FUTURE_SKEW = timedelta(minutes=5)


class InvalidEventError(ValueError):
    pass


class PersonalityValues(Frozen):
    mood: float = Field(ge=0, le=100)
    energy: float = Field(ge=0, le=100)
    curiosity: float = Field(ge=0, le=100)
    familiarity: float = Field(ge=0, le=100)


class Telemetry(Frozen):
    """Operational facts. Defaults are *unknown*, not optimistic guesses."""

    battery_percent: int | None = Field(default=None, ge=0, le=100)
    charging: bool | None = None
    simulated: bool = False  # True when the latest telemetry came from /simulate
    updated_at: datetime | None = None


class CoreState(Frozen):
    values: PersonalityValues
    telemetry: Telemetry = Field(default_factory=Telemetry)
    resting: bool = False
    last_recovery_at: datetime
    last_familiarity_at: datetime | None = None
    last_petted_at: datetime | None = None


class PersonalityRules(Frozen):
    """Tunable rule parameters. Bump `rule_version` when changing behavior."""

    rule_version: str = RULE_VERSION
    recovery_half_life_minutes: float = Field(default=180.0, gt=0)
    familiarity_increment: float = Field(default=1.0, ge=0, le=10)
    familiarity_cooldown_minutes: float = Field(default=10.0, ge=0)
    conversation_mood_delta: float = Field(default=2.0, ge=-10, le=10)
    conversation_energy_delta: float = Field(default=-1.0, ge=-10, le=10)
    discovery_curiosity_delta: float = Field(default=5.0, ge=0, le=20)
    pet_mood_delta: float = Field(default=3.0, ge=0, le=10)
    pet_familiarity_increment: float = Field(default=0.5, ge=0, le=10)
    pet_cooldown_minutes: float = Field(default=10.0, ge=0)
    low_battery_threshold: int = Field(default=20, ge=1, le=99)
    happy_mood_threshold: float = 75.0
    curious_threshold: float = 85.0
    tired_energy_threshold: float = 30.0


class VisualState(Frozen):
    """Display-agnostic hint for a client (terminal now, AMOLED screen later)."""

    operational_state: OperationalState
    expression: Expression


# --------------------------------------------------------------------------- pure rules


def clamp(value: float) -> float:
    return max(0.0, min(100.0, value))


def initial_state(baseline: PersonalityValues, now: datetime) -> CoreState:
    return CoreState(values=baseline, last_recovery_at=now)


def _with_values(state: CoreState, **changes: float) -> CoreState:
    values = state.values.model_copy(update={k: clamp(v) for k, v in changes.items()})
    return state.model_copy(update={"values": values})


def _format_duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def recover(
    state: CoreState, baseline: PersonalityValues, now: datetime, rules: PersonalityRules
) -> tuple[CoreState, str]:
    """Move transient values toward baseline based on elapsed time.

    Uses exponential decay (half-life). Two properties make it safe:
    - It is composable: recovering 1h then 1h equals recovering 2h at once, so
      restarts cannot double-count (the anchor `last_recovery_at` is persisted).
    - It never overshoots the baseline, so no amount of elapsed time can *inflate*
      a value beyond where it would naturally rest.
    """
    elapsed = now - state.last_recovery_at
    if elapsed <= timedelta(0):
        if -elapsed > CLOCK_REWIND_TOLERANCE:
            return (
                state.model_copy(update={"last_recovery_at": now}),
                "clock moved backwards; recovery re-anchored without changing values",
            )
        return state, ""

    factor = 0.5 ** (elapsed.total_seconds() / (rules.recovery_half_life_minutes * 60))
    updates = {}
    for name in RECOVERING_FIELDS:
        current = getattr(state.values, name)
        base = getattr(baseline, name)
        updates[name] = base + (current - base) * factor
    recovered = _with_values(state, **updates).model_copy(update={"last_recovery_at": now})

    moved = any(
        abs(getattr(recovered.values, n) - getattr(state.values, n)) >= 0.05
        for n in RECOVERING_FIELDS
    )
    note = f"recovered toward baseline over {_format_duration(elapsed)}" if moved else ""
    return recovered, note


def apply_effect(
    state: CoreState, event: Event, rules: PersonalityRules, now: datetime
) -> tuple[CoreState, str]:
    """The reducer: (state, event) -> (new state, reason). Pure and deterministic."""
    v = state.values
    simulated = event.source is EventSource.SIMULATION

    match event.type:
        case EventType.CORE_INITIALIZED:
            return state, "FIDO Core initialized with baseline values"

        case EventType.CONVERSATION_COMPLETED:
            cooldown = timedelta(minutes=rules.familiarity_cooldown_minutes)
            can_bump = state.last_familiarity_at is None or (
                now - state.last_familiarity_at >= cooldown
            )
            # Mood and familiarity share a cooldown so rapid-fire messages cannot
            # cause dramatic swings; energy cost applies to every turn (and recovers).
            new = _with_values(
                state,
                mood=v.mood + (rules.conversation_mood_delta if can_bump else 0.0),
                energy=v.energy + rules.conversation_energy_delta,
                familiarity=v.familiarity + (rules.familiarity_increment if can_bump else 0.0),
            ).model_copy(update={"resting": False})
            if can_bump:
                new = new.model_copy(update={"last_familiarity_at": now})
                social = (
                    f"mood {rules.conversation_mood_delta:+g}, "
                    f"familiarity {rules.familiarity_increment:+g}"
                )
            else:
                social = "mood/familiarity unchanged (cooldown)"
            return new, (
                f"conversation completed: energy {rules.conversation_energy_delta:+g}, {social}"
            )

        case EventType.INTEREST_DISCOVERY:
            p = event.typed_payload()
            assert isinstance(p, InterestPayload)
            new = _with_values(state, curiosity=v.curiosity + rules.discovery_curiosity_delta)
            return new, (
                f"discovery '{p.topic}' (provenance: {p.provenance}): "
                f"curiosity {rules.discovery_curiosity_delta:+g}"
            )

        case EventType.DEVICE_BATTERY_UPDATED:
            p = event.typed_payload()
            assert isinstance(p, BatteryPayload)
            telemetry = state.telemetry.model_copy(
                update={
                    "battery_percent": p.level_percent,
                    "simulated": simulated,
                    "updated_at": now,
                }
            )
            level = "unknown" if p.level_percent is None else f"{p.level_percent}%"
            label = " (simulated)" if simulated else ""
            return state.model_copy(update={"telemetry": telemetry}), (
                f"battery telemetry -> {level}{label}; personality values untouched"
            )

        case EventType.DEVICE_CHARGING_STARTED | EventType.DEVICE_CHARGING_STOPPED:
            charging = event.type is EventType.DEVICE_CHARGING_STARTED
            telemetry = state.telemetry.model_copy(
                update={"charging": charging, "simulated": simulated, "updated_at": now}
            )
            what = "started; battery level not assumed" if charging else "stopped"
            label = " (simulated)" if simulated else ""
            return state.model_copy(update={"telemetry": telemetry}), f"charging {what}{label}"

        case EventType.DEVICE_IDLE:
            return state.model_copy(update={"resting": True}), "idle: resting, no live AI session"

        case EventType.DEVICE_WOKE:
            return state.model_copy(update={"resting": False}), "woke up: no longer resting"

        case EventType.DEVICE_PETTED:
            woke = state.model_copy(update={"resting": False})
            if state.last_petted_at is not None and now - state.last_petted_at < timedelta(
                minutes=rules.pet_cooldown_minutes
            ):
                return woke, "petted: values unchanged (cooldown)"
            new = _with_values(
                woke,
                mood=v.mood + rules.pet_mood_delta,
                familiarity=v.familiarity + rules.pet_familiarity_increment,
            ).model_copy(update={"last_petted_at": now})
            return new, (
                f"petted: mood {rules.pet_mood_delta:+g}, "
                f"familiarity {rules.pet_familiarity_increment:+g}"
            )

        case EventType.TIME_TICK:
            return state, "time tick"

    raise InvalidEventError(f"no rule for event type {event.type!r}")  # pragma: no cover


def derive_visual_state(state: CoreState, rules: PersonalityRules) -> VisualState:
    """Operational facts first; cosmetic expression second."""
    t = state.telemetry
    low = t.battery_percent is not None and t.battery_percent <= rules.low_battery_threshold

    if t.charging:
        op = OperationalState.CHARGING
    elif low:
        op = OperationalState.LOW_BATTERY
    elif state.resting:
        op = OperationalState.RESTING
    else:
        op = OperationalState.IDLE

    v = state.values
    if op is OperationalState.CHARGING:
        expr = Expression.HAPPY
    elif op is OperationalState.LOW_BATTERY:
        expr = Expression.TIRED  # grounded in telemetry, not in simulated energy
    elif op is OperationalState.RESTING:
        expr = Expression.CALM
    elif v.energy < rules.tired_energy_threshold:
        expr = Expression.TIRED
    elif v.curiosity >= rules.curious_threshold:
        expr = Expression.CURIOUS
    elif v.mood >= rules.happy_mood_threshold:
        expr = Expression.HAPPY
    else:
        expr = Expression.NEUTRAL
    return VisualState(operational_state=op, expression=expr)


# --------------------------------------------------------------------------- engine


class Transition(Frozen):
    """One audited state change: what happened, why, and before/after values."""

    event: Event
    before: CoreState | None
    after: CoreState
    reason: str
    rule_version: str
    processed_at: datetime


class ProcessOutcome(Frozen):
    applied: bool
    state: CoreState
    reason: str


class StateStore(Protocol):
    """What the engine needs from storage. SQLiteRepository implements it."""

    def transaction(self) -> AbstractContextManager[None]: ...

    def load_state(self) -> CoreState | None: ...

    def event_exists(self, event_id: str) -> bool: ...

    def record_transition(self, transition: Transition) -> bool: ...


class PersonalityEngine:
    def __init__(
        self,
        store: StateStore,
        clock: Clock,
        baseline: PersonalityValues,
        rules: PersonalityRules | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._baseline = baseline
        self.rules = rules or PersonalityRules()

    def ensure_initialized(self) -> None:
        """Persist the 'birth' state the very first time FIDO starts on a database."""
        if self._store.load_state() is None:
            self.process(
                new_event(EventType.CORE_INITIALIZED, EventSource.SYSTEM, self._clock.now())
            )

    def current(self) -> CoreState:
        return self._store.load_state() or initial_state(self._baseline, self._clock.now())

    def preview(self) -> CoreState:
        """State as of now (with recovery applied) WITHOUT persisting anything."""
        state, _ = recover(self.current(), self._baseline, self._clock.now(), self.rules)
        return state

    def process(self, event: Event) -> ProcessOutcome:
        now = self._clock.now()
        if event.occurred_at - now > MAX_FUTURE_SKEW:
            raise InvalidEventError("event timestamp is in the future; rejected")

        with self._store.transaction():
            if self._store.event_exists(event.event_id):
                return ProcessOutcome(
                    applied=False, state=self.current(), reason="duplicate event ignored"
                )
            before = self._store.load_state()
            start = before or initial_state(self._baseline, now)
            recovered, recovery_note = recover(start, self._baseline, now, self.rules)
            after, effect_reason = apply_effect(recovered, event, self.rules, now)
            reason = "; ".join(part for part in (effect_reason, recovery_note) if part)

            recorded = self._store.record_transition(
                Transition(
                    event=event,
                    before=before,
                    after=after,
                    reason=reason,
                    rule_version=self.rules.rule_version,
                    processed_at=now,
                )
            )
            if not recorded:
                return ProcessOutcome(applied=False, state=start, reason="duplicate event ignored")
        return ProcessOutcome(applied=True, state=after, reason=reason)
