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

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from fido.core.contracts import (
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    Role,
    ToolCall,
    Usage,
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
        transport: Transport | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Gemini API key is empty")
        self._api_key = api_key.strip()
        self.model = model
        self.thinking_level = thinking_level
        self.temperature = temperature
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

    # ------------------------------------------------------------------ response

    def parse(self, status: int, raw: bytes) -> ProviderResponse:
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
