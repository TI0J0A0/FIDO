from __future__ import annotations

import json
import time
from typing import Any

from fido.cli import CommandLoop
from fido.config import FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.core.contracts import (
    ProviderRequest,
    ProviderResponse,
    ToolCall,
    ToolResult,
    ToolRound,
)
from fido.core.tools import (
    NoInput,
    Permission,
    Tool,
    ToolContext,
    ToolInput,
    ToolRegistry,
    default_registry,
)
from tests.test_gemini import FakeTransport, _sample_request, gemini, ok_body

CTX = ToolContext(local_time=lambda: {"local_time": "now"}, fido_state=lambda: {"mood": 1})


class ScriptedProvider:
    """Replays a list of responses and records every request."""

    name = "scripted"
    model = "test-double"
    billable = False

    def __init__(self, *responses: ProviderResponse) -> None:
        self.responses = list(responses)
        self.requests: list[ProviderRequest] = []

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        return self.responses.pop(0)


def call(name: str, **args: Any) -> ProviderResponse:
    return ProviderResponse(
        provider_name="scripted",
        simulated=True,
        tool_calls=(ToolCall(name=name, arguments=args, call_id=f"id-{name}"),),
    )


def text(reply: str) -> ProviderResponse:
    return ProviderResponse(text=reply, provider_name="scripted", simulated=True)


def core_with(config: FidoConfig, clock: FixedClock, provider: object) -> FidoCore:
    return FidoCore.create(config, clock=clock, provider=provider)  # type: ignore[arg-type]


# ---------------------------------------------------------------------- registry


class EchoInput(ToolInput):
    word: str


def test_registry_validates_contains_failures_and_caps_output() -> None:
    def slow(_: ToolContext, __: NoInput) -> dict[str, Any]:
        time.sleep(1)
        return {}

    def boom(_: ToolContext, __: NoInput) -> dict[str, Any]:
        raise RuntimeError("secret detail")

    reg = ToolRegistry(
        [
            Tool("echo", "Echo.", EchoInput, Permission.READ_ONLY, lambda _, a: {"w": a.word}),
            Tool("slow", "Slow.", NoInput, Permission.READ_ONLY, slow, timeout_seconds=0.05),
            Tool("boom", "Boom.", NoInput, Permission.READ_ONLY, boom),
            Tool("big", "Big.", NoInput, Permission.READ_ONLY, lambda _, __: {"x": "y" * 9000}),
        ]
    )
    try:
        assert reg.execute(ToolCall(name="echo", arguments={"word": "hi"}), CTX).output == {
            "w": "hi"
        }
        bad = reg.execute(ToolCall(name="echo", arguments={"word": "hi", "rm": "-rf"}), CTX)
        assert not bad.ok and "invalid arguments" in bad.output["error"]
        assert "unknown tool" in reg.execute(ToolCall(name="shell"), CTX).output["error"]
        assert "timed out" in reg.execute(ToolCall(name="slow"), CTX).output["error"]
        crashed = reg.execute(ToolCall(name="boom"), CTX)
        assert crashed.output == {"error": "tool failed: RuntimeError"}  # no internals leak
        assert reg.execute(ToolCall(name="big"), CTX).output["truncated"] is True
    finally:
        reg.close()


def test_declarations_use_minimal_schema() -> None:
    reg = default_registry()
    try:
        decls = {d.name: d for d in reg.declarations()}
        assert set(decls) == {"local_time", "read_fido_state"}
        assert decls["local_time"].parameters == {"type": "object", "properties": {}}
    finally:
        reg.close()


# ---------------------------------------------------------------------- agent loop


def test_tool_round_then_answer_is_budgeted_per_call(config: FidoConfig, clock: FixedClock) -> None:
    provider = ScriptedProvider(call("local_time"), text("It's evening."))
    core = core_with(config, clock, provider)
    try:
        result = core.handle_user_input("what time is it?")
        assert result.ok and result.reply == "It's evening."
        assert result.source_refs == ("tool:local_time",)
        first, second = provider.requests
        assert {t.name for t in first.tools} == {"local_time", "read_fido_state"}
        [rnd] = second.tool_rounds
        assert rnd.results[0].ok and rnd.results[0].call_id == "id-local_time"
        assert rnd.results[0].output["timezone"] == config.timezone
        assert len(core.repo.recent_usage(10)) == 2
        assert len(core.repo.recent_messages(core.session_id, 10)) == 2  # no tool chatter
    finally:
        core.close()


def test_rounds_are_bounded_and_last_round_offers_no_tools(
    tmp_path: Any, clock: FixedClock
) -> None:
    config = load_config(
        env={"FIDO_MAX_TOOL_ROUNDS": "2"}, db_path=tmp_path / "f.db", log_path=None
    )
    provider = ScriptedProvider(call("local_time"), call("local_time"), text("done"))
    core = core_with(config, clock, provider)
    try:
        assert core.handle_user_input("loop forever").reply == "done"
        assert [len(r.tools) for r in provider.requests] == [2, 2, 0]
    finally:
        core.close()


def test_tool_calls_after_the_limit_without_text_fail_closed(
    tmp_path: Any, clock: FixedClock
) -> None:
    config = load_config(
        env={"FIDO_MAX_TOOL_ROUNDS": "0"}, db_path=tmp_path / "f.db", log_path=None
    )
    core = core_with(config, clock, ScriptedProvider(call("local_time")))
    try:
        result = core.handle_user_input("hi")
        assert not result.ok and result.error_code == "invalid_provider_output"
        assert core.repo.recent_messages(core.session_id, 10) == []
    finally:
        core.close()


def test_unknown_tool_is_reported_back_not_executed(config: FidoConfig, clock: FixedClock) -> None:
    provider = ScriptedProvider(call("send_email", to="x"), text("I can't send email."))
    core = core_with(config, clock, provider)
    try:
        assert core.handle_user_input("email my boss").ok
        [rnd] = provider.requests[1].tool_rounds
        assert not rnd.results[0].ok and "unknown tool" in rnd.results[0].output["error"]
    finally:
        core.close()


def test_budget_refusal_mid_loop_saves_nothing(tmp_path: Any, clock: FixedClock) -> None:
    # One call allowed per day: the tool round spends it, the follow-up call is refused.
    config = load_config(
        env={"FIDO_BUDGET_MAX_CALLS_PER_DAY": "1"}, db_path=tmp_path / "f.db", log_path=None
    )
    core = core_with(config, clock, ScriptedProvider(call("local_time"), text("never")))
    try:
        result = core.handle_user_input("time?")
        assert not result.ok and result.error_code == "budget_call_limit"
        assert core.repo.recent_messages(core.session_id, 10) == []
        assert [u.status for u in core.repo.recent_usage(10)] == ["completed"]
    finally:
        core.close()


def test_mock_uses_local_time_through_the_cli(core: FidoCore) -> None:
    out: list[str] = []
    CommandLoop(core, out=out.append).handle("que horas são?")
    assert "Pela ferramenta local_time" in out[0]


# ---------------------------------------------------------------------- Gemini wire format


def test_gemini_sends_declarations_and_echoes_model_parts() -> None:
    signed = {"functionCall": {"name": "local_time", "args": {}}, "thoughtSignature": "sig=="}
    body = ok_body()
    body["candidates"][0]["content"]["parts"] = [signed]
    transport = FakeTransport(body=body)
    provider = gemini(transport)
    req = _sample_request().model_copy(update={"tools": default_registry().declarations()})
    resp = provider.generate(req)
    assert resp.tool_calls[0].name == "local_time" and resp.text == ""
    sent = transport.calls[0]["body"]
    names = [d["name"] for d in sent["tools"][0]["functionDeclarations"]]
    assert names == ["local_time", "read_fido_state"]
    assert "parameters" not in sent["tools"][0]["functionDeclarations"][0]

    rnd = ToolRound(
        calls=resp.tool_calls,
        results=(ToolResult(name="local_time", ok=True, output={"t": "21:00"}),),
        model_parts=resp.model_parts,
    )
    transport.raw = json.dumps(ok_body("21h")).encode()
    provider.generate(req.model_copy(update={"tool_rounds": (rnd,)}))
    contents = transport.calls[1]["body"]["contents"]
    assert contents[-2] == {"role": "model", "parts": [signed]}  # signature echoed verbatim
    assert contents[-1]["parts"][0]["functionResponse"] == {
        "name": "local_time",
        "response": {"t": "21:00"},
    }
