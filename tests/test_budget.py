from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path

import pytest

from fido.cli import CommandLoop
from fido.config import ConfigError, FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.core.contracts import ProviderError, ProviderRequest, ProviderResponse, Usage
from fido.memory.repository import SQLiteRepository, StorageError
from fido.policy.budget import (
    BudgetError,
    BudgetLimits,
    PriceEntry,
    PricingTable,
    Spend,
    decide,
    load_pricing,
    usd_to_micro,
)

# Made-up test rates (NOT real vendor prices): $1 / 1M input, $4 / 1M output.
PRICE = PriceEntry(
    provider="paid",
    model="paid-model-1",
    input_usd_per_mtok=1.0,
    output_usd_per_mtok=4.0,
    source_url="https://example.invalid/test-rates",
    retrieved_at=date(2026, 12, 9),
)
PRICING = PricingTable(schema_version=1, currency="USD", entries=(PRICE,))
LIMITS = BudgetLimits(
    per_request_micro=usd_to_micro(0.05),
    daily_micro=usd_to_micro(0.50),
    monthly_micro=usd_to_micro(10),
    max_calls_per_day=500,
)
NO_SPEND = Spend(today_micro=0, month_micro=0, calls_today=0)


class PaidProvider:
    """Billable test double. Never touches the network."""

    name = "paid"
    model = "paid-model-1"
    billable = True

    def __init__(self, usage: Usage | None = None, fail: bool = False) -> None:
        self.usage = usage if usage is not None else Usage(input_tokens=1000, output_tokens=200)
        self.fail = fail
        self.calls: list[ProviderRequest] = []

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.calls.append(request)
        if self.fail:
            raise ProviderError("simulated timeout after send")
        return ProviderResponse(
            text="a paid answer", provider_name=self.name, simulated=False, usage=self.usage
        )


class UndeclaredProvider:
    """Forgets to declare `billable`: must be treated as billable (fail closed)."""

    name = "undeclared"

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(text="hi", provider_name=self.name, simulated=False)


def make_core(
    config: FidoConfig, clock: FixedClock, provider: object, pricing: PricingTable = PRICING
) -> FidoCore:
    core = FidoCore.create(config, clock=clock, provider=provider)  # type: ignore[arg-type]
    core.pricing = pricing
    return core


@pytest.fixture
def paid_core(config: FidoConfig, clock: FixedClock) -> Iterator[tuple[FidoCore, PaidProvider]]:
    provider = PaidProvider()
    core = make_core(config, clock, provider)
    yield core, provider
    core.close()


# ---------------------------------------------------------------------- pure policy


def test_cost_is_integer_micro_usd_rounded_up() -> None:
    # 1000 in * $1/M + 200 out * $4/M = $0.0018 = 1800 µUSD
    assert PRICE.cost_micro(1000, 200) == 1800
    # fractions of a micro-dollar round UP, never down
    assert PRICE.cost_micro(1, 0) == 1
    assert PRICE.cost_micro(0, 0) == 0


def test_non_billable_is_free_but_still_estimated() -> None:
    d = decide(
        provider="mock",
        model="m",
        billable=False,
        input_tokens=100,
        output_tokens=50,
        pricing=PricingTable(schema_version=1, currency="USD"),
        limits=LIMITS,
        spend=NO_SPEND,
    )
    assert d.allowed and d.estimate is not None and d.estimate.cost_micro == 0


def test_unknown_price_fails_closed() -> None:
    d = decide(
        provider="paid",
        model="some-new-model",
        billable=True,
        input_tokens=10,
        output_tokens=10,
        pricing=PRICING,
        limits=LIMITS,
        spend=NO_SPEND,
    )
    assert not d.allowed and d.code == "budget_pricing_unknown"


@pytest.mark.parametrize(
    ("spend", "output_tokens", "code"),
    [
        (NO_SPEND, 20_000, "budget_per_request"),  # 20k * $4/M = $0.08 > $0.05
        (Spend(today_micro=499_000, month_micro=499_000, calls_today=3), 1024, "budget_daily"),
        (Spend(today_micro=0, month_micro=9_999_000, calls_today=0), 1024, "budget_monthly"),
        (Spend(today_micro=0, month_micro=0, calls_today=500), 10, "budget_call_limit"),
    ],
)
def test_each_cap_refuses(spend: Spend, output_tokens: int, code: str) -> None:
    d = decide(
        provider="paid",
        model="paid-model-1",
        billable=True,
        input_tokens=500,
        output_tokens=output_tokens,
        pricing=PRICING,
        limits=LIMITS,
        spend=spend,
    )
    assert not d.allowed
    assert d.code == code


def test_exactly_at_cap_is_allowed() -> None:
    limits = LIMITS.model_copy(update={"per_request_micro": 1800})
    d = decide(
        provider="paid",
        model="paid-model-1",
        billable=True,
        input_tokens=1000,
        output_tokens=200,
        pricing=PRICING,
        limits=limits,
        spend=NO_SPEND,
    )
    assert d.allowed


def test_pricing_file_validation(tmp_path: Path) -> None:
    shipped = load_pricing(Path(__file__).resolve().parents[1] / "config" / "pricing.json")
    assert shipped.currency == "USD"

    entry = PRICE.model_dump(mode="json")
    dup = tmp_path / "dup.json"
    dup.write_text(json.dumps({"schema_version": 1, "currency": "USD", "entries": [entry] * 2}))
    with pytest.raises(BudgetError, match="duplicate"):
        load_pricing(dup)

    no_source = tmp_path / "nosrc.json"
    bad = {k: v for k, v in entry.items() if k != "source_url"}
    no_source.write_text(json.dumps({"schema_version": 1, "currency": "USD", "entries": [bad]}))
    with pytest.raises(BudgetError):
        load_pricing(no_source)

    with pytest.raises(BudgetError):
        load_pricing(tmp_path / "missing.json")


# ---------------------------------------------------------------------- repository


def test_open_reservation_counts_and_settles_once(
    repo: SQLiteRepository, clock: FixedClock
) -> None:
    now = clock.now()
    uid = repo.reserve_usage(
        request_id="r1",
        session_id=None,
        provider="paid",
        model="paid-model-1",
        billable=True,
        est_input_tokens=10,
        reserved_output_tokens=10,
        reserved_micro_usd=5000,
        pricing_ref="x",
        now=now,
    )
    # a crash right now would leave this row open: it must still count
    assert repo.usage_totals(now - timedelta(hours=1)) == (5000, 1)

    repo.finalize_usage(
        uid,
        status="completed",
        input_tokens=5,
        output_tokens=5,
        cost_micro_usd=1200,
        cost_basis="reported_usage",
        now=now,
    )
    assert repo.usage_totals(now - timedelta(hours=1)) == (1200, 1)
    assert repo.usage_totals(now + timedelta(seconds=1)) == (0, 0)
    with pytest.raises(StorageError):
        repo.finalize_usage(
            uid,
            status="failed",
            input_tokens=None,
            output_tokens=None,
            cost_micro_usd=0,
            cost_basis="reservation",
            now=now,
        )


# ---------------------------------------------------------------------- agent integration


def test_paid_call_records_reported_usage(paid_core: tuple[FidoCore, PaidProvider]) -> None:
    core, provider = paid_core
    result = core.handle_user_input("hello")
    assert result.ok and len(provider.calls) == 1
    assert provider.calls[0].max_output_tokens == core.config.max_output_tokens
    [rec] = core.repo.recent_usage()
    assert rec.status == "completed" and rec.cost_basis == "reported_usage"
    assert rec.cost_micro_usd == 1800
    assert rec.reserved_micro_usd >= rec.cost_micro_usd  # reservation is pessimistic
    assert rec.pricing_ref == PRICE.ref
    assert core.current_spend().today_micro == 1800


def test_missing_usage_keeps_full_reservation(config: FidoConfig, clock: FixedClock) -> None:
    core = make_core(config, clock, PaidProvider(usage=Usage()))
    try:
        assert core.handle_user_input("hello").ok
        [rec] = core.repo.recent_usage()
        assert rec.cost_basis == "reservation"
        assert rec.cost_micro_usd == rec.reserved_micro_usd > 0
    finally:
        core.close()


def test_failed_paid_call_keeps_reservation(config: FidoConfig, clock: FixedClock) -> None:
    core = make_core(config, clock, PaidProvider(fail=True))
    try:
        result = core.handle_user_input("hello")
        assert not result.ok and result.error_code == "provider_error"
        [rec] = core.repo.recent_usage()
        assert rec.status == "failed" and rec.cost_basis == "reservation"
        assert rec.cost_micro_usd == rec.reserved_micro_usd > 0
        assert core.repo.count_messages() == 0
    finally:
        core.close()


def test_unknown_price_never_calls_provider(config: FidoConfig, clock: FixedClock) -> None:
    provider = PaidProvider()
    core = make_core(
        config, clock, provider, pricing=PricingTable(schema_version=1, currency="USD")
    )
    try:
        result = core.handle_user_input("hello")
        assert not result.ok and result.error_code == "budget_pricing_unknown"
        assert result.reply.startswith("[budget]")
        assert provider.calls == []
        assert core.repo.recent_usage() == [] and core.repo.count_messages() == 0
    finally:
        core.close()


def test_undeclared_billable_flag_fails_closed(config: FidoConfig, clock: FixedClock) -> None:
    provider = UndeclaredProvider()
    core = make_core(config, clock, provider)
    try:
        assert core.handle_user_input("hi").error_code == "budget_pricing_unknown"
        assert provider.calls == 0
    finally:
        core.close()


def test_daily_cap_blocks_then_resets_next_local_day(tmp_path: Path, clock: FixedClock) -> None:
    # Cap $0.004/day. Each call reports 900 output tokens = 3600 µUSD, and every new
    # reservation is at least 200 out * $4/M = 800 µUSD, so 3600 + 800 > 4000.
    config = load_config(
        env={},
        db_path=tmp_path / "f.db",
        log_path=None,
        max_output_tokens=200,
        budget_per_request_usd=0.004,
        budget_daily_usd=0.004,
        budget_monthly_usd=1,
    )
    provider = PaidProvider(usage=Usage(input_tokens=0, output_tokens=900))
    core = make_core(config, clock, provider)
    try:
        assert core.handle_user_input("one").ok  # settles at 3600 µUSD
        second = core.handle_user_input("two")
        assert second.error_code == "budget_daily" and len(provider.calls) == 1

        # START is 15:00 UTC = 10:00 New York; next local midnight is 14h later
        clock.advance(hours=13, minutes=59)
        assert core.handle_user_input("still today").error_code == "budget_daily"
        clock.advance(minutes=2)
        assert core.handle_user_input("new day").ok
        assert core.current_spend().month_micro == 7200
    finally:
        core.close()


def test_mock_usage_is_recorded_as_free(core: FidoCore) -> None:
    assert core.handle_user_input("hi").ok
    [rec] = core.repo.recent_usage()
    assert rec.provider == "mock" and not rec.billable
    assert rec.cost_micro_usd == 0 and rec.cost_basis == "reported_usage"
    assert rec.input_tokens is not None and rec.input_tokens > 0


def test_usage_command_shows_caps_and_calls(core: FidoCore) -> None:
    out: list[str] = []
    loop = CommandLoop(core, out=out.append)
    loop.handle("/usage")
    assert "No provider calls" in out[-1] and "$10.0000" in out[0]
    loop.handle("hello")
    out.clear()
    loop.handle("/usage")
    text = "\n".join(out)
    assert "mock/mock-deterministic-1 [not billable]" in text and "completed" in text


def test_budget_config_must_nest() -> None:
    with pytest.raises(ConfigError, match="per_request <= daily <= monthly"):
        load_config(env={"FIDO_BUDGET_DAILY_USD": "20", "FIDO_BUDGET_MONTHLY_USD": "10"})
    cfg = load_config(env={"FIDO_BUDGET_MONTHLY_USD": "5", "FIDO_MAX_OUTPUT_TOKENS": "512"})
    assert cfg.budget_monthly_usd == 5 and cfg.max_output_tokens == 512


def test_budget_alerts_pick_highest_threshold_per_cap() -> None:
    from fido.policy.budget import BudgetLimits, Spend, budget_alerts

    limits = BudgetLimits(
        per_request_micro=50_000,
        daily_micro=500_000,
        monthly_micro=10_000_000,
        max_calls_per_day=100,
    )
    assert budget_alerts(Spend(today_micro=100_000, month_micro=0, calls_today=1), limits) == []
    alerts = budget_alerts(
        Spend(today_micro=480_000, month_micro=8_100_000, calls_today=10), limits
    )
    assert {(a.period, a.threshold) for a in alerts} == {("day", 0.95), ("month", 0.8)}
