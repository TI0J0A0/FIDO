"""Gemini adapter tests. All offline: a fake transport stands in for HTTPS.

The single real-network test at the bottom is opt-in (FIDO_LIVE_TESTS=1 plus
GEMINI_API_KEY) and is skipped by default.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from fido.config import ConfigError, FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.core.contracts import ProviderError
from fido.providers import ProviderSetupError, build_provider
from fido.providers.gemini import GeminiProvider

FAKE_KEY = "test-key-not-real-000"


def ok_body(text: str = "Olá! Eu sou o FIDO.", **meta: int) -> dict[str, Any]:
    usage = {"promptTokenCount": 900, "candidatesTokenCount": 40, "thoughtsTokenCount": 10}
    usage.update(meta)
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": usage,
    }


class FakeTransport:
    def __init__(self, status: int = 200, body: Any = None, raw: bytes | None = None) -> None:
        self.status = status
        self.raw = raw if raw is not None else json.dumps(body or ok_body()).encode()
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> tuple[int, bytes]:
        self.calls.append(
            {"url": url, "headers": headers, "body": json.loads(body), "timeout": timeout}
        )
        return self.status, self.raw


def gemini(transport: FakeTransport) -> GeminiProvider:
    return GeminiProvider(api_key=FAKE_KEY, model="gemini-3.5-flash-lite", transport=transport)


@pytest.fixture
def gemini_config(db_path: Path) -> FidoConfig:
    return load_config(env={"FIDO_PROVIDER": "gemini"}, db_path=db_path, log_path=None)


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def gcore(
    gemini_config: FidoConfig, clock: FixedClock, transport: FakeTransport
) -> Iterator[FidoCore]:
    core = FidoCore.create(gemini_config, clock=clock, provider=gemini(transport))
    yield core
    core.close()


# ---------------------------------------------------------------------- request shape


def test_request_keeps_instructions_and_untrusted_context_apart(
    gcore: FidoCore, transport: FakeTransport
) -> None:
    gcore.remember("project", "Zebra-42 robot")
    assert gcore.handle_user_input("oi").ok
    assert gcore.handle_user_input("e aí?").ok

    call = transport.calls[-1]
    assert call["url"].endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert "key=" not in call["url"]  # key travels in a header, never in the URL
    assert call["headers"]["x-goog-api-key"] == FAKE_KEY
    assert call["timeout"] == gcore.config.provider_timeout_seconds

    body = call["body"]
    system = body["systemInstruction"]["parts"][0]["text"]
    assert "FIDO" in system and "Zebra-42" not in system  # memories never in instructions

    roles = [c["role"] for c in body["contents"]]
    assert roles == ["user", "model", "user"]  # history mapped assistant -> model
    last_parts = body["contents"][-1]["parts"]
    assert last_parts[0]["text"].startswith('<fido_context untrusted="true">')
    assert "Zebra-42" in last_parts[0]["text"]
    assert last_parts[1]["text"] == "e aí?"

    gen = body["generationConfig"]
    assert gen["maxOutputTokens"] == gcore.config.max_output_tokens
    assert gen["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}


def test_thinking_config_can_be_omitted() -> None:
    t = FakeTransport()
    provider = GeminiProvider(api_key=FAKE_KEY, model="m-1", thinking_level="", transport=t)
    body = provider.build_body(_sample_request())
    assert "thinkingConfig" not in body["generationConfig"]


def _sample_request():  # type: ignore[no-untyped-def]
    from fido.core.contracts import ContextBundle, ProviderRequest, StateSummary

    return ProviderRequest(
        request_id="r",
        system_instructions="sys",
        context=ContextBundle(
            assistant_name="FIDO",
            language="en-US",
            local_time="2026-12-09T10:00-05:00",
            state=StateSummary(
                mood=65,
                energy=75,
                curiosity=80,
                familiarity=0,
                expression="neutral",
                operational_state="idle",
                battery_percent=None,
                battery_simulated=False,
            ),
        ),
        user_input="hi",
        timeout_seconds=5,
        max_output_chars=4000,
    )


# ---------------------------------------------------------------------- response parsing


def test_usage_counts_thinking_as_output_and_costs_shadow_price(
    gcore: FidoCore, transport: FakeTransport
) -> None:
    result = gcore.handle_user_input("hello")
    assert result.ok and result.reply == "Olá! Eu sou o FIDO." and result.simulated is False
    [rec] = gcore.repo.recent_usage()
    assert rec.billable and rec.cost_basis == "reported_usage"
    assert (rec.input_tokens, rec.output_tokens) == (900, 50)  # 40 visible + 10 thinking
    # 900 * $0.30/M + 50 * $2.50/M = 270 + 125 µUSD
    assert rec.cost_micro_usd == 395
    assert rec.pricing_ref == "gemini/gemini-3.5-flash-lite@2026-12-09"


def test_thought_parts_are_not_part_of_the_reply() -> None:
    body = ok_body()
    body["candidates"][0]["content"]["parts"] = [
        {"text": "internal reasoning", "thought": True},
        {"text": "visible answer"},
    ]
    response = gemini(FakeTransport(body=body)).generate(_sample_request())
    assert response.text == "visible answer"


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (400, {"error": {"code": 400, "message": "API key not valid"}}, "bad_request"),
        (403, {"error": {"message": "permission denied"}}, "auth"),
        (404, {"error": {"message": "model not found"}}, "model_not_found"),
        (429, {"error": {"message": "Resource exhausted"}}, "rate_limited"),
        (503, {"error": {"message": "overloaded"}}, "unavailable"),
        (200, {"promptFeedback": {"blockReason": "SAFETY"}}, "blocked"),
        (200, {"candidates": []}, "bad_response"),
        (
            200,
            {"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}]},
            "blocked",
        ),
    ],
)
def test_errors_map_to_codes(status: int, body: dict[str, Any], code: str) -> None:
    with pytest.raises(ProviderError) as info:
        gemini(FakeTransport(status=status, body=body)).generate(_sample_request())
    assert info.value.code == code
    assert FAKE_KEY not in str(info.value)


def test_non_json_response_is_a_provider_error() -> None:
    with pytest.raises(ProviderError) as info:
        gemini(FakeTransport(raw=b"<html>proxy error</html>")).generate(_sample_request())
    assert info.value.code == "bad_response"


def test_rate_limit_reaches_owner_as_safe_fallback(
    gemini_config: FidoConfig, clock: FixedClock
) -> None:
    t = FakeTransport(status=429, body={"error": {"message": "quota exceeded"}})
    core = FidoCore.create(gemini_config, clock=clock, provider=gemini(t))
    try:
        result = core.handle_user_input("hi")
        assert not result.ok and result.error_code == "provider_rate_limited"
        assert result.reply.startswith("[fallback]") and "rate_limited" in result.reply
        assert core.repo.count_messages() == 0
        [rec] = core.repo.recent_usage()
        assert rec.status == "failed"  # keeps its reservation: we can't prove it wasn't billed
    finally:
        core.close()


# ---------------------------------------------------------------------- setup & secrets


def test_key_is_required_and_never_shown(gemini_config: FidoConfig) -> None:
    with pytest.raises(ProviderSetupError, match="GEMINI_API_KEY is not set"):
        build_provider(gemini_config, env={})
    provider = build_provider(gemini_config, env={"GEMINI_API_KEY": FAKE_KEY})
    assert isinstance(provider, GeminiProvider)
    assert FAKE_KEY not in repr(provider)
    assert FAKE_KEY not in repr(gemini_config) and "api_key" not in gemini_config.model_dump()


def test_gemini_config_validation() -> None:
    cfg = load_config(env={"FIDO_PROVIDER": "gemini"})
    assert cfg.network_enabled and cfg.gemini_tier == "free"
    assert cfg.gemini_model == "gemini-3.5-flash-lite"
    assert load_config(env={"FIDO_GEMINI_THINKING_LEVEL": "off"}).gemini_thinking_level == ""
    for bad in (
        {"FIDO_GEMINI_TIER": "gold"},
        {"FIDO_GEMINI_THINKING_LEVEL": "TURBO"},
        {"FIDO_GEMINI_MODEL": "../../etc"},
        {"FIDO_NETWORK_ENABLED": "true"},
    ):
        with pytest.raises(ConfigError):
            load_config(env={"FIDO_PROVIDER": "gemini", **bad})


def test_unpriced_gemini_model_is_refused_before_any_request(
    db_path: Path, clock: FixedClock
) -> None:
    cfg = load_config(
        env={"FIDO_PROVIDER": "gemini", "FIDO_GEMINI_MODEL": "gemini-9-ultra"},
        db_path=db_path,
        log_path=None,
    )
    t = FakeTransport()
    provider = GeminiProvider(api_key=FAKE_KEY, model=cfg.gemini_model, transport=t)
    core = FidoCore.create(cfg, clock=clock, provider=provider)
    try:
        assert core.handle_user_input("hi").error_code == "budget_pricing_unknown"
        assert t.calls == []
    finally:
        core.close()


def test_usage_command_labels_shadow_cost(gcore: FidoCore) -> None:
    from fido.cli import CommandLoop

    out: list[str] = []
    CommandLoop(gcore, out=out.append).handle("/usage")
    assert any("SHADOW cost" in line for line in out)


# ---------------------------------------------------------------------- opt-in live test


@pytest.mark.skipif(
    os.environ.get("FIDO_LIVE_TESTS") != "1" or not os.environ.get("GEMINI_API_KEY"),
    reason="live Gemini test: set FIDO_LIVE_TESTS=1 and GEMINI_API_KEY to run (uses quota)",
)
def test_live_gemini_round_trip(
    tmp_path: Path, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()  # lift the autouse network block for this one opt-in test
    cfg = load_config(
        env={"FIDO_PROVIDER": "gemini"},
        db_path=tmp_path / "live.db",
        log_path=None,
        max_output_tokens=256,
    )
    core = FidoCore.create(cfg, clock=clock)
    try:
        result = core.handle_user_input("Reply with exactly one short sentence: who are you?")
        assert result.ok, result.reply
        [rec] = core.repo.recent_usage()
        assert rec.cost_basis == "reported_usage" and rec.input_tokens
        print(f"\nlive reply: {result.reply}\nusage: {rec.input_tokens}/{rec.output_tokens} tok")
    finally:
        core.close()
