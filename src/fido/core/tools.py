"""Tool registry (M1): typed, permissioned, time-limited functions the model may REQUEST.

Design notes for study:
- The model never runs anything. It returns a ToolCall; FIDO Core looks the name up,
  validates the arguments against a Pydantic model, checks the permission category,
  runs the handler with a timeout, and sends back a ToolResult. Unknown tools, bad
  arguments, timeouts, and handler errors all become ok=False results: the model
  learns the call failed and must not claim otherwise.
- Permission categories:
    read_only  - reads local state; runs automatically
    propose    - creates a *proposal* the owner must approve (M2); never a final change
  There is deliberately no "act" category yet: nothing can send, buy, delete, or
  change accounts on the model's say-so (spec: no arbitrary execution).
- Handlers get a narrow ToolContext, not the whole FidoCore.
- Tool output is capped in size before it goes back to the model.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from fido.core.contracts import ToolCall, ToolDeclaration, ToolResult

MAX_OUTPUT_CHARS = 2000
_SCHEMA_KEYS = {"type", "description", "enum", "items", "properties", "required"}


class Permission(StrEnum):
    READ_ONLY = "read_only"
    PROPOSE = "propose"


class ToolInput(BaseModel):
    """Base for tool arguments: strict, so the model can't smuggle extra fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class NoInput(ToolInput):
    pass


@dataclass(frozen=True)
class ToolContext:
    """What a handler may use. Callables keep handlers decoupled from FidoCore."""

    local_time: Callable[[], dict[str, Any]]
    fido_state: Callable[[], dict[str, Any]]
    propose_memory: Callable[[str, str, str], dict[str, Any]] | None = None


Handler = Callable[[ToolContext, Any], dict[str, Any]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[ToolInput]
    permission: Permission
    handler: Handler
    timeout_seconds: float = 2.0

    def declaration(self) -> ToolDeclaration:
        return ToolDeclaration(
            name=self.name,
            description=self.description,
            parameters=minimal_schema(self.input_model.model_json_schema()),
        )


def minimal_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Keep only widely supported schema keywords (vendors reject different extras)."""
    out: dict[str, Any] = {k: v for k, v in schema.items() if k in _SCHEMA_KEYS}
    if "properties" in out:
        out["properties"] = {k: minimal_schema(v) for k, v in out["properties"].items()}
    if isinstance(out.get("items"), dict):
        out["items"] = minimal_schema(out["items"])
    out.setdefault("type", "object")
    if out["type"] == "object":
        out.setdefault("properties", {})
    return out


def _cap(output: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(output, ensure_ascii=False, default=str)
    if len(text) <= MAX_OUTPUT_CHARS:
        return output
    return {"truncated": True, "preview": text[:MAX_OUTPUT_CHARS]}


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            self.register(tool)
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fido-tool")

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool {tool.name!r}")
        if not isinstance(tool.permission, Permission):
            raise ValueError(f"tool {tool.name!r} has an unknown permission category")
        self._tools[tool.name] = tool

    def names(self) -> list[str]:
        return sorted(self._tools)

    def declarations(self) -> tuple[ToolDeclaration, ...]:
        return tuple(self._tools[name].declaration() for name in self.names())

    def execute(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        def fail(error: str) -> ToolResult:
            return ToolResult(
                name=call.name, call_id=call.call_id, ok=False, output={"error": error}
            )

        tool = self._tools.get(call.name)
        if tool is None:
            return fail(f"unknown tool {call.name!r}; available: {', '.join(self.names())}")
        try:
            args = tool.input_model.model_validate(call.arguments)
        except ValidationError as exc:
            return fail(f"invalid arguments: {exc.errors(include_url=False)[:3]}")
        future = self._pool.submit(tool.handler, ctx, args)
        try:
            output = future.result(timeout=tool.timeout_seconds)
        except FutureTimeout:
            return fail(f"tool timed out after {tool.timeout_seconds:g}s")
        except Exception as exc:  # a tool bug must never crash the turn
            return fail(f"tool failed: {type(exc).__name__}")
        if not isinstance(output, dict):
            return fail("tool returned a non-object result")
        return ToolResult(name=call.name, call_id=call.call_id, ok=True, output=_cap(output))

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------- built-in tools


def _local_time(ctx: ToolContext, _: NoInput) -> dict[str, Any]:
    return ctx.local_time()


def _read_fido_state(ctx: ToolContext, _: NoInput) -> dict[str, Any]:
    return ctx.fido_state()


LOCAL_TIME = Tool(
    name="local_time",
    description="Current date, time, weekday, and timezone where the owner is.",
    input_model=NoInput,
    permission=Permission.READ_ONLY,
    handler=_local_time,
)

READ_FIDO_STATE = Tool(
    name="read_fido_state",
    description=(
        "FIDO's current simulated mood/energy/curiosity/familiarity, visual state, battery "
        "telemetry (null when unknown), and top interests."
    ),
    input_model=NoInput,
    permission=Permission.READ_ONLY,
    handler=_read_fido_state,
)


def default_registry() -> ToolRegistry:
    return ToolRegistry([LOCAL_TIME, READ_FIDO_STATE])
