"""Spoken replies: macOS `say` (offline, free) or the provider's natural cloud voice.

`say` keeps the text on the Mac. The cloud voice (FIDO_VOICE_TTS=gemini) sends the reply
text to the provider and plays the returned audio from memory.

The voice follows the reply language: Luciana (pt-BR) or Samantha (en-US), both shipped
with macOS. `stop()` interrupts speech (Ctrl-C in /talk).
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import threading
import wave
from collections.abc import Callable
from typing import Protocol

from fido.core.contracts import Language, SpeechResult

VOICES: dict[str, str] = {"pt-BR": "Luciana", "en-US": "Samantha"}
_TAGS = re.compile(r"^\s*\[(?:mock|fallback|budget|simulation)\]\s*", re.IGNORECASE)
MAX_SPOKEN_CHARS = 1200


class Speaker(Protocol):
    def speak(self, text: str, language: Language) -> None: ...
    def stop(self) -> None: ...


def speakable(text: str) -> str:
    """Drop bracket tags like "[mock]" and cap the length (long replies are read, not heard)."""
    text = _TAGS.sub("", text).strip()
    if len(text) > MAX_SPOKEN_CHARS:
        text = text[:MAX_SPOKEN_CHARS].rsplit(" ", 1)[0] + "..."
    return text


class SaySpeaker:
    def __init__(self, rate_wpm: int = 185) -> None:
        self._say = shutil.which("say")
        self.rate_wpm = rate_wpm
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def available(self) -> bool:
        return self._say is not None

    def speak(self, text: str, language: Language) -> None:
        text = speakable(text)
        if not text or not self._say:
            return
        # No shell, and the text goes through stdin: a reply can never become a command
        # or be parsed as a `say` option (e.g. text starting with "-").
        voice = VOICES.get(language, "Samantha")
        self._proc = subprocess.Popen(
            [self._say, "-v", voice, "-r", str(self.rate_wpm)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self._proc.communicate(text.encode("utf-8"))
        finally:
            self._proc = None

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()


def say_to_wav(text: str, language: Language) -> bytes | None:
    """Render speech with macOS `say` into WAV bytes (16 kHz mono 16-bit) for the board.

    `say` can only write to a file, so it uses a private temp dir that is deleted at once.
    """
    say = shutil.which("say")
    text = speakable(text)
    if not say or not text:
        return None
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="fido-say-") as tmp:
        out = Path(tmp) / "reply.wav"
        proc = subprocess.run(
            [
                say,
                "-v",
                VOICES.get(language, "Samantha"),
                "-o",
                str(out),
                "--file-format=WAVE",
                "--data-format=LEI16@16000",
            ],
            input=text.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0 or not out.exists():
            return None
        return out.read_bytes()


class SilentSpeaker:
    def speak(self, text: str, language: Language) -> None:
        return None

    def stop(self) -> None:
        return None


def play_wav(wav: bytes, stop: threading.Event | None = None) -> None:
    """Play WAV bytes from memory with sounddevice (no temp files)."""
    import sounddevice as sd

    with wave.open(io.BytesIO(wav)) as w:
        rate, channels = w.getframerate(), w.getnchannels()
        pcm = w.readframes(w.getnframes())
    block = rate // 10 * channels * 2  # 0.1 s chunks so Ctrl-C/stop reacts quickly
    with sd.RawOutputStream(samplerate=rate, channels=channels, dtype="int16") as out:
        for i in range(0, len(pcm), block):
            if stop is not None and stop.is_set():
                break
            out.write(pcm[i : i + block])


class CloudSpeaker:
    """Natural voice from the provider's TTS model (budgeted by the Core), played locally.

    Falls back to `say` when the cloud voice is refused or fails, and says so once.
    """

    def __init__(
        self,
        synthesize: Callable[[str, Language], SpeechResult],
        fallback: Speaker,
        notify: Callable[[str], None],
        player: Callable[[bytes, threading.Event], None] = play_wav,
    ) -> None:
        self._synthesize = synthesize
        self._fallback = fallback
        self._notify = notify
        self._player = player
        self._stop = threading.Event()

    def speak(self, text: str, language: Language) -> None:
        text = speakable(text)
        if not text:
            return
        result = self._synthesize(text, language)
        if not result.ok or result.audio is None:
            self._notify(
                f"[voice] Cloud voice unavailable ({result.error_code}"
                f"{': ' + result.message if result.message else ''}); using the local voice."
            )
            self._fallback.speak(text, language)
            return
        self._stop.clear()
        self._player(result.audio.wav, self._stop)

    def stop(self) -> None:
        self._stop.set()
        self._fallback.stop()
