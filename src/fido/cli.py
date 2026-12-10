"""Terminal client for FIDO Core.

Lines starting with "/" are explicit OWNER commands and are never sent to the
model. Everything else is conversation.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from pathlib import Path

from fido import MILESTONE, __version__
from fido.config import ConfigError, load_config
from fido.core.agent import FidoCore
from fido.core.identity import IdentityError
from fido.core.interests import Interest
from fido.core.personality import CoreState, InvalidEventError, ProcessOutcome
from fido.memory.repository import StorageError
from fido.observability import configure_logging
from fido.policy.budget import BudgetError, format_usd
from fido.policy.rules import PolicyViolation
from fido.providers import ProviderSetupError

HELP = """\
Commands (owner actions, never sent to the model):
  /help                         show this help
  /state                        identity, simulated personality, telemetry, visual state
  /remember <key> = <value>     save or edit a long-term memory (explicit only)
  /memories                     list saved memories
  /forget <memory_id>           delete a memory and its edit history
  /history <memory_id>          edit history of a memory
  /export [full]                owner-only JSON export (full = + messages and events)
  /interests                    topics FIDO is curious about, with weights and origin
  /interests forget <topic>     drop one topic
  /interests reset              drop all topics (asks for confirmation)
  /events [n]                   recent events with reasons and value changes (default 10)
  /usage                        provider spend vs. budget caps, and recent calls
  /context <message>            which memories that message would send to the model, and why
  /simulate battery <0-100|unknown>   simulated battery telemetry
  /simulate charging on|off            simulated charger
  /simulate idle                       go to resting state
  /simulate discovery <topic>          simulated interest discovery (curiosity bump)
  /exit                         quit (Ctrl-D also works)
Anything else is a message to FIDO. Replies marked [mock] are scripted, not real AI."""

FREE_TIER_WARNING = (
    "Gemini FREE tier: Google may use what you send (including memories in context) to "
    "improve its products. Avoid sensitive memories until you switch to the paid tier."
)

_REMEMBER = re.compile(r"^(?P<key>[^=\s]+)\s*=\s*(?P<value>.+)$", re.DOTALL)
_TRACKED = ("mood", "energy", "curiosity", "familiarity")


def _fmt_battery(state: CoreState) -> str:
    t = state.telemetry
    if t.battery_percent is None:
        level = "unknown (no telemetry)"
    else:
        level = f"{t.battery_percent}%" + (" [SIMULATED]" if t.simulated else "")
    charging = "unknown" if t.charging is None else ("yes" if t.charging else "no")
    return f"battery {level} | charging {charging}"


def _diff(before: CoreState | None, after: CoreState) -> str:
    if before is None:
        return "initial state"
    parts = []
    for name in _TRACKED:
        a, b = getattr(before.values, name), getattr(after.values, name)
        if abs(a - b) >= 0.05:
            parts.append(f"{name} {a:.1f}->{b:.1f}")
    if before.telemetry.battery_percent != after.telemetry.battery_percent:
        parts.append(
            f"battery {before.telemetry.battery_percent}->{after.telemetry.battery_percent}"
        )
    if before.telemetry.charging != after.telemetry.charging:
        parts.append(f"charging {before.telemetry.charging}->{after.telemetry.charging}")
    if before.resting != after.resting:
        parts.append(f"resting {before.resting}->{after.resting}")
    return ", ".join(parts) or "no value changes"


class CommandLoop:
    def __init__(self, core: FidoCore, out: Callable[[str], None] = print) -> None:
        self.core = core
        self.out = out

    def handle(self, line: str) -> bool:
        """Process one input line. Returns False when the user wants to exit."""
        line = line.strip()
        if not line:
            return True
        if not line.startswith("/"):
            self._chat(line)
            return True

        command, _, arg = line[1:].partition(" ")
        arg = arg.strip()
        try:
            match command.lower():
                case "exit" | "quit":
                    return False
                case "help":
                    self.out(HELP)
                case "state":
                    self._state()
                case "remember":
                    self._remember(arg)
                case "memories":
                    self._memories()
                case "forget":
                    self._forget(arg)
                case "history":
                    self._history(arg)
                case "export":
                    self._export(arg)
                case "interests":
                    self._interests(arg)
                case "events":
                    self._events(arg)
                case "usage":
                    self._usage()
                case "context":
                    self._context(arg)
                case "simulate":
                    self._simulate(arg)
                case _:
                    self.out(f"Unknown command /{command}. Type /help.")
        except PolicyViolation as exc:
            self.out(f"Refused: {exc.message}")
        except (StorageError, InvalidEventError, OSError) as exc:
            self.out(f"Error: {exc}. Nothing was changed.")
        return True

    # ------------------------------------------------------------------ handlers

    def _chat(self, text: str) -> None:
        result = self.core.handle_user_input(text)
        name = self.core.identity.name
        tag = f"{result.expression} | {result.operational_state}"
        if result.ok:
            self.out(f"{name} [{tag}]: {result.reply}")
        else:
            self.out(f"{name} [{tag}] ({result.error_code}): {result.reply}")

    def _state(self) -> None:
        s = self.core.snapshot()
        v = s.state.values
        cfg = self.core.config
        if s.provider_name == "mock":
            provider = "mock (simulated responses)"
        elif s.provider_name == "gemini":
            provider = f"gemini / {cfg.gemini_model} ({cfg.gemini_tier} tier)"
        else:
            provider = s.provider_name
        self.out(
            f"{s.identity_name} - identity {s.identity_version} | rules {s.rule_version}\n"
            f"  provider     : {provider}\n"
            f"  visual       : {s.visual.operational_state} / {s.visual.expression}\n"
            f"  simulated    : mood {v.mood:.1f} | energy {v.energy:.1f} | "
            f"curiosity {v.curiosity:.1f} | familiarity {v.familiarity:.1f}\n"
            f"  telemetry    : {_fmt_battery(s.state)}\n"
            f"  resting      : {s.state.resting}\n"
            "  (simulated values are rule-driven numbers, not feelings)"
        )

    def _remember(self, arg: str) -> None:
        match = _REMEMBER.match(arg)
        if not match:
            self.out("Usage: /remember <key> = <value>   e.g. /remember preferred_language = pt-BR")
            return
        record, previous = self.core.remember(match["key"], match["value"])
        if previous is None:
            self.out(f"Saved memory {record.id}: {record.key} = {record.value}")
        else:
            self.out(f"Updated memory {record.id}: {record.key} = {record.value} (was: {previous})")

    def _memories(self) -> None:
        memories = self.core.list_memories()
        if not memories:
            self.out("No memories saved. Use /remember <key> = <value>.")
            return
        self.out("Saved memories (owner_explicit):")
        for m in memories:
            updated = self.core.local_time(m.updated_at)
            self.out(f"  {m.id}  {m.key} = {m.value}   (updated {updated})")

    def _forget(self, arg: str) -> None:
        if not arg:
            self.out("Usage: /forget <memory_id>   (see /memories for IDs)")
            return
        record = self.core.forget(arg)
        if record is None:
            self.out(f"No memory with id {arg!r}. Nothing was deleted.")
            return
        self.out(
            f"Forgot {record.id} ({record.key}) and its edit history. It is removed from the "
            "database and from future context. Not touched: past conversation messages you typed, "
            "exports you made, OS backups (e.g. Time Machine), copies of the file, and anything "
            "already sent to an online provider."
        )

    def _history(self, arg: str) -> None:
        if not arg:
            self.out("Usage: /history <memory_id>   (see /memories for IDs)")
            return
        record, revisions = self.core.memory_history(arg)
        if record is None:
            self.out(f"No memory with id {arg!r}.")
            return
        self.out(f"History of {record.id} ({record.key}), oldest first:")
        for r in revisions:
            when = self.core.local_time(r.changed_at)
            if r.change == "edited":
                self.out(f"  {when}  edited   {r.old_value!r} -> {r.new_value!r}")
            else:
                self.out(f"  {when}  {r.change:<8} {r.new_value!r}")

    def _export(self, arg: str) -> None:
        scope = arg.lower() or "basic"
        if scope not in {"basic", "full"}:
            self.out("Usage: /export [full]")
            return
        path, counts = self.core.export(scope)  # type: ignore[arg-type]
        summary = ", ".join(f"{v} {k}" for k, v in counts.items())
        self.out(
            f"Exported {summary} to {path} (owner-only, plaintext). Keep it private: "
            "/forget does not change exports."
        )

    def _interests(self, arg: str) -> None:
        action, _, rest = arg.partition(" ")
        action, rest = action.lower(), rest.strip()
        if action == "forget" and rest:
            removed = self.core.forget_interest(rest)
            self.out(f"Forgot topic {rest!r}." if removed else f"No topic {rest!r} tracked.")
            return
        if action == "reset":
            count = len(self.core.interests())
            if rest.lower() != "yes":
                self.out(f"This drops all {count} tracked topics. Type: /interests reset yes")
                return
            self.out(f"Dropped {self.core.reset_interests()} topics. Curiosity starts fresh.")
            return
        if action:
            self.out("Usage: /interests | /interests forget <topic> | /interests reset")
            return

        rules = self.core.interest_rules
        items = self.core.interests()
        if not items:
            learning = "on" if self.core.config.interest_learning else "OFF"
            self.out(f"No topics yet (learning from conversation: {learning}).")
            return
        promoted = [i for i in items if i.is_interest(rules)]
        emerging = [i for i in items if not i.is_interest(rules)]
        self.out(
            f"Interests (weight >= {rules.promote_threshold:g}; the top "
            f"{rules.context_limit} go into context; half-life {rules.half_life_days:g} days):"
        )
        for i in promoted or []:
            self.out(f"  {i.topic:<24} {i.weight:5.2f}  {self._interest_origin(i)}")
        if not promoted:
            self.out("  (none yet)")
        if emerging:
            shown = ", ".join(f"{i.topic} {i.weight:.1f}" for i in emerging[:10])
            more = f" (+{len(emerging) - 10} more)" if len(emerging) > 10 else ""
            self.out(f"Emerging (not sent to the model): {shown}{more}")

    def _interest_origin(self, i: Interest) -> str:
        parts = []
        if i.conversation_sessions:
            parts.append(f"{i.conversation_sessions} session(s)")
        if i.discoveries:
            parts.append(f"{i.discoveries} discovery(ies)")
        return f"[{', '.join(parts)}; last: {i.provenance}]"

    def _events(self, arg: str) -> None:
        try:
            limit = int(arg) if arg else 10
        except ValueError:
            self.out("Usage: /events [n]")
            return
        records = self.core.recent_events(max(1, min(limit, 100)))
        if not records:
            self.out("No events yet.")
            return
        for r in reversed(records):
            self.out(
                f"  {self.core.local_time(r.processed_at)}  {r.event.type:<24} "
                f"[{r.event.source}]  {r.reason}\n"
                f"      changes: {_diff(r.before, r.after)}"
            )

    def _context(self, arg: str) -> None:
        if not arg:
            self.out("Usage: /context <message>   e.g. /context how is my robot project going?")
            return
        picks, total = self.core.explain_context(arg)
        limit = self.core.config.memory_context_limit
        self.out(f"{len(picks)} of {total} memories would be sent (limit {limit}):")
        for p in picks:
            score = "" if p.reason in {"pinned", "recent"} else f" score {p.score:.2f}"
            self.out(f"  {p.memory.id}  {p.memory.key} = {p.memory.value}   [{p.reason}{score}]")
        if total > len(picks):
            self.out(f"  ({total - len(picks)} left out: lower relevance and older)")

    def _usage(self) -> None:
        u = self.core.usage_summary()
        lim = u.limits
        self.out(
            "Budget (app-side guard; also set limits in the provider console):\n"
            f"  today : {format_usd(u.today_micro)} of {format_usd(lim.daily_micro)} | "
            f"calls {u.calls_today}/{lim.max_calls_per_day}\n"
            f"  month : {format_usd(u.month_micro)} of {format_usd(lim.monthly_micro)}\n"
            f"  per request cap: {format_usd(lim.per_request_micro)}"
        )
        if self.core.config.provider == "gemini" and self.core.config.gemini_tier == "free":
            self.out("  (free tier: amounts are a SHADOW cost at paid rates; Google bills $0)")
        if not u.recent:
            self.out("No provider calls recorded yet.")
            return
        self.out("Recent calls (newest first):")
        for r in u.recent:
            if r.status == "reserved":
                cost = f"{format_usd(r.reserved_micro_usd)} reserved (open)"
            else:
                cost = f"{format_usd(r.cost_micro_usd or 0)} ({r.cost_basis})"
            tokens = (
                f"{r.input_tokens}/{r.output_tokens} tok"
                if r.input_tokens is not None and r.output_tokens is not None
                else "tokens n/a"
            )
            free = "" if r.billable else " [not billable]"
            self.out(
                f"  {self.core.local_time(r.created_at)}  {r.provider}/{r.model}{free}  "
                f"{r.status:<9} {tokens}  {cost}"
            )

    def _simulate(self, arg: str) -> None:
        kind, _, value = arg.partition(" ")
        value = value.strip().lower()
        outcome: ProcessOutcome
        if kind == "battery":
            if value == "unknown":
                level = None
            elif value.isdigit() and 0 <= int(value) <= 100:
                level = int(value)
            else:
                self.out("Usage: /simulate battery <0-100|unknown>")
                return
            outcome = self.core.simulate_battery(level)
        elif kind == "charging" and value in {"on", "off"}:
            outcome = self.core.simulate_charging(value == "on")
        elif kind == "idle":
            outcome = self.core.simulate_idle()
        elif kind == "discovery" and value:
            outcome = self.core.simulate_discovery(value)
        else:
            self.out(
                "Usage: /simulate battery <0-100|unknown> | charging on|off | idle | "
                "discovery <topic>"
            )
            return
        visual = self.core.snapshot().visual
        self.out(
            f"[simulation] {outcome.reason}\n"
            f"  visual -> {visual.operational_state} / {visual.expression}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fido", description="FIDO Core terminal.")
    parser.add_argument("--db", type=Path, help="SQLite database path (default: data/fido.db)")
    parser.add_argument("--version", action="version", version=f"FIDO {__version__}")
    args = parser.parse_args(argv)

    try:
        config = load_config(**({"db_path": args.db} if args.db else {}))
        configure_logging(config.log_path)
        core = FidoCore.create(config)
    except (ConfigError, IdentityError, StorageError, BudgetError, ProviderSetupError) as exc:
        print(f"FIDO could not start: {exc}", file=sys.stderr)
        return 2

    loop = CommandLoop(core)
    model = getattr(core.provider, "model", "")
    print(
        f"FIDO {__version__} ({MILESTONE}) | provider: {core.provider.name} {model} | "
        f"db: {config.db_path}"
    )
    if config.provider == "mock":
        print("Offline mode: replies marked [mock] are scripted, not real AI. Type /help.")
    else:
        print(f"ONLINE: messages are sent to {core.provider.name}. Budget: see /usage. Type /help.")
        if config.provider == "gemini" and config.gemini_tier == "free":
            print(FREE_TIER_WARNING)
    try:
        while True:
            try:
                line = input("you> ")
            except EOFError:
                print()
                break
            if not loop.handle(line):
                break
    except KeyboardInterrupt:
        print()
    finally:
        core.close()
        print("FIDO is resting. Bye! / Até mais!")
    return 0
