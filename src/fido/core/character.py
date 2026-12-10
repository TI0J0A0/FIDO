"""FIDO's character: how it talks, jokes, and grows closer (D35).

Two layers, both trusted (they come from the owner's identity file and from numbers FIDO Core
computes, never from conversation text):

- `Character` (static, in config/identity.json): persona, speech style, humor and tact rules,
  the subtle robot-dog side, likes, and relationship stages by familiarity.
- `tone_for(...)` (per turn): turns simulated mood/energy/familiarity into a few lines of tone
  guidance for the model, and a short speaking style for cloud TTS.

Design notes for study:
- Personality colors *how* FIDO says things, never *what* is true (identity principle 1).
- Tact beats wit: humor is gated by topic and by the owner's mood, not only by FIDO's mood.
- Thresholds are pure functions of the state, so `/state` and tests can explain every choice.
"""

from __future__ import annotations

from pydantic import Field, model_validator

from fido.core.contracts import Frozen, Language, OperationalState
from fido.core.personality import PersonalityValues


class RelationshipStage(Frozen):
    min_familiarity: float = Field(ge=0, le=100)
    label: str = Field(min_length=1, max_length=20)
    guidance: str = Field(min_length=1, max_length=400)


class Character(Frozen):
    persona: str = Field(min_length=1, max_length=600)
    speech: tuple[str, ...] = Field(min_length=1)
    humor: tuple[str, ...] = Field(min_length=1)
    dog_side: tuple[str, ...] = ()
    likes: tuple[str, ...] = ()
    relationship: tuple[RelationshipStage, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _stages_start_at_zero_and_ascend(self) -> Character:
        lows = [s.min_familiarity for s in self.relationship]
        if lows[0] != 0 or lows != sorted(lows) or len(set(lows)) != len(lows):
            raise ValueError("relationship stages must start at 0 and strictly ascend")
        return self

    def stage(self, familiarity: float) -> RelationshipStage:
        current = self.relationship[0]
        for s in self.relationship:
            if familiarity >= s.min_familiarity:
                current = s
        return current


class Tone(Frozen):
    """Per-turn tone, derived only from FIDO Core's own simulated state."""

    label: str  # tired | low | upbeat | relaxed
    stage: str
    guidance: tuple[str, ...]


# Thresholds on the 0-100 simulated values (first guesses, like PersonalityRules).
TIRED_ENERGY = 30
LOW_MOOD = 40
UPBEAT_MOOD = 70
UPBEAT_ENERGY = 60

_MOOD_GUIDANCE = {
    "tired": "You are low on (simulated) energy: shorter sentences, calmer pace, fewer jokes. "
    "Still complete and correct.",
    "low": "Your (simulated) mood is low: be gentle and warm, keep jokes rare and soft.",
    "upbeat": "Your (simulated) mood and energy are high: a bit more enthusiasm and playfulness, "
    "when the topic allows it.",
    "relaxed": "Your (simulated) mood is steady: relaxed, friendly, curious.",
}

# Short speaking-style prefixes for cloud TTS, in the reply's language so the voice model does not
# switch accent. Kept generic: the text itself carries the meaning.
_SPEAKING_STYLE: dict[str, dict[Language, str]] = {
    "tired": {
        "pt-BR": "Fale com calma, num tom suave e um pouco sonolento",
        "en-US": "Say calmly, in a soft, slightly sleepy tone",
    },
    "low": {
        "pt-BR": "Fale com gentileza, num tom suave e acolhedor",
        "en-US": "Say gently, in a soft, warm tone",
    },
    "upbeat": {
        "pt-BR": "Fale com alegria e energia, num tom caloroso",
        "en-US": "Say cheerfully, with energy and warmth",
    },
    "relaxed": {
        "pt-BR": "Fale de forma natural e amigável",
        "en-US": "Say in a natural, friendly tone",
    },
}


def mood_label(values: PersonalityValues, operational_state: OperationalState) -> str:
    if values.energy < TIRED_ENERGY or operational_state == OperationalState.LOW_BATTERY:
        return "tired"
    if values.mood < LOW_MOOD:
        return "low"
    if values.mood >= UPBEAT_MOOD and values.energy >= UPBEAT_ENERGY:
        return "upbeat"
    return "relaxed"


def tone_for(
    character: Character, values: PersonalityValues, operational_state: OperationalState
) -> Tone:
    label = mood_label(values, operational_state)
    stage = character.stage(values.familiarity)
    return Tone(
        label=label,
        stage=stage.label,
        guidance=(_MOOD_GUIDANCE[label], f"Relationship ({stage.label}): {stage.guidance}"),
    )


def speaking_style(label: str, language: Language) -> str:
    return _SPEAKING_STYLE.get(label, _SPEAKING_STYLE["relaxed"])[language]
