# FIDO Core — v0.0.1 "Birth" (M0)

FIDO (formerly LUNA) is a personal, pocket-sized AI companion. This repository is
its **brain**: identity, memory, simulated personality, and the agent loop. The
physical device comes later. This milestone runs **fully offline** in a terminal.

> **Important:** v0.0.1 uses a deterministic **mock provider**. Replies marked
> `[mock]` are keyword-matched templates, **not** AI reasoning. A real model
> arrives in M1, behind explicit opt-in and a budget.

## Setup (macOS)

Requires Python 3.11+ (developed on 3.13) and [uv](https://docs.astral.sh/uv/)
(`brew install uv`). Everything installs into a local `.venv/`; nothing is
installed system-wide.

```bash
cd ~/Desktop/FIDO
uv sync              # creates .venv with pinned deps from uv.lock (needs internet once)
uv run pytest        # run the tests (offline)
uv run ruff check .  # lint
uv run python -m fido
```

Without uv: `python3.13 -m venv .venv && source .venv/bin/activate && pip install -e . pytest ruff`.

## Try it

```text
you> hi
FIDO [neutral | idle]: [mock] Hi! I'm FIDO. I'm awake and feeling neutral (simulated).
you> /remember preferred_language = pt-BR
Saved memory m-74cbe2bd: preferred_language = pt-BR
you> /exit
```

Start again (`uv run python -m fido`); FIDO remembers:

```text
you> o que você lembra?
FIDO [neutral | idle]: [mock] Você me pediu explicitamente para lembrar: preferred_language = pt-BR.
you> /simulate battery 10
[simulation] battery telemetry -> 10% (simulated); personality values untouched
  visual -> low_battery / tired
you> /simulate charging on
you> /state
you> /events 5
```

| Command | What it does |
|---|---|
| `/help` | List commands |
| `/state` | Identity, simulated values, telemetry, visual state |
| `/remember key = value` | Save **or edit** a memory (the only way memories are created) |
| `/memories` | List memories with IDs |
| `/forget <id>` | Delete a memory and its edit history |
| `/history <id>` | Edit history of a memory (last 20 changes) |
| `/interests` | Topics FIDO grew curious about (weights, origin); `forget <topic>`, `reset` |
| `/export [full]` | Owner-only JSON export to `exports/` (`full` adds messages and events) |
| `/events [n]` | Event log: what happened, why, and which values changed |
| `/usage` | Provider spend today/this month vs. budget caps, plus recent calls |
| `/context <message>` | Which memories that message would send to the model, and why |
| `/simulate battery <0-100\|unknown>` | Simulated telemetry (labeled `[SIMULATED]`) |
| `/simulate charging on\|off` · `/simulate idle` · `/simulate discovery <topic>` | Other simulated events |
| `/exit` | Quit |

Use another database with `uv run python -m fido --db /path/to/test.db`.

## Configuration

Environment variables only (`.env` is **not** auto-loaded). See [.env.example](.env.example).
Defaults: provider `mock`, database `data/fido.db`, log `data/fido.log`
(metadata only), timezone `America/New_York`. Unsupported settings are refused at
startup with a clear error.

**Real model (M1, opt-in):** `FIDO_PROVIDER=gemini` with `GEMINI_API_KEY` in your environment.
Setup, the key-in-Keychain recipe, and the free-tier privacy trade-off are in
[docs/providers.md](docs/providers.md). The mock stays the default and all tests run offline.

**Budget (M1):** every provider call is checked and a worst-case cost is *reserved* before
the call. Defaults: $0.05 per request, $0.50 per day, $10 per month, 500 calls per day
(`FIDO_BUDGET_*`). A billable provider without a verified entry in
[config/pricing.json](config/pricing.json) is refused (fail closed). The mock is free but
is still recorded, so `/usage` works offline. This is an app-side guard, not a billing cap.

## Architecture in 30 seconds

```text
terminal (cli.py) ──> FidoCore (core/agent.py) ──> TextProvider (providers/) [mock]
                          │
                          ├─ policy/rules.py        input + memory rules
                          ├─ core/personality.py    events -> pure reducer -> new state
                          ├─ core/prompting.py      trusted instructions vs untrusted context
                          └─ memory/repository.py   SQLite: sessions, messages, memories,
                                                    personality_state, events
```

More detail: [docs/architecture.md](docs/architecture.md) ·
decisions: [docs/decisions.md](docs/decisions.md) · next steps: [docs/roadmap.md](docs/roadmap.md).

## Avatar

FIDO's face on the device is an original character: a small cream robot-dog with one teal eye in a
visor, ear-flaps, an antenna tail, and a chest status bar. Open [avatar/v1/index.html](avatar/v1/index.html)
in a browser. It works offline and shows every `OperationalState` × `Expression` the Core can return,
plus touch reactions (pat, pet, boop). Touch reactions are cosmetic and never change the Core's state.
Details: [avatar/README.md](avatar/README.md) (decision D25).

## Data, privacy, and deletion

- Everything lives in one local SQLite file, created owner-only (`chmod 600`) and git-ignored.
- Memories are stored **only** via `/remember`. Ordinary conversation is never promoted to memory.
- Obvious secrets (passwords, API keys, card numbers) are refused as memories. This
  is a best-effort heuristic, not a guarantee.
- Each memory keeps its last 20 edits (`/history <id>`).
- **Interests** are learned locally from words that recur in your messages across sessions (never
  words with digits), decay over ~2 weeks, and can be listed, forgotten, or reset with `/interests`.
  Turn off learning with `FIDO_INTEREST_LEARNING=off`.
- `/forget` hard-deletes the memory **and its edit history** (`PRAGMA secure_delete`
  overwrites the freed pages). It does **not** touch: conversation messages where you
  typed the same text, exports, Time Machine or other backups, copies of the database
  file, or anything already sent to an online provider (with `FIDO_PROVIDER=gemini`,
  memories in context are sent to Google).
- `/export` writes a plaintext JSON snapshot to `exports/` (git-ignored, created owner-only,
  never overwrites). `/export full` adds conversation messages and the event log.
- Up to 2000 conversation messages are kept (oldest pruned first); configurable.
- Recommendation: keep FileVault (full-disk encryption) on.

## Limitations of v0.0.1

- No real AI: the mock understands only a few keywords (greeting, "who are you",
  "remember", "how are you").
- Memory retrieval is "most recently updated, capped at 20", not relevance-ranked.
- Working context is the current session only; cross-session continuity comes from memories.
- Only two read-only tools (`local_time`, `read_fido_state`); no web access, voice, device gateway, or autonomy (by design).
- Single process, single owner; no concurrent clients.
