"""Device gateway: a small authenticated HTTP API for the board (docs/gateway.md).

Design notes for study:
- Off by default. `fido --gateway` starts it on loopback; the board reaches it over the
  internet through Tailscale Funnel, which terminates TLS on this Mac (D34). Setting
  `FIDO_GATEWAY_HOST=0.0.0.0` instead exposes plain HTTP on the LAN.
- Every request except /v1/health needs `Authorization: Bearer <device token>`. The token
  lives in the macOS Keychain (`fido-device-token`) and in the board's git-ignored sdkconfig.
  It is compared with hmac.compare_digest (constant time).
- The server itself speaks plain HTTP; HTTPS comes from Funnel. On the LAN alternative the
  token and audio are readable by anyone on that network.
- One request at a time (HTTPServer, not threaded): FidoCore and SQLite are used from a
  single thread, and a voice turn is slow anyway.
- The board is a body, not a brain: it sends audio and measured facts; the Core decides the
  reply, the expression, and the operational state.

Endpoints:
  GET  /v1/health  -> {"ok": true}
  POST /v1/voice   body: WAV (16 kHz mono 16-bit, <= FIDO_VOICE_MAX_SECONDS)
                   200 -> WAV reply audio; headers X-Fido-Expression, X-Fido-State,
                          X-Fido-Transcript and X-Fido-Reply (percent-encoded UTF-8)
                   4xx/5xx -> JSON {"error": code, "message": ...}
  POST /v1/events  body: one device event JSON (the firmware's FIDO_EVT object)
  GET  /v1/visual  -> {"operational_state", "expression"}
  GET  /v1/status   -> diagnostics: uptime, counts, last error, spend vs. caps (D40)
  GET  /v1/sync     -> {"epoch", "utc_offset", "event"} (the board's clock and sky, D39; date
                       event for the world: "birthday", "christmas" or "", D47)
  POST /v1/reminder body {"id": n} -> spoken reminder of a finished timer (D39)
  POST /v1/topic    body {"reason": "pet" | "wake"} -> FIDO speaks first, or 204 (D39)
All audio replies are ADPCM when the request has Accept: audio/x-fido-adpcm (D37).
"""

from __future__ import annotations

import array
import hmac
import io
import json
import time
import wave
from collections import deque
from collections.abc import Callable
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import quote

from pydantic import ValidationError

from fido import __version__
from fido.core.agent import FidoCore
from fido.core.commands import CommandMatch, DeviceCommand, match_command
from fido.core.contracts import AudioClip, Language
from fido.core.events import EventSource, EventType, new_event
from fido.core.personality import InvalidEventError
from fido.gateway import adpcm
from fido.observability import log_event
from fido.voice.speech import say_to_wav, speakable

MAX_BODY_BYTES = 1_000_000
# The gateway is single-threaded and reachable from the internet through Funnel (D40): a client
# that connects and goes silent must not freeze it, so every socket read has a deadline.
SOCKET_TIMEOUT_SECONDS = 15
# Wrong tokens: after this many in a minute, answer 429 without checking (scanners, guessing).
UNAUTHORIZED_PER_MINUTE = 10
DEVICE_EVENTS = {
    EventType.DEVICE_BATTERY_UPDATED.value,
    EventType.DEVICE_CHARGING_STARTED.value,
    EventType.DEVICE_CHARGING_STOPPED.value,
    EventType.DEVICE_IDLE.value,  # sleeping (D36)
    EventType.DEVICE_WOKE.value,  # woken by a tap on the screen
    EventType.DEVICE_PETTED.value,  # stroke on the head (mood/familiarity, with a cooldown)
}



def date_event(day: date, birthday: str | None) -> str:
    """The board's world event for a local date (D47): the owner's birthday wins, then the
    Christmas season (December 1-25). "" for an ordinary day."""
    if birthday and day.strftime("%m-%d") == birthday:
        return "birthday"
    if day.month == 12 and day.day <= 25:
        return "christmas"
    return ""

class Reply:
    def __init__(
        self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None
    ):
        self.status, self.body, self.content_type = status, body, content_type
        self.headers = headers or {}


def json_reply(status: int, data: dict[str, Any]) -> Reply:
    return Reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")


def error(status: int, code: str, message: str = "") -> Reply:
    return json_reply(status, {"error": code, "message": message})


DEVICE_RATE = 16_000  # the board runs mic and speaker together at 16 kHz (shared I2S bus)


def audio_reply(wav: bytes, headers: dict[str, str], accept: str | None) -> Reply:
    """16 kHz WAV reply, sent as ADPCM when the client accepts it (D37)."""
    if adpcm.MIME in (accept or ""):
        with wave.open(io.BytesIO(wav)) as w:
            pcm = w.readframes(w.getnframes())
        return Reply(200, adpcm.encode(pcm), adpcm.MIME, headers)
    return Reply(200, wav, "audio/wav", headers)


def pcm_wav(pcm: bytes, rate: int) -> bytes:
    """Wrap 16-bit mono PCM in a WAV header."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def to_device_wav(wav: bytes, rate: int = DEVICE_RATE) -> bytes:
    """Convert any 16-bit WAV to mono at `rate` (linear interpolation), so the board can play
    it without resampling. Pure stdlib: replies are a few seconds long."""
    with wave.open(io.BytesIO(wav)) as w:
        src_rate, channels, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError("expected 16-bit audio")
    samples = array.array("h", frames[: len(frames) // 2 * 2])
    if channels > 1:  # keep the first channel
        samples = samples[::channels]
    if src_rate != rate and len(samples) > 1:
        n_out = max(1, len(samples) * rate // src_rate)
        step = (len(samples) - 1) / max(1, n_out - 1)
        out = array.array("h", bytes(2 * n_out))
        for i in range(n_out):
            pos = i * step
            j = int(pos)
            frac = pos - j
            nxt = samples[j + 1] if j + 1 < len(samples) else samples[j]
            out[i] = int(samples[j] + (nxt - samples[j]) * frac)
        samples = out
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def clip_from_wav(data: bytes) -> AudioClip:
    with wave.open(io.BytesIO(data)) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError("expected mono 16-bit WAV")
        seconds = w.getnframes() / float(w.getframerate())
        rate = w.getframerate()
    return AudioClip(wav=data, seconds=seconds, sample_rate=rate)


class Gateway:
    """Request handling without sockets, so it is easy to test."""

    def __init__(
        self,
        core: FidoCore,
        token: str,
        local_tts: Callable[[str, Language], bytes | None] = say_to_wav,
    ) -> None:
        if len(token) < 32:
            raise ValueError("device token must be at least 32 characters")
        self.core = core
        self._token = token.encode("utf-8")
        self._local_tts = local_tts
        # Reminder texts by timer id (D39): the board counts down and asks for the text at the end.
        # In memory only; after a gateway restart the board gets a generic "timer done".
        self._reminders: dict[int, tuple[str, Language]] = {}
        self._next_timer_id = 1
        # Diagnostics for GET /v1/status (D40): counts only, never bodies or tokens.
        self._started = time.monotonic()
        self._counts = {"requests": 0, "unauthorized": 0, "throttled": 0, "errors": 0}
        self._last_error: str | None = None
        self._last_timing: str | None = None
        self._unauthorized_at: deque[float] = deque()

    def authorized(self, header: str | None) -> bool:
        if not header or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].strip().encode("utf-8"), self._token)

    def handle(
        self,
        method: str,
        path: str,
        auth: str | None,
        body: bytes,
        *,
        content_type: str | None = None,
        accept: str | None = None,
    ) -> Reply:
        self._counts["requests"] += 1
        if method == "GET" and path == "/v1/health":
            return json_reply(200, {"ok": True})
        if not self.authorized(auth):
            # The owner's token always passes (a flood of bad tokens must not lock the board out);
            # bad tokens get 429 once they exceed the per-minute allowance.
            now = time.monotonic()
            while self._unauthorized_at and now - self._unauthorized_at[0] > 60:
                self._unauthorized_at.popleft()
            if len(self._unauthorized_at) >= UNAUTHORIZED_PER_MINUTE:
                self._counts["throttled"] += 1
                return error(429, "too_many_unauthorized", "slow down")
            self._unauthorized_at.append(now)
            self._counts["unauthorized"] += 1
            log_event("gateway.unauthorized", path=path)
            return error(401, "unauthorized")
        if method == "GET" and path == "/v1/status":
            return self.status()
        if method == "POST" and path == "/v1/voice":
            return self.voice(body, content_type=content_type, accept=accept)
        if method == "POST" and path == "/v1/events":
            return self.event(body)
        if method == "GET" and path == "/v1/sync":
            return self.sync()
        if method == "POST" and path == "/v1/reminder":
            return self.reminder(body, accept=accept)
        if method == "POST" and path == "/v1/topic":
            return self.topic(body, accept=accept)
        if method == "GET" and path == "/v1/visual":
            v = self.core.snapshot().visual
            return json_reply(
                200,
                {"operational_state": v.operational_state.value, "expression": v.expression.value},
            )
        return error(404, "not_found")

    # ------------------------------------------------------------------ voice

    def voice(
        self, body: bytes, *, content_type: str | None = None, accept: str | None = None
    ) -> Reply:
        """Body: WAV, or IMA ADPCM (16 kHz mono) when Content-Type is audio/x-fido-adpcm. The reply
        is ADPCM when the client accepts it (4x fewer bytes over slow links, D37), else WAV."""
        try:
            if (content_type or "").startswith(adpcm.MIME):
                body = pcm_wav(adpcm.decode(body), DEVICE_RATE)
            clip = clip_from_wav(body)
        except (wave.Error, EOFError, ValueError, ValidationError) as exc:
            return error(400, "bad_audio", str(exc)[:200])
        t0 = time.perf_counter()
        transcript = self.core.transcribe(clip)
        t1 = time.perf_counter()
        if not transcript.ok:
            status = (
                429
                if (transcript.error_code or "").startswith(("budget", "voice_session"))
                else 422
            )
            return error(
                status, transcript.error_code or "transcription_failed", transcript.message
            )
        command = match_command(transcript.text, transcript.language)
        if command is not None:
            return self._command_reply(command, transcript.text, (t1 - t0) * 1000, accept)
        result = self.core.handle_user_input(transcript.text, spoken=True)
        t2 = time.perf_counter()
        notice = self.core.budget_notice(result.language)  # spoken after the reply (D38)
        spoken_text = f"{result.reply} {notice}" if notice else result.reply
        audio = self.speech(spoken_text, result.language)
        t3 = time.perf_counter()
        if audio is None:
            return error(502, "tts_failed", "reply was produced but could not be spoken")
        try:
            audio = to_device_wav(audio)
        except (wave.Error, EOFError, ValueError):
            return error(502, "tts_failed", "reply audio could not be converted")
        # Stage times in ms: speech-to-text, reply (incl. tool rounds), text-to-speech.
        ms = [round((b - a) * 1000) for a, b in ((t0, t1), (t1, t2), (t2, t3))]
        timing = f"stt={ms[0]} reply={ms[1]} tts={ms[2]}"
        self._last_timing = timing
        headers = {
            "X-Fido-Expression": str(result.expression),
            "X-Fido-State": str(result.operational_state),
            "X-Fido-Ok": "1" if result.ok else "0",
            "X-Fido-Transcript": quote(transcript.text[:300]),
            "X-Fido-Reply": quote(result.reply[:300]),
            "X-Fido-Timing": timing,
        }
        log_event(
            "gateway.voice",
            ok=result.ok,
            seconds=round(clip.seconds, 1),
            audio_bytes=len(audio),
            timing_ms=timing,
        )
        return audio_reply(audio, headers, accept)

    def _command_reply(
        self, command: CommandMatch, transcript: str, stt_ms: float, accept: str | None = None
    ) -> Reply:
        """A device command: no model. The board acts and plays a chime (D36). A timer also gets a
        spoken confirmation, so the owner hears what FIDO understood (D39)."""
        visual = self.core.apply_command(command)
        language = self.core.identity.languages.default
        extra: dict[str, str] = {}
        audio: bytes | None = None
        if command.command is DeviceCommand.TIMER and command.seconds and command.reminder:
            timer_id = self._next_timer_id
            self._next_timer_id += 1
            self._reminders[timer_id] = (command.reminder, language)
            extra["X-Fido-Timer"] = f"{timer_id},{command.seconds}"
            audio = self._device_speech(command.confirmation, language)
        headers = {
            "X-Fido-Command": str(command.command),
            "X-Fido-Expression": str(visual.expression),
            "X-Fido-State": str(visual.operational_state),
            "X-Fido-Ok": "1",
            "X-Fido-Transcript": quote(transcript[:300]),
            "X-Fido-Reply": quote(command.confirmation),
            "X-Fido-Timing": f"stt={round(stt_ms)} reply=0 tts=0",
            **extra,
        }
        log_event("gateway.command", command=str(command.command), stt_ms=round(stt_ms))
        if audio is None:
            return Reply(200, b"", "audio/wav", headers)
        return audio_reply(audio, headers, accept)

    def _device_speech(self, text: str, language: Language) -> bytes | None:
        """Text -> 16 kHz mono WAV for the board, or None."""
        spoken = self.speech(text, language)
        if spoken is None:
            return None
        try:
            return to_device_wav(spoken)
        except (wave.Error, EOFError, ValueError):
            return None

    # ------------------------------------------------------------------ board extras (D39)

    def record_error(self, code: str) -> None:
        self._counts["errors"] += 1
        self._last_error = code

    def status(self) -> Reply:
        """Authenticated diagnostics (D40): uptime, request counts, last error, last voice timing,
        spend vs. caps. Nothing personal: no transcripts, memories, or tokens."""
        usage = self.core.usage_summary(limit=0)
        return json_reply(
            200,
            {
                "version": __version__,
                "uptime_s": round(time.monotonic() - self._started),
                "provider": self.core.provider.name,
                "counts": dict(self._counts),
                "last_error": self._last_error,
                "last_voice_timing": self._last_timing,
                "spend_micro_usd": {"today": usage.today_micro, "month": usage.month_micro},
                "limits_micro_usd": {
                    "day": usage.limits.daily_micro,
                    "month": usage.limits.monthly_micro,
                },
                "calls_today": usage.calls_today,
            },
        )

    def sync(self) -> Reply:
        """Clock for the board: Unix time, the owner's UTC offset (time-of-day sky, clock) and
        today's date event (D47)."""
        now = self.core.clock.now()
        local = now.astimezone(self.core.timezone)
        offset = local.utcoffset()
        return json_reply(
            200,
            {
                "epoch": int(now.timestamp()),
                "utc_offset": int(offset.total_seconds() if offset else 0),
                "event": date_event(local.date(), self.core.config.owner_birthday),
            },
        )

    def reminder(self, body: bytes, *, accept: str | None = None) -> Reply:
        """Speak the reminder of a finished timer: body {"id": n}."""
        try:
            timer_id = int(json.loads(body.decode("utf-8") or "{}").get("id", 0))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
            return error(400, "bad_request", 'expected {"id": <timer id>}')
        language = self.core.identity.languages.default
        text, language = self._reminders.pop(
            timer_id,
            (
                "Ei! Seu timer acabou!" if language == "pt-BR" else "Hey! Your timer is done!",
                language,
            ),
        )
        audio = self._device_speech(text, language)
        if audio is None:
            return error(502, "tts_failed", "reminder could not be spoken")
        log_event("gateway.reminder", timer_id=timer_id)
        return audio_reply(audio, {"X-Fido-Reply": quote(text)}, accept)

    def topic(self, body: bytes, *, accept: str | None = None) -> Reply:
        """FIDO speaks first (D39): body {"reason": "pet" | "wake"}. 204 when it is not the
        moment (rate limit, resting, quiet hours); nothing is spent then."""
        try:
            reason = str(json.loads(body.decode("utf-8") or "{}").get("reason", ""))
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            return error(400, "bad_request", 'expected {"reason": "pet" | "wake"}')
        result = self.core.start_topic(reason)
        if result is None or not result.ok:
            return Reply(204, b"", "text/plain")
        notice = self.core.budget_notice(result.language)
        audio = self._device_speech(
            f"{result.reply} {notice}" if notice else result.reply, result.language
        )
        if audio is None:
            return Reply(204, b"", "text/plain")
        headers = {
            "X-Fido-Expression": str(result.expression),
            "X-Fido-State": str(result.operational_state),
            "X-Fido-Ok": "1",
            "X-Fido-Reply": quote(result.reply[:300]),
        }
        return audio_reply(audio, headers, accept)

    def speech(self, text: str, language: Language) -> bytes | None:
        text = speakable(text)
        if not text:
            return None
        if self.core.config.voice_tts == "gemini":
            result = self.core.synthesize(text, language)
            if result.ok and result.audio is not None:
                return result.audio.wav
            log_event("gateway.tts_fallback", error=result.error_code)
        return self._local_tts(text, language)

    # ------------------------------------------------------------------ events

    def event(self, body: bytes) -> Reply:
        try:
            data = json.loads(body.decode("utf-8"))
            etype = str(data["type"])
            payload = data.get("payload") or {}
            if not isinstance(payload, dict):
                raise ValueError("payload must be an object")
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, ValueError) as exc:
            return error(400, "bad_event", str(exc)[:200])
        if etype not in DEVICE_EVENTS:
            # e.g. device.touched: accepted (the board may send it) but not part of the Core yet.
            return json_reply(
                202, {"accepted": False, "reason": "event type not handled by the Core"}
            )
        try:
            event = new_event(EventType(etype), EventSource.DEVICE, self.core.clock.now(), payload)
            outcome = self.core.submit_event(event)
        except (InvalidEventError, ValidationError, ValueError) as exc:
            return error(400, "bad_event", str(exc)[:200])
        v = self.core.snapshot().visual
        return json_reply(
            200,
            {
                "applied": outcome.applied,
                "operational_state": v.operational_state.value,
                "expression": v.expression.value,
            },
        )


def make_handler(gateway: Gateway) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FIDO-gateway/1"
        timeout = SOCKET_TIMEOUT_SECONDS  # applied to the socket in setup() (D40)

        def _respond(self, reply: Reply) -> None:
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            for k, v in reply.headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(reply.body)

        def _dispatch(self, method: str) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                self._respond(error(400, "bad_length"))
                return
            if length > MAX_BODY_BYTES:
                self._respond(error(413, "too_large", f"max {MAX_BODY_BYTES} bytes"))
                return
            try:
                body = self.rfile.read(length) if length else b""
            except (TimeoutError, ConnectionError):
                gateway.record_error("client_timeout")
                self.close_connection = True
                return  # slow or vanished client: drop it, serve the next one
            if len(body) < length:
                gateway.record_error("short_body")
                self.close_connection = True
                return
            path = self.path.split("?", 1)[0]
            try:
                reply = gateway.handle(
                    method,
                    path,
                    self.headers.get("Authorization"),
                    body,
                    content_type=self.headers.get("Content-Type"),
                    accept=self.headers.get("Accept"),
                )
            except Exception as exc:  # never crash the gateway on one bad request
                log_event("gateway.error", error_type=type(exc).__name__)
                gateway.record_error(type(exc).__name__)
                reply = error(500, "internal_error")
            self._respond(reply)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def log_message(self, format: str, *args: Any) -> None:
            # Access log without headers (the token must never be printed).
            print(f"[gateway] {self.address_string()} {format % args}")

    return Handler


def serve(gateway: Gateway, host: str, port: int) -> None:
    httpd = HTTPServer((host, port), make_handler(gateway))
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
