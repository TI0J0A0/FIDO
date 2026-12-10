"""FIDO's character (D35): persona in the prompt, per-turn tone, speaking style for TTS."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from fido.config import load_config
from fido.core.character import Character, mood_label, speaking_style, tone_for
from fido.core.clock import FixedClock
from fido.core.contracts import OperationalState, ProviderRequest, ProviderResponse, SpeechRequest
from fido.core.identity import load_identity
from fido.core.personality import PersonalityValues
from fido.core.prompting import build_system_instructions, with_tone
from tests.test_gemini import FakeTransport, gemini
from tests.test_voice import CLIP, _tts_body, make_core

REPO_ROOT = Path(__file__).resolve().parents[1]
IDLE = OperationalState.IDLE


def values(mood: float = 65, energy: float = 75, familiarity: float = 0) -> PersonalityValues:
    return PersonalityValues(mood=mood, energy=energy, curiosity=80, familiarity=familiarity)


@pytest.fixture(scope="module")
def character() -> Character:
    identity = load_identity(REPO_ROOT / "config" / "identity.json")
    assert identity.character is not None
    return identity.character


def test_identity_ships_a_character_with_tact_rules(character: Character) -> None:
    assert [s.label for s in character.relationship] == ["new", "friend", "close"]
    humor = " ".join(character.humor).lower()
    assert "read the room" in humor and "grief" in humor
    prompt = build_system_instructions(load_identity(REPO_ROOT / "config" / "identity.json"))
    assert "Persona:" in prompt and "Humor and tact:" in prompt and "robot-dog" in prompt


def test_relationship_stages_must_start_at_zero_and_ascend(character: Character) -> None:
    stages = [s.model_dump() for s in character.relationship]
    with pytest.raises(ValidationError):
        Character.model_validate({**character.model_dump(), "relationship": stages[::-1]})


@pytest.mark.parametrize(
    ("v", "state", "label"),
    [
        (values(energy=20), IDLE, "tired"),
        (values(), OperationalState.LOW_BATTERY, "tired"),
        (values(mood=30), IDLE, "low"),
        (values(mood=80, energy=80), IDLE, "upbeat"),
        (values(mood=65, energy=75), IDLE, "relaxed"),
    ],
)
def test_mood_label(v: PersonalityValues, state: OperationalState, label: str) -> None:
    assert mood_label(v, state) == label


def test_tone_follows_familiarity_and_lands_in_the_prompt(character: Character) -> None:
    assert tone_for(character, values(familiarity=0), IDLE).stage == "new"
    assert tone_for(character, values(familiarity=20), IDLE).stage == "friend"
    tone = tone_for(character, values(familiarity=50), IDLE)
    assert tone.stage == "close"
    prompt = with_tone("BASE", tone)
    assert prompt.startswith("BASE\nTone for this turn") and "Relationship (close)" in prompt
    assert with_tone("BASE", None) == "BASE"


def test_speaking_style_matches_the_reply_language() -> None:
    assert speaking_style("upbeat", "pt-BR").startswith("Fale")
    assert speaking_style("tired", "en-US").startswith("Say")
    assert speaking_style("unknown", "en-US") == speaking_style("relaxed", "en-US")


class CapturingProvider:
    name = "capture"
    model = "test-double"
    billable = False

    def __init__(self) -> None:
        self.requests: list[ProviderRequest] = []

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        return ProviderResponse(text="oi!", provider_name=self.name, simulated=True)


def test_each_turn_sends_the_current_tone(tmp_path: Path, clock: FixedClock) -> None:
    provider = CapturingProvider()
    config = load_config(env={}, db_path=tmp_path / "f.db", log_path=None)
    core = make_core(config, clock, provider)
    try:
        core.handle_user_input("hello")
        assert "Relationship (new)" in provider.requests[-1].system_instructions
        core.simulate_battery(5)
        core.handle_user_input("hello again")
        assert "low on (simulated) energy" in provider.requests[-1].system_instructions
        assert core.current_tone() is not None
    finally:
        core.close()


def test_tts_gets_a_speaking_style(tmp_path: Path, clock: FixedClock) -> None:
    transport = FakeTransport(body=_tts_body(CLIP.wav))
    provider = gemini(transport)
    provider.synthesize(SpeechRequest(request_id="r", text="oi", language="pt-BR", style="Fale X"))
    assert transport.calls[-1]["body"]["contents"][0]["parts"][0]["text"] == "Fale X: oi"

    def spoken_text(env: dict[str, str], name: str) -> str:
        config = load_config(env=env, db_path=tmp_path / name, log_path=None)
        core = make_core(config, clock, gemini(transport))
        try:
            assert core.synthesize("Olá!", "pt-BR").ok
            return transport.calls[-1]["body"]["contents"][0]["parts"][0]["text"]
        finally:
            core.close()

    assert spoken_text({"FIDO_PROVIDER": "gemini"}, "off.db") == "Olá!"  # off by default
    styled = spoken_text({"FIDO_PROVIDER": "gemini", "FIDO_VOICE_STYLE": "on"}, "on.db")
    assert styled.startswith("Fale ") and styled.endswith(": Olá!")
