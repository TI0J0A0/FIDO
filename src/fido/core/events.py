"""Typed events: the ONLY way personality and operational state change.

An event says "this happened" (a turn completed, battery reported 10%...). The
personality reducer decides what that means. Each event has a unique ID, so if the
same event is delivered twice, the second delivery is ignored (idempotency).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from fido.core.clock import ensure_utc
from fido.core.contracts import Frozen


class EventType(StrEnum):
    CORE_INITIALIZED = "core.initialized"
    CONVERSATION_COMPLETED = "conversation.completed"
    INTEREST_DISCOVERY = "interest.discovery"
    DEVICE_BATTERY_UPDATED = "device.battery_updated"
    DEVICE_CHARGING_STARTED = "device.charging_started"
    DEVICE_CHARGING_STOPPED = "device.charging_stopped"
    DEVICE_IDLE = "device.idle"
    DEVICE_WOKE = "device.woke"
    DEVICE_PETTED = "device.petted"  # a stroke on the head on the touch screen
    TIME_TICK = "time.tick"


class EventSource(StrEnum):
    OWNER = "owner"  # an explicit owner action (CLI command)
    SYSTEM = "system"  # FIDO Core itself (e.g. a completed turn)
    SIMULATION = "simulation"  # simulated device telemetry; no real hardware involved
    DEVICE = "device"  # real device telemetry (future: M5+, authenticated gateway)


class EmptyPayload(Frozen):
    pass


class ConversationPayload(Frozen):
    session_id: str = Field(min_length=1, max_length=64)


class InterestPayload(Frozen):
    topic: str = Field(min_length=1, max_length=80)
    provenance: str = Field(min_length=1, max_length=200)


class BatteryPayload(Frozen):
    # None means "telemetry unavailable": the level becomes unknown, never guessed.
    level_percent: int | None = Field(ge=0, le=100)


PAYLOAD_MODELS: dict[EventType, type[BaseModel]] = {
    EventType.CORE_INITIALIZED: EmptyPayload,
    EventType.CONVERSATION_COMPLETED: ConversationPayload,
    EventType.INTEREST_DISCOVERY: InterestPayload,
    EventType.DEVICE_BATTERY_UPDATED: BatteryPayload,
    EventType.DEVICE_CHARGING_STARTED: EmptyPayload,
    EventType.DEVICE_CHARGING_STOPPED: EmptyPayload,
    EventType.DEVICE_IDLE: EmptyPayload,
    EventType.DEVICE_WOKE: EmptyPayload,
    EventType.DEVICE_PETTED: EmptyPayload,
    EventType.TIME_TICK: EmptyPayload,
}


class Event(Frozen):
    schema_version: Literal[1] = 1
    event_id: str = Field(min_length=1, max_length=64)
    type: EventType
    source: EventSource
    occurred_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("occurred_at")
    @classmethod
    def _require_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @model_validator(mode="after")
    def _validate_payload(self) -> Event:
        # Raises ValidationError if the payload does not match the event type.
        PAYLOAD_MODELS[self.type].model_validate(self.payload)
        return self

    def typed_payload(self) -> BaseModel:
        return PAYLOAD_MODELS[self.type].model_validate(self.payload)


def new_event(
    event_type: EventType,
    source: EventSource,
    occurred_at: datetime,
    payload: dict[str, Any] | None = None,
    *,
    event_id: str | None = None,
) -> Event:
    return Event(
        event_id=event_id or uuid4().hex,
        type=event_type,
        source=source,
        occurred_at=occurred_at,
        payload=payload or {},
    )
