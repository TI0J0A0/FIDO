"""Device voice commands (D36): matched by rules, no model call, the board acts."""

from __future__ import annotations

from typing import Any

import pytest

from fido.config import FidoConfig
from fido.core.clock import FixedClock
from fido.core.commands import DeviceCommand, match_command
from fido.core.contracts import ProviderRequest, ProviderResponse
from fido.gateway.server import Gateway
from tests.test_gateway import AUTH, TOKEN, fake_tts
from tests.test_voice import CLIP, VoiceProvider, make_core

UP, DOWN, SLEEP, WAKE = (
    DeviceCommand.VOLUME_UP,
    DeviceCommand.VOLUME_DOWN,
    DeviceCommand.SLEEP,
    DeviceCommand.WAKE,
)


@pytest.mark.parametrize(
    ("text", "command"),
    [
        ("Aumenta o volume", UP),
        ("Fido, aumenta o volume por favor.", UP),
        ("fala mais alto", UP),
        ("pode subir o volume um pouco", UP),
        ("Turn it up", UP),
        ("abaixa o volume", DOWN),
        ("diminui o volume, fido", DOWN),
        ("mais baixo", DOWN),
        ("quieter please", DOWN),
        ("Fido, vai dormir", SLEEP),
        ("ir dormir", SLEEP),
        ("pode ir dormir", SLEEP),
        ("go to sleep", SLEEP),
        ("Fido acordar", WAKE),
        ("acorda, Fido!", WAKE),
        ("wake up", WAKE),
    ],
)
def test_command_phrases(text: str, command: DeviceCommand) -> None:
    match = match_command(text, "pt-BR")
    assert match is not None and match.command is command


@pytest.mark.parametrize(
    "text",
    [
        "como aumentar o volume da TV?",
        "eu gosto de dormir cedo",
        "quantas horas um cachorro dorme por dia?",
        "o volume do meu carro está estranho",
        "fido",
        "",
        "aumenta o volume aumenta o volume aumenta o volume aumenta",  # too long to be a command
    ],
)
def test_questions_and_chatter_are_not_commands(text: str) -> None:
    assert match_command(text, "pt-BR") is None


def test_confirmation_follows_language() -> None:
    assert match_command("vai dormir", "pt-BR").confirmation.startswith("Boa noite")  # type: ignore[union-attr]
    assert match_command("go to sleep", "en-US").confirmation.startswith("Good night")  # type: ignore[union-attr]


class CountingProvider(VoiceProvider):
    def __init__(self, transcript: str) -> None:
        super().__init__(transcript)
        self.requests: list[ProviderRequest] = []

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        return super().generate(request)


def gateway_saying(config: FidoConfig, clock: FixedClock, transcript: str) -> Any:
    provider = CountingProvider(transcript)
    core = make_core(config, clock, provider)
    return Gateway(core, TOKEN, local_tts=fake_tts), provider


def test_sleep_and_wake_skip_the_model_and_change_state(
    config: FidoConfig, clock: FixedClock
) -> None:
    gw, provider = gateway_saying(config, clock, "Fido, vai dormir")
    try:
        reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
        assert reply.status == 200 and reply.body == b""
        assert reply.headers["X-Fido-Command"] == "sleep"
        assert reply.headers["X-Fido-State"] == "resting"
        assert provider.requests == []  # no LLM turn
        assert gw.core.repo.recent_messages(gw.core.session_id, 10) == []
        provider.transcript = "acorda fido"
        reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
        assert reply.headers["X-Fido-Command"] == "wake"
        assert reply.headers["X-Fido-State"] == "idle"
    finally:
        gw.core.close()


def test_volume_command_is_for_the_board(config: FidoConfig, clock: FixedClock) -> None:
    gw, provider = gateway_saying(config, clock, "aumenta o volume")
    try:
        reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
        assert reply.headers["X-Fido-Command"] == "volume_up" and provider.requests == []
    finally:
        gw.core.close()


def test_spoken_turns_ask_for_short_replies(config: FidoConfig, clock: FixedClock) -> None:
    gw, provider = gateway_saying(config, clock, "me conta sobre marte")
    try:
        reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
        assert reply.status == 200 and "X-Fido-Command" not in reply.headers
        assert "will be spoken aloud" in provider.requests[-1].system_instructions
        assert "X-Fido-Timing" in reply.headers
        gw.core.handle_user_input("typed text")
        assert "will be spoken aloud" not in provider.requests[-1].system_instructions
    finally:
        gw.core.close()


def test_budget_notice_is_announced_once(config: FidoConfig, clock: FixedClock) -> None:
    from fido.policy.budget import Spend

    gw, _ = gateway_saying(config, clock, "oi")
    core = gw.core
    assert core.budget_notice("pt-BR") is None
    near = Spend(today_micro=int(core.limits.daily_micro * 0.85), month_micro=0, calls_today=1)
    core.current_spend = lambda now=None: near  # type: ignore[method-assign]
    notice = core.budget_notice("pt-BR")
    assert notice is not None and "85%" in notice and "hoje" in notice
    assert core.budget_notice("pt-BR") is None  # already announced today
