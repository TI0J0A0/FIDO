"""Gemini text provider over plain HTTPS (stdlib only, no vendor SDK).

Facts used here were read from Google's docs on 2026-12-09 (see docs/providers.md):
- POST https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent
- API key in the `x-goog-api-key` header (never in the URL, so it can't leak into logs)
- usageMetadata: promptTokenCount, candidatesTokenCount, thoughtsTokenCount
- "thinking" tokens are billed as output, so we count them as output tokens

Design notes for study:
- The HTTP call goes through an injectable `transport` function. Tests pass a fake
  one, so the suite never touches the network (conftest also blocks sockets).
- Every failure becomes a ProviderError with a short code (auth, rate_limited...).
  The orchestrator turns it into a safe "[fallback]" reply; nothing is saved.
- The API key lives only in this object, is never logged, and is hidden from repr().
"""

from __future__ import annotations

import base64
import io
import json
import re
import urllib.error
import urllib.request
import wave
from collections.abc import Callable
from typing import Any

from fido.core.contracts import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    Role,
    SpeechRequest,
    SpeechResponse,
    ToolCall,
    TranscriptionRequest,
    Usage,
    transcription_prompt,
)
from fido.core.prompting import render_context

API_ROOT = "https://generativelanguage.googleapis.com/v1beta/models"

# (url, headers, body, timeout_seconds) -> (http_status, response_body)
Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]

_STATUS_CODES = {
    400: "bad_request",
    401: "auth",
    403: "auth",
    404: "model_not_found",
    429: "rate_limited",
}


def urllib_transport(
    url: str, headers: dict[str, str], body: bytes, timeout: float
) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:  # non-2xx still carries a JSON error body
        return exc.code, exc.read()
    except TimeoutError as exc:
        raise ProviderError("request timed out", code="timeout") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise ProviderError("request timed out", code="timeout") from exc
        raise ProviderError(f"network error: {exc.reason}", code="network") from exc


def wav_seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        return w.getnframes() / float(w.getframerate() or 1)


def ensure_wav(audio: bytes, mime: str) -> bytes:
    """Return a WAV container. Raw L16/PCM (e.g. "audio/L16;rate=24000") gets a header."""
    if audio[:4] == b"RIFF":
        try:
            wav_seconds(audio)
        except (wave.Error, EOFError) as exc:
            raise ProviderError("TTS returned a broken WAV", code="bad_response") from exc
        return audio
    match = re.search(r"rate=(\d+)", mime)
    rate = int(match.group(1)) if match else 24_000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio[: len(audio) // 2 * 2])
    return buf.getvalue()


class GeminiProvider:
    name = "gemini"
    billable = True  # free tier still computes a shadow cost at paid rates (D23)

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        thinking_level: str = "MINIMAL",
        temperature: float = 0.7,
        speech_model: str = "gemini-3.8-flash-tts",
        speech_voice: str = "Achird",
        transport: Transport | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Gemini API key is empty")
        self._api_key = api_key.strip()
        self.model = model
        self.thinking_level = thinking_level
        self.temperature = temperature
        self.speech_model = speech_model
        self.speech_voice = speech_voice
        self._transport = transport or urllib_transport

    def __repr__(self) -> str:
        return f"GeminiProvider(model={self.model!r}, api_key=<hidden>)"

    # ------------------------------------------------------------------ request

    def build_body(self, request: ProviderRequest) -> dict[str, Any]:
        contents: list[dict[str, Any]] = [
            {
                "role": "model" if m.role == Role.ASSISTANT else "user",
                "parts": [{"text": m.content}],
            }
            for m in request.history
            if m.role in (Role.USER, Role.ASSISTANT)
        ]
        # Untrusted context and the new message travel together in the final user turn;
        # trusted instructions go in the separate systemInstruction channel.
        contents.append(
            {
                "role": "user",
                "parts": [{"text": render_context(request.context)}, {"text": request.user_input}],
            }
        )
        # Earlier tool rounds of this turn: the model's own turn echoed VERBATIM (it may
        # carry thought signatures), then our results as functionResponse parts.
        for rnd in request.tool_rounds:
            model_parts = list(rnd.model_parts) or [
                {"functionCall": {"name": c.name, "args": c.arguments}} for c in rnd.calls
            ]
            contents.append({"role": "model", "parts": model_parts})
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": r.name,
                                "response": r.output if r.ok else {"error": r.output},
                                **({"id": r.call_id} if r.call_id else {}),
                            }
                        }
                        for r in rnd.results
                    ],
                }
            )
        generation: dict[str, Any] = {
            "maxOutputTokens": request.max_output_tokens,
            "temperature": self.temperature,
        }
        if self.thinking_level:
            generation["thinkingConfig"] = {"thinkingLevel": self.thinking_level}
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": request.system_instructions}]},
            "contents": contents,
            "generationConfig": generation,
        }
        if request.tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            # no-argument tools omit `parameters` entirely
                            **(
                                {"parameters": t.parameters}
                                if t.parameters.get("properties")
                                else {}
                            ),
                        }
                        for t in request.tools
                    ]
                }
            ]
        return body

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        url = f"{API_ROOT}/{self.model}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._api_key}
        body = json.dumps(self.build_body(request)).encode("utf-8")
        status, raw = self._transport(url, headers, body, request.timeout_seconds)
        return self.parse(status, raw)

    # ------------------------------------------------------------------ transcription

    def build_transcription_body(self, request: TranscriptionRequest) -> dict[str, Any]:
        language = "Brazilian Portuguese" if request.language_hint == "pt-BR" else "English"
        generation: dict[str, Any] = {
            "maxOutputTokens": request.max_output_tokens,
            "temperature": 0,
        }
        if self.thinking_level:
            generation["thinkingConfig"] = {"thinkingLevel": self.thinking_level}
        return {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": transcription_prompt(language)},
                        {
                            "inlineData": {
                                "mimeType": "audio/wav",
                                "data": base64.b64encode(request.clip.wav).decode("ascii"),
                            }
                        },
                    ],
                }
            ],
            "generationConfig": generation,
        }

    def transcribe(self, request: TranscriptionRequest) -> ProviderResponse:
        url = f"{API_ROOT}/{self.model}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._api_key}
        body = json.dumps(self.build_transcription_body(request)).encode("utf-8")
        status, raw = self._transport(url, headers, body, request.timeout_seconds)
        return self.parse(status, raw)

    # ------------------------------------------------------------------ speech (TTS)

    def build_speech_body(self, request: SpeechRequest) -> dict[str, Any]:
        # Verified live 2026-12-09: generateContent with responseModalities AUDIO returns one
        # inlineData part, mimeType "audio/wav" (RIFF, 24 kHz mono 16-bit).
        # Gemini TTS takes style as natural language before the text ("Say cheerfully: ...").
        text = f"{request.style}: {request.text}" if request.style else request.text
        return {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.speech_voice}}
                },
            },
        }

    def synthesize(self, request: SpeechRequest) -> SpeechResponse:
        url = f"{API_ROOT}/{self.speech_model}:generateContent"
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._api_key}
        body = json.dumps(self.build_speech_body(request)).encode("utf-8")
        status, raw = self._transport(url, headers, body, request.timeout_seconds)
        data = self._json_or_error(status, raw)
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        inline = next(
            (p["inlineData"] for p in parts if isinstance(p.get("inlineData"), dict)), None
        )
        if inline is None:
            raise ProviderError("no audio in TTS response", code="bad_response")
        try:
            audio = base64.b64decode(inline.get("data", ""), validate=True)
        except (ValueError, TypeError) as exc:
            raise ProviderError("TTS audio is not valid base64", code="bad_response") from exc
        wav = ensure_wav(audio, str(inline.get("mimeType", "")))
        meta = data.get("usageMetadata") or {}
        prompt, output = meta.get("promptTokenCount"), meta.get("candidatesTokenCount")
        return SpeechResponse(
            wav=wav,
            seconds=wav_seconds(wav),
            provider_name=self.name,
            usage=Usage(
                input_tokens=None if prompt is None else int(prompt),
                output_tokens=None if output is None else int(output),
            ),
        )

    # ------------------------------------------------------------------ response

    def _json_or_error(self, status: int, raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError(
                f"HTTP {status}: response is not JSON", code="bad_response"
            ) from exc
        if not isinstance(data, dict):
            raise ProviderError(f"HTTP {status}: unexpected JSON", code="bad_response")
        if status != 200:
            code = _STATUS_CODES.get(status, "unavailable" if status >= 500 else "http_error")
            error = data.get("error")
            detail = error.get("message", "") if isinstance(error, dict) else ""
            raise ProviderError(f"HTTP {status}: {str(detail)[:200]}", code=code)
        return data

    def parse(self, status: int, raw: bytes) -> ProviderResponse:
        data = self._json_or_error(status, raw)

        feedback = data.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            raise ProviderError(f"prompt blocked: {feedback['blockReason']}", code="blocked")

        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError("no candidates in response", code="bad_response")
        first = candidates[0]
        finish = first.get("finishReason", "")
        parts = (first.get("content") or {}).get("parts") or []
        # Skip thought summaries if any are returned; only visible text is the reply.
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        calls = tuple(
            ToolCall(
                name=str(p["functionCall"].get("name", "")),
                arguments=p["functionCall"].get("args") or {},
                call_id=p["functionCall"].get("id"),
                raw=p,
            )
            for p in parts
            if isinstance(p.get("functionCall"), dict)
        )
        if not text and not calls:
            raise ProviderError(f"empty reply (finishReason={finish or 'none'})", code="blocked")

        meta = data.get("usageMetadata") or {}
        prompt = meta.get("promptTokenCount")
        output = meta.get("candidatesTokenCount")
        usage = Usage(
            input_tokens=None
            if prompt is None
            else int(prompt) + int(meta.get("toolUsePromptTokenCount", 0)),
            output_tokens=None
            if output is None
            else int(output) + int(meta.get("thoughtsTokenCount", 0)),
        )
        return ProviderResponse(
            text=text,
            provider_name=self.name,
            simulated=False,
            usage=usage,
            finish_reason=finish,
            tool_calls=calls,
            model_parts=tuple(parts) if calls else (),
        )
