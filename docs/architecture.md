# FIDO architecture

```mermaid
flowchart TD
    User[Owner] <--> CLI[cli.py: CommandLoop]
    Board[ESP32-S3 board] -- "HTTPS via Tailscale Funnel" --> GW[gateway/server.py: Gateway]
    GW -- "voice turns, device events" --> Core
    CLI -- "/commands (owner actions)" --> Core
    CLI -- "plain text, /talk" --> Core[core/agent.py: FidoCore]
    Core --> Policy[policy/rules.py]
    Core --> Engine[core/personality.py: PersonalityEngine]
    Core --> Prompt[core/prompting.py]
    Core --> Provider[providers/: mock, Gemini text, STT, TTS]
    Engine --> Repo[(memory/repository.py: SQLite)]
    Core --> Repo
    Sim[/simulate commands/] -- "typed Event, source=simulation" --> Engine
```

## Dependency direction

`core/*` depends only on Pydantic and the standard library. The engine talks to
storage through the `StateStore` Protocol, and the orchestrator talks to models
through the `TextProvider` Protocol, so either can be swapped with a test double.
The Gemini adapter (M1) uses only stdlib HTTPS and lives in `providers/gemini.py`; API keys are read
in `providers/__init__.py` and never enter `FidoConfig`, logs, or the database. Audio
(`voice/`, optional `sounddevice`) and the device gateway (`gateway/`, stdlib `http.server`) also
live at the edges and call the Core through its public methods.

## The agent loop: one turn

`FidoCore.handle_user_input` runs this sequence:

1. **Validate** input with `policy.validate_user_input`: empty, too long, or control characters are rejected.
2. **Snapshot** state with `engine.preview()`. This applies time recovery in memory only.
3. **Retrieve** a bounded context: the last 12 messages of this session, plus up to 20 owner-approved
   memories **ranked by relevance** (`memory/retrieval.py`: keyword overlap weighted by IDF, pinned keys
   such as `preferred_language` always included, recency filling free slots). `/context <msg>` shows the picks and why.
4. **Assemble** a `ProviderRequest`. Trusted `system_instructions` are built from
   `identity.json`. An untrusted `ContextBundle` carries memories, state, and time.
5-7. **Bounded tool loop** (`core/tools.py`, D30). Each round is one provider call:
   - **Budget gate** (`policy/budget.py`): estimate input tokens (2 chars/token, pessimistic; tool
     declarations and earlier rounds included) plus the full `max_output_tokens` cap. Refuse if the
     price is unknown or any cap would be exceeded; otherwise insert a `reserved` usage row and
     **commit it before the call**.
   - **Call** the provider. It cannot write to storage or change state. On failure the usage row is
     settled as `failed` and keeps its full reservation (the call may still be billed).
   - **Validate** the output (wrong type, blank, oversized, exceptions → `[fallback]`), then settle
     usage from the reported tokens. Money spent stays recorded even if the turn later fails.
   - If the reply asks for tools (max 4 per round), the **registry** validates arguments, runs
     read-only handlers with a timeout, and the results go back in the next round. After
     `FIDO_MAX_TOOL_ROUNDS` (default 3) the last call offers no tools, forcing a text answer.
8. **Persist atomically**: user message + assistant message + `conversation.completed`
   event + new state + pruning + interest learning all happen in **one SQLite transaction**.
   Tool rounds are not stored as messages. Any storage error rolls back all of it.
9. **Return** a `TurnResult`: reply, language, expression, operational state, a `simulated` flag,
   and `source_refs` such as `tool:local_time`.

## Event-driven personality

```text
Event ──► recover(state, now) ──► apply_effect(state, event) ──► (new state, reason)
            time-based decay          pure reducer                    │
                                                                      ▼
                                       repository.record_transition (one transaction):
                                       INSERT event (PK = event_id) + UPSERT state
```

- **Idempotency:** `events.event_id` is the primary key. When an event is redelivered, the engine
  sees that it already exists and returns `applied=False`.
- **Recovery:** mood, energy, and curiosity decay exponentially toward baseline (3h half-life).
  The anchor `last_recovery_at` is persisted, and exponential decay is composable, so a
  restart cannot double-count elapsed time. Decay never overshoots baseline, so
  elapsed time can never *inflate* a value.
- **Clock changes:** a small backwards jump is ignored. A jump of more than 1h back re-anchors without
  changing values. Events more than 5 min in the future are rejected.
- **Familiarity never decays.** Being away is not punished.
- **Telemetry is separate.** Battery and charging live in `Telemetry`, unknown (`None`) by
  default, and are flagged `simulated` when they come from `/simulate`.
- **Visual state:** operational state comes first (charging > low_battery > resting > idle), then
  the cosmetic expression. A low battery is decided by telemetry, never by simulated energy.

## Storage schema (migrations 0001-0004)

| Table | Purpose |
|---|---|
| `schema_migrations` | Applied migration versions; refuses DBs from a newer FIDO |
| `sessions` | One row per CLI run |
| `messages` | Bounded transcript (`seq` ordering, pruned to max) |
| `memories` | Owner-approved facts (`source='owner_explicit'`); `model_suggestion` reserved for M2 |
| `personality_state` | Single row: current `CoreState` JSON |
| `events` | Append-only audit: type, source, reason, rule version, before/after JSON |
| `interests` | (0004) Topic weights with lazy decay, origin counts, provenance |
| `memory_revisions` | (0003) Last 20 edits per memory; cascades on `/forget` |
| `usage_records` | (0002) One row per provider call: reserved → completed/failed, tokens, cost in integer µUSD, pricing ref |

## Voice and the device link

Voice reuses the text turn instead of building a second pipeline:

1. **Capture** a push-to-talk clip (the Mac's mic in `/talk`, or a WAV uploaded by the board).
2. **Transcribe** with `FidoCore.transcribe`: voice limits, then the budget gate (audio is priced at
   32 tokens/s), then the provider. The transcript is treated like typed text.
3. **Turn**: `handle_user_input` runs the normal agent loop above.
4. **Speak** with `FidoCore.synthesize` (Gemini TTS, budgeted) or macOS `say`. The gateway converts the
   reply to 16 kHz mono WAV for the board and adds the expression and state as headers.

Audio never touches the database or the log. The gateway is single-threaded because FidoCore and
SQLite live on one thread; it authenticates every request except health with the device token.
See [gateway.md](gateway.md) and decisions D32-D34.

## Character and tone

`core/character.py` (D35) keeps FIDO's voice consistent across providers:

- The static **character** (persona, speech, humor-and-tact rules, robot-dog side, likes) is part of
  the system instructions, loaded from `config/identity.json`.
- Every turn, `tone_for(character, values, operational_state)` turns simulated mood, energy, and
  familiarity into a tone label (`tired`, `low`, `upbeat`, `relaxed`) and a relationship stage
  (`new`, `friend`, `close`). `with_tone` appends them to the instructions. Both come from numbers the
  Core computes, never from conversation text, so they are trusted.
- Accuracy and tact rules sit above tone: a tired FIDO is shorter, never wrong; nobody jokes about grief.

