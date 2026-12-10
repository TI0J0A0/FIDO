# Roadmap

| Milestone | Goal | Status |
|---|---|---|
| **M0: Birth** | Offline CLI, identity, mock model, SQLite, event-driven personality | **Done (v0.0.1)** |
| M1: Reasoning | One real text provider, bounded tool loop, usage and budget policy | **Done** (budget, Gemini adapter, tool loop) |
| M2: Memory evolution | Relevance retrieval, review/edit/export, interests, suggestions | **In progress** (retrieval, history, export, interests done) |
| M3: Digital voice | Mic/speaker on the Mac, cancellation, session limits | Planned |
| M4: Autonomy | Opt-in scheduler, quiet hours, rate limits | Planned |
| M5: Device gateway | Authenticated API and device event simulator (incl. `device.touched {region, gesture}` from the avatar, D25) | Planned |
| M6: Physical integration | ESP32-S3, display, audio, power; port the avatar's pose table to LVGL 9 | Planned |
| M7: Refinement | Tuning, measurements, regression suite | Planned |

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
