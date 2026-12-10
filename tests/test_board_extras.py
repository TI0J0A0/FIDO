"""Timers, reminders, FIDO speaking first, petting, and the board clock (D39)."""

from __future__ import annotations

import json

import pytest

from fido.config import FidoConfig
from fido.core.clock import FixedClock
from fido.core.commands import DeviceCommand, format_duration, match_command
from fido.core.events import EventSource, EventType, new_event
from fido.gateway import adpcm
from tests.test_commands import gateway_saying
from tests.test_gateway import AUTH
from tests.test_voice import CLIP


@pytest.mark.parametrize(
    ("text", "seconds", "label"),
    [
        ("Fido, me lembra em 10 minutos de tirar o bolo", 600, "tirar o bolo"),
        ("timer de 5 minutos", 300, None),
        ("daqui a meia hora me avisa pra ligar pra minha mãe", 1800, "ligar pra sua mãe"),
        ("me lembra daqui a vinte e cinco minutos que a reunião começa", 1500, "a reunião começa"),
        ("coloca um timer de 1 hora e 30 minutos", 5400, None),
        ("remind me in 20 minutes to call my mom", 1200, "call your mom"),
        ("set a timer for three minutes", 180, None),
    ],
)
def test_timer_phrases(text: str, seconds: int, label: str | None) -> None:
    lang = "en-US" if text.startswith(("remind", "set")) else "pt-BR"
    m = match_command(text, lang)
    assert m is not None and m.command is DeviceCommand.TIMER
    assert m.seconds == seconds and m.label == label and m.reminder


@pytest.mark.parametrize(
    "text",
    ["como funciona um timer de cozinha?", "me lembra de comprar pão", "timer de 2 segundos"],
)
def test_not_timers(text: str) -> None:
    m = match_command(text, "pt-BR")
    assert m is None or m.command is not DeviceCommand.TIMER


def test_cancel_and_durations() -> None:
    m = match_command("cancela o timer", "pt-BR")
    assert m is not None and m.command is DeviceCommand.TIMER_CANCEL
    assert format_duration(5400, "pt-BR") == "1 hora e 30 minutos"
    assert format_duration(61, "en-US") == "1 minute and 1 second"


def test_timer_reply_then_reminder(config: FidoConfig, clock: FixedClock) -> None:
    gw, provider = gateway_saying(config, clock, "me lembra em 10 minutos de tirar o bolo")
    reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav, accept=adpcm.MIME)
    assert reply.status == 200 and reply.headers["X-Fido-Command"] == "timer"
    timer_id, seconds = reply.headers["X-Fido-Timer"].split(",")
    assert seconds == "600" and reply.content_type == adpcm.MIME and reply.body
    assert provider.requests == []  # no model call
    rem = gw.handle("POST", "/v1/reminder", AUTH, json.dumps({"id": int(timer_id)}).encode())
    assert rem.status == 200 and rem.body[:4] == b"RIFF"
    assert "tirar%20o%20bolo" in rem.headers["X-Fido-Reply"]
    again = gw.handle("POST", "/v1/reminder", AUTH, json.dumps({"id": int(timer_id)}).encode())
    assert "timer" in again.headers["X-Fido-Reply"]  # used once; then a generic message


def test_topic_is_rate_limited_and_quiet_at_night(config: FidoConfig, clock: FixedClock) -> None:
    gw, provider = gateway_saying(config, clock, "oi")
    core = gw.core
    hour = clock.now().astimezone(core.timezone).hour
    first = gw.handle("POST", "/v1/topic", AUTH, b'{"reason": "wake"}')
    assert first.status == 200 and first.body[:4] == b"RIFF"
    assert "woke you up" in provider.requests[-1].system_instructions
    assert provider.requests[-1].tools == ()
    assert gw.handle("POST", "/v1/topic", AUTH, b'{"reason": "wake"}').status == 204
    clock.advance(minutes=config.topic_min_minutes + 1)
    pet = gw.handle("POST", "/v1/topic", AUTH, b'{"reason": "pet"}')
    quiet = hour >= 23 or hour < 7
    assert pet.status == (204 if quiet else 200)
    assert gw.handle("POST", "/v1/topic", AUTH, b'{"reason": "dance"}').status == 204


def test_petting_raises_mood_with_cooldown(config: FidoConfig, clock: FixedClock) -> None:
    gw, _ = gateway_saying(config, clock, "oi")
    core = gw.core
    before = core.snapshot().state.values
    pet = new_event(EventType.DEVICE_PETTED, EventSource.DEVICE, clock.now())
    core.submit_event(pet)
    after = core.snapshot().state.values
    assert after.mood > before.mood and after.familiarity > before.familiarity
    core.submit_event(new_event(EventType.DEVICE_PETTED, EventSource.DEVICE, clock.now()))
    assert core.snapshot().state.values.mood == after.mood  # cooldown


def test_sync_reports_clock(config: FidoConfig, clock: FixedClock) -> None:
    gw, _ = gateway_saying(config, clock, "oi")
    data = json.loads(gw.handle("GET", "/v1/sync", AUTH, b"").body)
    assert data["epoch"] == int(clock.now().timestamp())
    assert isinstance(data["utc_offset"], int)
    assert gw.handle("GET", "/v1/sync", None, b"").status == 401
