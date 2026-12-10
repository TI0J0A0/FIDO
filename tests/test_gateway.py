from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer
from typing import Any
from urllib.parse import unquote

import pytest

from fido.config import FidoConfig
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.gateway.server import Gateway, make_handler
from tests.test_voice import CLIP, VoiceProvider, make_core

TOKEN = "t" * 40
AUTH = f"Bearer {TOKEN}"


def fake_tts(text: str, language: str) -> bytes:
    return CLIP.wav


@pytest.fixture
def gw(config: FidoConfig, clock: FixedClock) -> Any:
    core = make_core(config, clock, VoiceProvider())
    yield Gateway(core, TOKEN, local_tts=fake_tts)
    core.close()


def test_token_rules(gw: Gateway, core: FidoCore) -> None:
    with pytest.raises(ValueError):
        Gateway(core, "short")
    assert gw.handle("GET", "/v1/health", None, b"").status == 200
    for auth in (None, "Bearer wrong", TOKEN, f"Basic {TOKEN}"):
        assert gw.handle("GET", "/v1/visual", auth, b"").status == 401
    assert gw.handle("GET", "/v1/visual", AUTH, b"").status == 200
    assert gw.handle("GET", "/nope", AUTH, b"").status == 404


def test_voice_turn_returns_audio_and_face(gw: Gateway) -> None:
    reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
    assert reply.status == 200 and reply.content_type == "audio/wav"
    assert reply.body[:4] == b"RIFF"
    assert unquote(reply.headers["X-Fido-Transcript"]) == "olá fido"
    assert unquote(reply.headers["X-Fido-Reply"]) == "oi! sou o FIDO"
    assert reply.headers["X-Fido-State"] == "idle"
    assert len(gw.core.repo.recent_messages(gw.core.session_id, 10)) == 2


def test_voice_rejects_bad_audio_and_reports_no_speech(
    config: FidoConfig, clock: FixedClock
) -> None:
    from fido.core.contracts import NO_SPEECH

    core = make_core(config, clock, VoiceProvider(transcript=NO_SPEECH))
    try:
        gw = Gateway(core, TOKEN, local_tts=fake_tts)
        assert gw.handle("POST", "/v1/voice", AUTH, b"not a wav").status == 400
        reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
        assert reply.status == 422 and json.loads(reply.body)["error"] == "no_speech"
        assert core.repo.recent_messages(core.session_id, 10) == []
    finally:
        core.close()


def test_device_events_reach_the_core_as_real_telemetry(gw: Gateway) -> None:
    evt = {"type": "device.charging_started", "source": "device", "payload": {}}
    reply = gw.handle("POST", "/v1/events", AUTH, json.dumps(evt).encode())
    data = json.loads(reply.body)
    assert reply.status == 200 and data["applied"] and data["operational_state"] == "charging"
    battery = {"type": "device.battery_updated", "payload": {"level_percent": None}}
    assert gw.handle("POST", "/v1/events", AUTH, json.dumps(battery).encode()).status == 200
    touched = {"type": "device.touched", "payload": {"region": "head", "gesture": "tap"}}
    assert gw.handle("POST", "/v1/events", AUTH, json.dumps(touched).encode()).status == 202
    bad = {"type": "device.battery_updated", "payload": {"level_percent": 140}}
    assert gw.handle("POST", "/v1/events", AUTH, json.dumps(bad).encode()).status == 400
    assert gw.handle("POST", "/v1/events", AUTH, b"{oops").status == 400


def test_real_http_round_trip_and_size_limit(gw: Gateway) -> None:
    # Like production, the server runs on the thread that owns FidoCore (SQLite is
    # single-thread); the client runs on a helper thread.
    httpd = HTTPServer(("127.0.0.1", 0), make_handler(gw))
    port = httpd.server_address[1]
    results: dict[str, Any] = {}

    def client() -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/voice",
            data=CLIP.wav,
            headers={"Authorization": AUTH, "Content-Type": "audio/wav"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            results["voice"] = (resp.status, resp.read()[:4], resp.headers["X-Fido-Expression"])
        big = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/voice",
            data=b"x" * 1_000_001,
            headers={"Authorization": AUTH},
        )
        try:
            urllib.request.urlopen(big, timeout=10)
        except urllib.error.HTTPError as exc:
            results["big"] = exc.code
        except OSError as exc:  # the server may close before reading the whole body
            results["big"] = type(exc).__name__

    thread = threading.Thread(target=client, daemon=True)
    thread.start()
    try:
        httpd.timeout = 10
        httpd.handle_request()
        httpd.handle_request()
        thread.join(timeout=10)
    finally:
        httpd.server_close()
    status, magic, expression = results["voice"]
    assert status == 200 and magic == b"RIFF" and expression
    assert results["big"] in (413, "ConnectionResetError", "BrokenPipeError", "URLError")


def test_reply_audio_is_converted_for_the_board() -> None:
    import io
    import wave

    from fido.gateway.server import to_device_wav
    from tests.test_voice import tone_pcm

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:  # 24 kHz stereo, like a cloud TTS reply
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(24_000)
        mono = tone_pcm(1.0)
        import array

        st = array.array("h")
        for s in array.array("h", mono):
            st.extend((s, s))
        w.writeframes(st.tobytes())
    out = to_device_wav(buf.getvalue())
    with wave.open(io.BytesIO(out)) as w:
        assert (w.getnchannels(), w.getframerate()) == (1, 16_000)
        assert abs(w.getnframes() - 16_000 * 16_000 // 24_000) <= 1


def test_adpcm_round_trip_keeps_speech_close() -> None:
    import array
    import math

    from fido.gateway import adpcm

    pcm = array.array(
        "h", (int(8000 * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(16000))
    ).tobytes()
    packed = adpcm.encode(pcm)
    assert len(packed) == len(pcm) // 4  # 4 bits per sample
    back = array.array("h", adpcm.decode(packed, 16000))
    orig = array.array("h", pcm)
    err = sum((a - b) ** 2 for a, b in zip(orig, back, strict=True)) / len(orig)
    power = sum(a * a for a in orig) / len(orig)
    assert 10 * math.log10(power / err) > 20  # > 20 dB SNR on a tone


def test_voice_accepts_and_returns_adpcm(gw: Gateway) -> None:
    import io
    import wave

    from fido.gateway import adpcm

    with wave.open(io.BytesIO(CLIP.wav)) as w:
        pcm = w.readframes(w.getnframes())
    reply = gw.handle(
        "POST",
        "/v1/voice",
        AUTH,
        adpcm.encode(pcm),
        content_type=adpcm.MIME,
        accept=adpcm.MIME,
    )
    assert reply.status == 200 and reply.content_type == adpcm.MIME
    assert reply.body[:4] != b"RIFF" and len(reply.body) > 100
    wav_reply = gw.handle("POST", "/v1/voice", AUTH, CLIP.wav)
    assert wav_reply.body[:4] == b"RIFF"  # clients that do not ask still get WAV
