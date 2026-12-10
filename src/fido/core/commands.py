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
    TIMER = "timer"  # countdown on the board; spoken reminder when it ends
    TIMER_CANCEL = "timer_cancel"


class CommandMatch(Frozen):
    command: DeviceCommand
    confirmation: str  # short text for logs and the CLI; the board plays a chime instead
    seconds: int | None = None  # TIMER: countdown length
    label: str | None = None  # TIMER: what to remind about, in the owner's words ("tirar o bolo")
    reminder: str | None = None  # TIMER: text spoken when the countdown ends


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
    DeviceCommand.TIMER_CANCEL: {"pt-BR": "Timer cancelado.", "en-US": "Timer canceled."},
}

MAX_COMMAND_WORDS = 8


def _normalize(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.lower())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    words = re.findall(r"[a-z0-9]+", folded)
    return words


def match_command(text: str, language: Language) -> CommandMatch | None:
    """Return the device command this utterance *is*, or None if it is anything else."""
    timer = match_timer(text, language)
    if timer is not None:
        return timer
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


# --------------------------------------------------------------------------- timers and reminders
#
# "me lembra em 10 minutos de tirar o bolo", "timer de 5 minutos", "remind me in 20 minutes to
# call mom", "cancela o timer". The countdown runs on the board (it keeps working without Wi-Fi);
# the gateway keeps the reminder text and speaks it when the board asks.

MAX_TIMER_WORDS = 24
MIN_TIMER_SECONDS = 5
MAX_TIMER_SECONDS = 24 * 3600
MAX_LABEL_CHARS = 80

_NUMBERS: dict[str, int] = {}
for _i, _w in enumerate(
    ["um", "dois", "tres", "quatro", "cinco", "seis", "sete", "oito", "nove", "dez", "onze",
     "doze", "treze", "quatorze", "quinze", "dezesseis", "dezessete", "dezoito", "dezenove"],
    start=1,
):  # fmt: skip
    _NUMBERS[_w] = _i
for _i, _w in enumerate(
    ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
     "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"],
    start=1,
):  # fmt: skip
    _NUMBERS[_w] = _i
_NUMBERS.update({"uma": 1, "duas": 2, "catorze": 14, "a": 1, "an": 1})
_TENS = {
    "vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50, "sessenta": 60,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
}  # fmt: skip
_UNIT_SECONDS = {
    "segundo": 1, "segundos": 1, "seg": 1, "second": 1, "seconds": 1, "sec": 1, "secs": 1,
    "minuto": 60, "minutos": 60, "min": 60, "minute": 60, "minutes": 60, "mins": 60,
    "hora": 3600, "horas": 3600, "hour": 3600, "hours": 3600, "h": 3600,
}  # fmt: skip

_WORDNUM = "|".join(sorted({*_NUMBERS, *_TENS}, key=len, reverse=True))
_NUM = rf"(?:\d+|(?:{_WORDNUM})(?: (?:e|and) (?:{_WORDNUM}))?|(?:{_WORDNUM}) (?:{_WORDNUM}))"
_UNIT = "|".join(sorted(_UNIT_SECONDS, key=len, reverse=True))
_DUR = rf"(?P<dur>(?:{_NUM} (?:{_UNIT})(?: (?:e|and) {_NUM} (?:{_UNIT}))?)|meia hora|half an hour)"
_LEAD = r"(?:(?:fido|ei|hey|oi|ok|okay|por favor|please|pode|poderia|voce|vc|can you|could you) )*"
_TAIL = r"(?: (?:por favor|please))?"
_REMIND_PT = r"(?:me )?(?:lembra|lembre|lembrar|avisa|avise|avisar)(?: me)?"
_LABEL = r"(?: (?P<conn>de|da|do|para|pra|que|to|about|that))? (?P<label>.+?)"

_TIMER_PATTERNS = [
    rf"{_REMIND_PT} (?:em|daqui a|daqui|dentro de) {_DUR}{_LABEL}",
    rf"(?:em|daqui a|daqui|dentro de) {_DUR} {_REMIND_PT}{_LABEL}",
    rf"remind me in {_DUR}{_LABEL}",
    rf"in {_DUR} remind me{_LABEL}",
    rf"(?:(?:coloca|coloque|poe|ponha|bota|define|liga|inicia|comeca|faz|faca|marca|marque|cria"
    rf"|crie|set|start)(?: um| uma| a)? )?(?:timer|temporizador|cronometro|alarme)(?: de| para| pra"
    rf"| for| of)? {_DUR}",
    rf"{_DUR} (?:de )?(?:timer|temporizador)",
    rf"{_DUR} timer",
]
_TIMER_RES = [re.compile(rf"^{_LEAD}(?:{p}){_TAIL}$") for p in _TIMER_PATTERNS]
_CANCEL_RE = re.compile(
    rf"^{_LEAD}(?:(?:cancela|cancele|cancelar|para|pare|parar|desliga|desligue|apaga|apague)"
    r"(?: o| a)? (?:timer|temporizador|lembrete|alarme|cronometro)|(?:cancel|stop|clear)(?: the)?"
    rf" (?:timer|reminder|alarm)){_TAIL}$"
)
_POSSESSIVE_PT = {
    "minha": "sua",
    "meu": "seu",
    "minhas": "suas",
    "meus": "seus",
    "comigo": "com você",
}
_POSSESSIVE_EN = {"my": "your", "me": "you", "i": "you", "mine": "yours", "myself": "yourself"}


def _fold(word: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", word) if not unicodedata.combining(c))


def _number(text: str) -> int:
    if text.isdigit():
        return int(text)
    total = 0
    for w in text.split():
        if w in ("e", "and"):
            continue
        total += _TENS.get(w, 0) + _NUMBERS.get(w, 0)
    return total


def _seconds(dur: str) -> int:
    if dur in ("meia hora", "half an hour"):
        return 1800
    total = 0
    for m in re.finditer(rf"({_NUM}) ({_UNIT})(?= |$)", dur):
        total += _number(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    return total


def format_duration(seconds: int, language: Language) -> str:
    """'10 minutos', '1 hora e 30 minutos', '45 seconds'."""
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    names = (
        {"h": ("hora", "horas"), "m": ("minuto", "minutos"), "s": ("segundo", "segundos")}
        if language == "pt-BR"
        else {"h": ("hour", "hours"), "m": ("minute", "minutes"), "s": ("second", "seconds")}
    )
    parts = [
        f"{n} {names[k][0] if n == 1 else names[k][1]}"
        for k, n in (("h", h), ("m", m), ("s", s))
        if n
    ]
    joiner = " e " if language == "pt-BR" else " and "
    return joiner.join(parts)


def _owner_to_fido(label: str, language: Language) -> str:
    """'ligar pra minha mãe' -> 'ligar pra sua mãe' (FIDO repeats it back to the owner)."""
    table = _POSSESSIVE_PT if language == "pt-BR" else _POSSESSIVE_EN
    return " ".join(table.get(w, w) for w in label.split())


def match_timer(text: str, language: Language) -> CommandMatch | None:
    """A timer or reminder request (or its cancellation), else None."""
    original = re.findall(r"\w+", text.lower())
    if not original or len(original) > MAX_TIMER_WORDS:
        return None
    folded = " ".join(_fold(w) for w in original)
    if _CANCEL_RE.match(folded):
        return CommandMatch(
            command=DeviceCommand.TIMER_CANCEL,
            confirmation=_CONFIRM[DeviceCommand.TIMER_CANCEL][language],
        )
    for pattern in _TIMER_RES:
        m = pattern.match(folded)
        if m is None:
            continue
        seconds = _seconds(m.group("dur"))
        if not MIN_TIMER_SECONDS <= seconds <= MAX_TIMER_SECONDS:
            return None
        label = None
        conn = None
        if "label" in pattern.groupindex and m.group("label"):
            # Same word positions in the folded and original text: keep the owner's accents.
            start = folded[: m.start("label")].count(" ")
            n = m.group("label").count(" ") + 1
            label = _owner_to_fido(" ".join(original[start : start + n]), language)
            label = label[:MAX_LABEL_CHARS]
            conn = m.group("conn")
        return _timer_match(seconds, label, conn, language)
    return None


def _timer_match(
    seconds: int, label: str | None, conn: str | None, language: Language
) -> CommandMatch:
    dur = format_duration(seconds, language)
    statement = conn in ("que", "that")
    if language == "pt-BR":
        if label is None:
            confirmation, reminder = f"Timer de {dur} começando!", f"Ei! Seu timer de {dur} acabou!"
        elif statement:
            confirmation = f"Combinado! Daqui a {dur} eu te lembro que {label}."
            reminder = f"Ei! Lembrete: {label}."
        else:
            confirmation = f"Combinado! Daqui a {dur} eu te lembro de {label}."
            reminder = f"Ei! Hora de {label}!"
    elif label is None:
        confirmation, reminder = f"Timer set for {dur}.", f"Hey! Your timer for {dur} is done!"
    elif statement or conn == "about":
        confirmation = f"Okay! In {dur} I'll remind you about {label}."
        reminder = f"Hey! Reminder: {label}."
    else:
        confirmation = f"Okay! In {dur} I'll remind you to {label}."
        reminder = f"Hey! Time to {label}!"
    return CommandMatch(
        command=DeviceCommand.TIMER,
        confirmation=confirmation,
        seconds=seconds,
        label=label,
        reminder=reminder,
    )
