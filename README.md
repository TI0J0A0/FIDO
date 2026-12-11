# FIDO

**A personal, pocket-sized AI companion: a Python Core (the brain) and an ESP32-S3 board (the body).**

FIDO remembers what you ask it to, reacts with a simulated personality, answers by voice, and lives on a
small AMOLED screen as an original robot-dog character. The Core runs on your Mac and owns everything
that matters (memory, budget, API keys); the board only senses and expresses.

| | |
|---|---|
| **Status** | Working prototype: text and voice on the Mac, push-to-talk on the board from any Wi-Fi |
| **Core** | Python 3.11+ · Pydantic v2 · SQLite · stdlib HTTP · no vendor SDKs |
| **Model** | Mock by default (offline); Google Gemini opt-in, behind a fail-closed budget |
| **Device** | Waveshare ESP32-S3-Touch-AMOLED-2.16 · ESP-IDF 5.5 · LVGL 9 |

---

## Contents

- [Features](#features)
- [How it fits together](#how-it-fits-together)
- [Quick start](#quick-start)
- [Using FIDO](#using-fido)
- [Voice](#voice)
- [The device](#the-device)
- [Configuration](#configuration)
- [Privacy and security](#privacy-and-security)
- [Project layout](#project-layout)
- [Development](#development)
- [Documentation](#documentation)
- [Roadmap](#roadmap)

## Features

- **Memory you control.** Memories are created only with `/remember`, ranked by relevance when a
  message comes in, editable with a 20-step history, exportable, and truly deleted by `/forget`.
- **A character, not a chatbot.** A curious partner with a dry sense of humor that knows when not to
  joke. Its simulated mood and energy set the tone of each reply, and it grows closer as familiarity
  rises (new, friend, close). Edit it in [config/identity.json](config/identity.json).
- **Event-driven personality.** Energy, mood, and curiosity change through typed events (battery,
  charging, conversation, idle time) applied by a pure reducer. Every change is logged with its reason.
- **Learned interests.** Topics that recur across sessions become interests and fade after ~2 weeks.
- **Bounded tool use.** The model can request read-only tools; the Core validates, runs, and caps them.
- **Budget guard.** Each provider call reserves its worst-case cost before it runs; unknown prices or
  exceeded caps mean no call.
- **Voice.** Push-to-talk on the Mac (`/talk`) or on the board, Gemini speech-to-text, and a natural
  cloud voice (Gemini TTS) or offline macOS `say`.
- **A body.** The board shows the avatar face, reacts to touch, reports real battery facts, and talks
  to the Core over HTTPS from anywhere with internet.

## How it fits together

```mermaid
flowchart LR
    subgraph Mac["Mac: FIDO Core"]
        CLI["Terminal<br/>(fido)"] --> Core["FidoCore<br/>agent loop"]
        GW["Gateway<br/>fido --gateway<br/>127.0.0.1:8787"] --> Core
        Core --> DB[("SQLite<br/>memory, events, usage")]
        Core --> Budget["Budget gate"]
        Budget --> Gemini["Gemini API<br/>text, STT, TTS"]
    end
    Board["ESP32-S3 board<br/>face, mic, speaker, battery"] -- "HTTPS + device token<br/>any Wi-Fi" --> Funnel["Tailscale Funnel"] --> GW
```

- The **Core** is hardware-independent. Storage and models sit behind Protocols, so tests use doubles.
- The **gateway** is a small authenticated API (`/v1/voice`, `/v1/events`, `/v1/visual`).
- **Tailscale Funnel** gives the Mac a stable public HTTPS address, so the board works on home Wi-Fi,
  a phone hotspot, or anywhere else, even behind routers that isolate devices.

Details: [docs/architecture.md](docs/architecture.md) · [docs/gateway.md](docs/gateway.md).

## Quick start

Requires macOS, Python 3.11+ (developed on 3.13), and [uv](https://docs.astral.sh/uv/)
(`brew install uv`). Everything installs into a local `.venv/`.

```bash
git clone https://github.com/TI0J0A0/FIDO.git && cd FIDO
uv sync          # pinned dependencies from uv.lock
uv run pytest    # offline test suite
uv run fido      # start chatting (mock model, fully offline)
```

To use a real model, store a Gemini API key in the Keychain and opt in
([docs/providers.md](docs/providers.md)):

```bash
security add-generic-password -a "$USER" -s fido-gemini -w   # prompts for the key
GEMINI_API_KEY="$(security find-generic-password -a "$USER" -s fido-gemini -w)" FIDO_PROVIDER=gemini uv run fido
```

## Using FIDO

```text
you> /remember preferred_language = pt-BR
Saved memory m-74cbe2bd: preferred_language = pt-BR
you> o que você lembra?
FIDO [neutral | idle]: [mock] Você me pediu explicitamente para lembrar: preferred_language = pt-BR.
you> /simulate battery 10
[simulation] battery telemetry -> 10% (simulated); personality values untouched
  visual -> low_battery / tired
```

| Command | Purpose |
|---|---|
| `/help` | List commands |
| `/state` | Identity, simulated values, tone and relationship stage, telemetry, visual state |
| `/remember key = value` | Save or edit a memory (the only way memories are created) |
| `/memories` · `/history <id>` · `/forget <id>` | List, inspect edits, hard-delete |
| `/context <message>` | Which memories that message would send to the model, and why |
| `/interests` | Learned topics; `forget <topic>`, `reset` |
| `/talk` · `/voice` | Push-to-talk turn; voice status and limits |
| `/usage` | Spend today and this month vs. caps, recent calls |
| `/events [n]` | Event log: what happened, why, which values changed |
| `/export [full]` | Owner-only JSON export to `exports/` |
| `/simulate battery\|charging\|idle\|discovery …` | Simulated events, clearly labeled |
| `/exit` | Quit |

Use a separate database with `uv run fido --db /path/to/test.db`.

## Voice

```bash
uv sync --extra voice    # sounddevice, for the Mac's mic and speaker
```

- **On the Mac:** `/talk` records until Enter (Ctrl-C cancels, max 15 s), transcribes with Gemini,
  replies, and speaks.
- **On the board:** hold the side button, speak, release.
- **Device commands** work instantly, without the model: "aumenta/abaixa o volume", "vai dormir",
  "acorda" (or tap the screen to wake). See [docs/gateway.md](docs/gateway.md#voice-commands-d36).
- **Timers and reminders:** "me lembra em 10 minutos de tirar o bolo", "timer de 5 minutos",
  "cancela o timer". The countdown shows on the screen; FIDO speaks the reminder at the end.
- **Touch:** stroke his head to pet him (hearts), double tap for a trick, swipe down for the clock,
  battery and Wi-Fi. Now and then he starts a conversation after a pet or when he wakes up.
- **Speech output:** `FIDO_VOICE_TTS=say` (offline, default), `gemini` (more natural, voice Achird,
  budgeted, falls back to `say`), or `off`.

## The device

The [firmware/](firmware/) folder holds the ESP-IDF firmware. It shows the avatar face (blinks,
glances, reacts to touch, listens, thinks, speaks), reads the AXP2101 power chip, and talks to the Core.

```bash
cd firmware && idf.py menuconfig   # "FIDO device": Wi-Fi networks, gateway URL, device token
idf.py build flash
```

On the board, swipe left from the right edge of the screen for settings: join a Wi-Fi network,
brightness, volume, and device info.

For birthday confetti on the board, put one line `FIDO_OWNER_BIRTHDAY=MM-DD` in `data/owner.env`
(git-ignored) and restart the gateway.

Keep the gateway running on the Mac (starts at login, restarts after a crash; secrets come from the
Keychain), and expose it once with Tailscale Funnel:

```bash
python3 scripts/gateway_agent.py install
```

To run it by hand instead: `scripts/run-gateway.sh`. Keep the project outside `~/Desktop`,
`~/Documents` and `~/Downloads`: macOS blocks background services from reading them (D41).

Guides: [firmware/README.md](firmware/README.md) (build, settings) · [docs/gateway.md](docs/gateway.md)
(token, Funnel) · [docs/hardware.md](docs/hardware.md) (board) · [avatar/README.md](avatar/README.md) (character).

## Configuration

Environment variables only; `.env` is never auto-loaded. Invalid settings are refused at startup.
The full list is in [.env.example](.env.example).

| Variable | Default | Meaning |
|---|---|---|
| `FIDO_PROVIDER` | `mock` | `mock` (offline) or `gemini` |
| `FIDO_BUDGET_PER_REQUEST_USD` · `_DAILY_USD` · `_MONTHLY_USD` | 0.05 · 0.50 · 10 | App-side spend caps |
| `FIDO_MAX_TOOL_ROUNDS` | 3 | Tool rounds per turn (0 disables tools) |
| `FIDO_VOICE_TTS` | `say` | `say`, `gemini`, or `off` |
| `FIDO_VOICE_MAX_SECONDS` · `FIDO_VOICE_MAX_TURNS` | 15 · 40 | Voice limits per clip and session |
| `FIDO_GATEWAY_HOST` · `FIDO_GATEWAY_PORT` | 127.0.0.1 · 8787 | Gateway bind address |
| `FIDO_INTEREST_LEARNING` | on | `off` stops learning interests |

Secrets (`GEMINI_API_KEY`, `FIDO_DEVICE_TOKEN`) come from the macOS Keychain at launch and are never
stored in files, logs, or the database.

## Privacy and security

- **Local first.** One SQLite file, created owner-only and git-ignored. FileVault is recommended.
- **Explicit memory.** Conversation is never promoted to memory on its own; obvious secrets are refused.
- **Real deletion.** `/forget` removes the memory and its history (`secure_delete`). It cannot reach
  backups, exports, or anything already sent to an online provider.
- **Voice.** Push-to-talk only; audio stays in memory and is never saved or logged.
- **Online model.** With `FIDO_PROVIDER=gemini`, messages and memories in context go to Google. On the
  free tier Google may use them to improve its products; the startup banner says so.
- **Device link.** Every gateway request except health needs a 32+ character token, compared in
  constant time. Traffic from the board is HTTPS via Funnel; the gateway itself listens only on loopback.
- **Untrusted context.** Stored text is sent as escaped JSON inside an `untrusted` block, and tools are
  read-only with validated arguments.

## Project layout

```text
src/fido/
  cli.py            terminal loop, /commands, --gateway
  core/             agent loop, personality reducer, prompting, tools, interests
  memory/           SQLite repository, relevance retrieval
  policy/           input rules, budget gate
  providers/        mock and Gemini adapters (text, transcription, speech)
  voice/            microphone, playback, speakers
  gateway/          device HTTP API
config/             identity.json, pricing.json (verified prices)
firmware/           ESP-IDF firmware for the board
avatar/             avatar v1 prototype (HTML/SVG)
docs/               design notes and decisions
tests/              pytest suite (offline; network blocked except loopback)
```

## Development

```bash
uv run pytest          # tests run offline, each in its own temp directory
uv run ruff check .    # lint
uv run ruff format .   # format (line length 100)
```

Conventions: English for code and docs, frozen Pydantic models at boundaries, integer micro-USD for
money, and every design decision recorded in [docs/decisions.md](docs/decisions.md).

## Documentation

| Document | What it covers |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Components, the agent loop, personality engine |
| [docs/ANIMATION_DESIGN_SYSTEM.md](docs/ANIMATION_DESIGN_SYSTEM.md) | How the face moves: pipeline, baseline and the 14 animation rules |
| [docs/VISUAL_DESIGN_2.md](docs/VISUAL_DESIGN_2.md) | Proposal for the 2.0 look: two eyes, ears, core, a world that reacts (V0-V5 built) |
| [docs/decisions.md](docs/decisions.md) | Decision log (D1-D47) and open issues |
| [docs/providers.md](docs/providers.md) | Gemini setup, pricing, function calling, audio |
| [docs/gateway.md](docs/gateway.md) | Device API, token, Tailscale Funnel |
| [docs/firmware.md](docs/firmware.md) | Firmware decisions, measurements, lessons |
| [docs/hardware.md](docs/hardware.md) | The board, pinout, arrival tests |
| [docs/roadmap.md](docs/roadmap.md) | Milestones and plans |

## Roadmap

| Milestone | Status |
|---|---|
| M0 Birth: offline CLI, memory, personality | Done |
| M1 Reasoning: Gemini, budget, tool loop | Done |
| M2 Memory evolution: retrieval, history, export, interests | In progress |
| M3 Digital voice: push-to-talk, transcription, cloud TTS | In progress |
| M4 Autonomy: opt-in scheduler, quiet hours | Planned |
| M5 Device gateway: authenticated API, remote access | Started |
| M6 Physical integration: face, battery, board voice | Started |
| M7 Refinement | Planned |

See [docs/roadmap.md](docs/roadmap.md) for the plan behind each step.

## License

No license has been chosen yet, so all rights are reserved by the author.
