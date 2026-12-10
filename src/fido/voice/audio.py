"""Microphone capture to an in-memory WAV clip.

Design notes for study:
- Push-to-talk: recording runs until the owner stops it or `max_seconds` passes. There is
  no always-on listening and no wake word on the Mac.
- The audio is kept in memory only. Nothing here writes a file.
- `sounddevice` (PortAudio) is an optional dependency (`uv sync --extra voice`). It is
  imported lazily so FIDO still starts, and every test still runs, without it.
- macOS asks for microphone permission the first time, for the app that runs FIDO
  (Terminal, iTerm, the Claude app...). If denied, the stream records silence or fails.
"""

from __future__ import annotations

import io
import threading
import wave
from typing import Protocol

from fido.core.contracts import AudioClip

SAMPLE_RATE = 16_000  # Gemini downsamples audio to 16 kHz anyway; smaller uploads
CHANNELS = 1
SAMPLE_WIDTH = 2  # int16


class VoiceUnavailable(Exception):
    """Voice hardware or the optional dependency is missing."""


class Recorder(Protocol):
    def record(self, stop: threading.Event, max_seconds: float) -> AudioClip | None: ...


def pcm_to_clip(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> AudioClip | None:
    """Wrap raw int16 mono PCM in a WAV container. Returns None for an empty recording."""
    frames = len(pcm) // SAMPLE_WIDTH
    if frames < sample_rate // 10:  # under 0.1 s: treat as nothing recorded
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(sample_rate)
        w.writeframes(pcm[: frames * SAMPLE_WIDTH])
    return AudioClip(wav=buf.getvalue(), seconds=frames / sample_rate, sample_rate=sample_rate)


def peak_level(pcm: bytes) -> int:
    """Highest absolute int16 sample (0-32767): a quick 'was anything heard?' check."""
    import array

    samples = array.array("h", pcm[: len(pcm) // 2 * 2])
    return max((abs(s) for s in samples), default=0)


class MicRecorder:
    """Default input device via sounddevice, 16 kHz mono int16."""

    def __init__(self) -> None:
        try:
            import sounddevice  # noqa: F401  (checked here so /talk can explain what is missing)
        except (ImportError, OSError) as exc:
            raise VoiceUnavailable(
                "voice needs the optional 'sounddevice' package: run `uv sync --extra voice`"
            ) from exc
        self.last_peak = 0

    def record(self, stop: threading.Event, max_seconds: float) -> AudioClip | None:
        import sounddevice as sd

        chunks: list[bytes] = []
        limit = int(max_seconds * SAMPLE_RATE * SAMPLE_WIDTH)
        try:
            with sd.RawInputStream(
                samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="int16", blocksize=1600
            ) as stream:
                total = 0
                while not stop.is_set() and total < limit:
                    data, _overflowed = stream.read(1600)  # 0.1 s
                    chunks.append(bytes(data))
                    total += len(data)
        except sd.PortAudioError as exc:
            raise VoiceUnavailable(f"microphone error: {exc}") from exc
        pcm = b"".join(chunks)[:limit]
        self.last_peak = peak_level(pcm)
        return pcm_to_clip(pcm)
