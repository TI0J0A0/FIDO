"""Budget policy: estimate, reserve, and cap the cost of provider calls.

Design notes for study:
- Money is an integer number of micro-USD (1 USD = 1_000_000 µUSD). Floats would
  slowly drift when summing thousands of tiny costs.
- Before every billable call we *reserve* a pessimistic cost: estimated input tokens
  plus the FULL output-token cap at the configured rates. After the call we replace
  the reservation with the cost computed from the provider's reported usage.
- Fail closed: if the provider is billable and we have no rate for its model, or the
  estimate is over any cap, the call is refused before any network traffic.
- Non-billable providers (the offline mock, test doubles) cost 0 but are still
  recorded, so the accounting path is exercised without spending money.
- This is an *application-side* guard. It cannot stop the provider from billing you;
  set provider-side limits too and reconcile real invoices.
"""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from fido.core.contracts import Frozen, ProviderRequest

MICRO = 1_000_000

# Conservative token estimate: real tokenizers average ~3-4 chars/token for English
# and a bit fewer for Portuguese. Assuming 2 chars/token over-estimates on purpose.
CHARS_PER_TOKEN_ESTIMATE = 2
PER_MESSAGE_OVERHEAD_TOKENS = 8


class BudgetError(Exception):
    pass


def usd_to_micro(usd: float) -> int:
    return round(usd * MICRO)


def micro_to_usd(micro: int) -> float:
    return micro / MICRO


def format_usd(micro: int) -> str:
    return f"${micro / MICRO:.4f}"


# ---------------------------------------------------------------------- pricing


class PriceEntry(Frozen):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    input_usd_per_mtok: float = Field(ge=0)
    output_usd_per_mtok: float = Field(ge=0)
    source_url: str = Field(min_length=1)
    retrieved_at: date
    notes: str = ""

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model}@{self.retrieved_at.isoformat()}"

    def cost_micro(self, input_tokens: int, output_tokens: int) -> int:
        """Cost in µUSD, rounded UP so we never under-count."""
        # usd_per_mtok * tokens / 1e6 USD  ==  usd_per_mtok * tokens  µUSD
        raw = self.input_usd_per_mtok * input_tokens + self.output_usd_per_mtok * output_tokens
        return math.ceil(raw - 1e-9)


class PricingTable(Frozen):
    schema_version: Literal[1]
    currency: Literal["USD"]
    notes: str = ""
    entries: tuple[PriceEntry, ...] = ()

    @model_validator(mode="after")
    def _unique(self) -> PricingTable:
        keys = [(e.provider, e.model) for e in self.entries]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate provider/model pricing entry")
        return self

    def lookup(self, provider: str, model: str) -> PriceEntry | None:
        for entry in self.entries:
            if entry.provider == provider and entry.model == model:
                return entry
        return None


def load_pricing(path: Path) -> PricingTable:
    try:
        return PricingTable.model_validate(json.loads(path.read_text("utf-8")))
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        raise BudgetError(f"cannot load pricing table {path}: {exc}") from exc


# ---------------------------------------------------------------------- limits & estimate


class BudgetLimits(Frozen):
    per_request_micro: int = Field(ge=0)
    daily_micro: int = Field(ge=0)
    monthly_micro: int = Field(ge=0)
    max_calls_per_day: int = Field(ge=0)


class Spend(Frozen):
    """What has been spent (or is still reserved) in the current local day/month."""

    today_micro: int = Field(ge=0)
    month_micro: int = Field(ge=0)
    calls_today: int = Field(ge=0)


class Estimate(Frozen):
    input_tokens: int
    output_tokens: int
    cost_micro: int
    pricing_ref: str | None


class Decision(Frozen):
    allowed: bool
    code: str | None = None  # budget_* error code when refused
    reason: str = ""
    estimate: Estimate | None = None


# Warn the owner when a cap is close (D38). Fractions of the daily/monthly money caps and of the
# daily call cap. Each threshold is announced once per period.
ALERT_THRESHOLDS = (0.8, 0.95)


class BudgetAlert(Frozen):
    period: Literal["day", "month", "calls"]
    threshold: float
    used: int  # micro-USD, or calls for "calls"
    cap: int


def budget_alerts(
    spend: Spend, limits: BudgetLimits, thresholds: tuple[float, ...] = ALERT_THRESHOLDS
) -> list[BudgetAlert]:
    """The highest threshold reached for each cap (pure: the caller remembers what it announced)."""
    out: list[BudgetAlert] = []
    for period, used, cap in (
        ("day", spend.today_micro, limits.daily_micro),
        ("month", spend.month_micro, limits.monthly_micro),
        ("calls", spend.calls_today, limits.max_calls_per_day),
    ):
        reached = [t for t in thresholds if cap > 0 and used >= t * cap]
        if reached:
            out.append(BudgetAlert(period=period, threshold=max(reached), used=used, cap=cap))
    return out


def estimate_input_tokens(request: ProviderRequest, rendered_context_chars: int) -> int:
    chars = (
        len(request.system_instructions)
        + rendered_context_chars
        + sum(len(m.content) for m in request.history)
        + len(request.user_input)
        + sum(len(json.dumps(t.model_dump(), ensure_ascii=False)) for t in request.tools)
        + sum(len(json.dumps(r.model_dump(), ensure_ascii=False)) for r in request.tool_rounds)
    )
    messages = len(request.history) + 3 + 2 * len(request.tool_rounds)  # system+context+user
    return math.ceil(chars / CHARS_PER_TOKEN_ESTIMATE) + messages * PER_MESSAGE_OVERHEAD_TOKENS


def decide(
    *,
    provider: str,
    model: str,
    billable: bool,
    input_tokens: int,
    output_tokens: int,
    pricing: PricingTable,
    limits: BudgetLimits,
    spend: Spend,
) -> Decision:
    """Pure function: may this call happen? Never touches storage or network."""
    if spend.calls_today >= limits.max_calls_per_day:
        return Decision(
            allowed=False,
            code="budget_call_limit",
            reason=f"daily call limit reached ({limits.max_calls_per_day} calls)",
        )

    if not billable:
        return Decision(
            allowed=True,
            estimate=Estimate(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_micro=0,
                pricing_ref=None,
            ),
        )

    entry = pricing.lookup(provider, model)
    if entry is None:
        return Decision(
            allowed=False,
            code="budget_pricing_unknown",
            reason=f"no verified price for {provider}/{model}; refusing to spend blindly",
        )

    cost = entry.cost_micro(input_tokens, output_tokens)
    estimate = Estimate(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_micro=cost,
        pricing_ref=entry.ref,
    )
    checks = (
        (cost, limits.per_request_micro, "budget_per_request", "per-request cap"),
        (spend.today_micro + cost, limits.daily_micro, "budget_daily", "daily cap"),
        (spend.month_micro + cost, limits.monthly_micro, "budget_monthly", "monthly cap"),
    )
    for value, cap, code, label in checks:
        if value > cap:
            return Decision(
                allowed=False,
                code=code,
                reason=f"{label} {format_usd(cap)} would be exceeded "
                f"(this call reserves up to {format_usd(cost)})",
                estimate=estimate,
            )
    return Decision(allowed=True, estimate=estimate)
