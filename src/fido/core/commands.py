"""Device voice commands: recognized by rules, executed by the board, no model call (D36).

"Aumenta o volume", "vai dormir", "acorda": these are instant on any assistant, so they must not
wait for an LLM turn and speech synthesis. After speech-to-text, the transcript is matched against
small anchored patterns; a match skips the model and the board acts at once.

Design notes for study:
- Anchored, whole-utterance matching: "aumenta o volume" is a command, but "como aumentar o
  volume da TV?" is a question for the model. Filler words (fido, por favor, pode...) are removed
  first, and what remains must be exactly a command phrase.
- Deterministic and explainable: the same words always do the same thing, and tests list them.
- The board only receives a command name; it never executes free text.
"""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum

from fido.core.contracts import Frozen, Language


class DeviceCommand(StrEnum):
    VOLUME_UP = "volume_up"
    VOLUME_DOWN = "volume_down"
    SLEEP = "sleep"
    WAKE = "wake"


class CommandMatch(Frozen):
    command: DeviceCommand
    confirmation: str  # short text for logs and the CLI; the board plays a chime instead


# Words that may surround a command without changing it (accents already removed, lowercase).
_FILLER = frozenset(
    [
        "fido",
        "ei",
        "hey",
        "oi",
        "ok",
        "por",
        "favor",
        "pode",
        "poderia",
        "voce",
        "vc",
        "please",
        "can",
        "could",
        "you",
        "a",
        "o",
        "um",
        "pouco",
        "pouquinho",
        "mais",
        "the",
        "bit",
        "little",
        "agora",
        "now",
        "ja",
        "ai",
        "la",
        "e",
    ]
)

_PATTERNS: tuple[tuple[DeviceCommand, re.Pattern[str]], ...] = tuple(
    (cmd, re.compile(rf"^(?:{pattern})$"))
    for cmd, pattern in (
        (
            DeviceCommand.VOLUME_UP,
            r"(aumenta|aumente|aumentar|sobe|suba|subir) volume|volume (pra|para) cima"
            r"|fala alto|fale alto|falar alto|alto|volume up|turn (it )?up|louder|speak up",
        ),
        (
            DeviceCommand.VOLUME_DOWN,
            r"(abaixa|abaixe|abaixar|diminui|diminua|diminuir|baixa|baixe|baixar) volume"
            r"|volume (pra|para) baixo|fala baixo|fale baixo|falar baixo|baixo|volume down"
            r"|turn (it )?down|quieter|softer",
        ),
        (
            DeviceCommand.SLEEP,
            r"(vai|va|ir|pode ir) dormir|dorme|durma|dormir|hora de dormir|descansa|descanse"
            r"|modo (de )?descanso|go to sleep|sleep|time to sleep|go rest",
        ),
        (DeviceCommand.WAKE, r"acorda|acorde|acordar|desperta|desperte|wake up|wake|wakey wakey"),
    )
)

_CONFIRM: dict[DeviceCommand, dict[Language, str]] = {
    DeviceCommand.VOLUME_UP: {"pt-BR": "Volume aumentado.", "en-US": "Volume up."},
    DeviceCommand.VOLUME_DOWN: {"pt-BR": "Volume diminuído.", "en-US": "Volume down."},
    DeviceCommand.SLEEP: {
        "pt-BR": "Boa noite! Vou descansar.",
        "en-US": "Good night! Resting now.",
    },
    DeviceCommand.WAKE: {"pt-BR": "Acordei!", "en-US": "I'm awake!"},
}

MAX_COMMAND_WORDS = 8


def _normalize(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.lower())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    words = re.findall(r"[a-z0-9]+", folded)
    return words


def match_command(text: str, language: Language) -> CommandMatch | None:
    """Return the device command this utterance *is*, or None if it is anything else."""
    words = _normalize(text)
    if not words or len(words) > MAX_COMMAND_WORDS:
        return None
    core = " ".join(w for w in words if w not in _FILLER)
    if not core:
        return None
    for command, pattern in _PATTERNS:
        if pattern.match(core):
            return CommandMatch(command=command, confirmation=_CONFIRM[command][language])
    return None
