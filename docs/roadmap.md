# Roadmap

| Milestone | Goal | Status |
|---|---|---|
| **M0: Birth** | Offline CLI, identity, mock model, SQLite, event-driven personality | **Done (v0.0.1)** |
| M1: Reasoning | One real text provider, bounded tool loop, usage and budget policy | **Done** (budget, Gemini adapter, tool loop) |
| M2: Memory evolution | Relevance retrieval, review/edit/export, interests, suggestions | **In progress** (retrieval, history, export, interests done) |
| M3: Digital voice | Mic/speaker on the Mac, cancellation, session limits | **In progress** (`/talk`, Gemini TTS, board voice done) |
| M4: Autonomy | Opt-in scheduler, quiet hours, rate limits | Planned |
| M5: Device gateway | Authenticated API and device event simulator (incl. `device.touched {region, gesture}` from the avatar, D25) | **Started** (`fido --gateway`, voice over Tailscale Funnel, [gateway.md](gateway.md)) |
| M6: Physical integration | ESP32-S3, display, audio, power; port the avatar's pose table to LVGL 9 | **Started** (slice 1 face + battery, slice 2 Wi-Fi voice, [firmware.md](firmware.md)) |
| M7: Refinement | Tuning, measurements, regression suite | Planned |
| **M8: Daily reliability** | Carry FIDO for a normal day: reconnect and recover on its own, measured battery life, safe public endpoint | **Started** (gateway hardening D40, auto-restart D41) |

## M1 plan

1. **Done (2026-12-09): budget first.** A `usage_records` migration, a pricing config with source URL and date,
   per-request and daily caps (target: USD $10/month), conservative reservation before
   each call, and fail-closed behavior when cost cannot be estimated. Test all of it with the mock.
2. **Done (2026-12-09): Gemini adapter** (`gemini-3.5-flash-lite`, stdlib HTTPS, free tier first per D23).
   Pending: confirm thinking/error details with the first live call. Original plan: pick **one** text provider after checking current official docs for model IDs,
   pricing, and SDKs. Put it behind `TextProvider` in `providers/<vendor>.py`. The opt-in
   is `FIDO_PROVIDER=<vendor>` plus an API key in the environment. It is never the default.
3. **Done (2026-12-09): tool registry** with typed input, permission category, and timeout. First tools:
   `local_time`, `read_fido_state`; at most 3 rounds per turn, each budgeted (D30). Verified live on Gemini.
4. Keep every existing mock test passing. Real-provider tests are opt-in and marked, and never run in CI by default.

## M2 plan

1. **Done (2026-12-09): relevance retrieval** with explainable picks (`/context`).
2. **Done (2026-12-09):** memory edit history (`/history`) and `/export [full]` (owner-only JSON in `exports/`).
3. **Done (2026-12-09):** interests with weight, recency, provenance, and decay; `/interests`, forget, and reset.
4. Model-suggested memories, always pending owner approval. This needs M1's tool calling, so finish M1 step 3 first.

## M3 plan

1. **Done (2026-12-09): push-to-talk on the Mac** (`/talk`). The mic records into memory until Enter (max
   15 s), `gemini-3.5-flash-lite` transcribes it through the budget gate, the transcript becomes a normal
   turn, and macOS `say` speaks the reply (offline). Ctrl-C cancels recording or speech. At most 40
   voice turns per session. Audio is never stored (D32).
2. **Done (2026-12-09): optional cloud voice.** `FIDO_VOICE_TTS=gemini` speaks with
   `gemini-3.8-flash-tts` (voice Achird) behind the budget gate; `say` is the fallback (D33).
3. Voice activity detection (stop on silence) and a higher input gain for the board's mics (hardware.md).
4. **Done (2026-12-09): device audio.** Hold the board's button to talk; the gateway runs the same
   pipeline and the board plays the reply (D33, D34).

## M8 plan: daily reliability (2026-12-11)

Chosen from a longer "daily companion" brief; the parts that fit FIDO now, in order. Each step ends
with a measurement or a test, and nothing consequential happens without the owner's approval.

1. **Done: gateway hardening (D40).** Silent clients no longer freeze it; bad tokens throttled;
   authenticated `/v1/status`.
2. **Done: gateway that restarts itself (D41).** LaunchAgent; back in under 2 s after `kill -9`.
   Pending: test after a Mac reboot and sleep.
3. **Board connection status and recovery:** tell "Wi-Fi up" from "gateway reachable" (health check
   every few minutes while idle), show it on the face and in the status panel, exponential backoff
   instead of a fixed 2 s retry inside the Wi-Fi event handler. Test: stop the gateway, turn off the
   hotspot, walk out of range; FIDO must recover without a reset.
4. **Battery:** choose a cell that matches the board's connector and AXP2101 charging limits
   (hardware.md), then run the power-measurement protocol and a 12-hour mixed-use profile. Optimize
   only what the numbers show (screen brightness, sky animation, Wi-Fi duty cycle, nap policy).
5. **Latency p50/p95** from the existing per-stage timing, cold vs. warm connection.

Later, only if the above holds: a wake word with ESP-SR (custom phrases need Espressif's training
service), background jobs (M4). Not planned: an iPhone BLE relay. The board has no internet over BLE,
iOS limits background Bluetooth, and voice over BLE is unlikely to beat the hotspot that already
works; BLE may still be useful later for Wi-Fi setup and status.
