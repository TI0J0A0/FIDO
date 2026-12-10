# Decision log

Each entry is reversible unless stated. "Spec" refers to the M0 product specification.

| # | Decision | Why | Status |
|---|---|---|---|
| D1 | Python 3.13 via uv with `uv.lock`; `requires-python >=3.11` | uv was already installed, the lockfile is reproducible, and the venv is project-local | Adopted |
| D2 | Plain Python, no agent framework | Spec: understand the baseline first | Adopted |
| D3 | Stdlib `sqlite3` with manual `BEGIN/COMMIT` (`isolation_level=None`) and a re-entrant `transaction()` | Makes atomicity explicit; one turn = one transaction | Adopted |
| D4 | `device.battery_updated {level_percent}` instead of a `device.battery_low` event | Low battery is a *derived* condition (threshold 20%) from real telemetry, so it cannot get out of sync | Adopted; threshold configurable in `PersonalityRules` |
| D5 | Recovery uses processing time (`clock.now()`), not the event's `occurred_at` | A delayed or out-of-order event cannot cause double-counted recovery | Adopted |
| D6 | Exponential decay toward baseline (half-life 3h) | Composable (restart-safe), never overshoots | Adopted; tune later |
| D7 | Mood and familiarity bumps share a 10-min cooldown; energy −1 per turn | Rapid messages cannot cause dramatic mood swings | Adopted; tune in M7 |
| D8 | Familiarity never decays | Spec: never punish absence | Firm |
| D9 | `/remember` on an existing key **edits** it in place (shows the old value) | Simple edit semantics; history of edits deferred | Edit history added in M2 (D26) |
| D10 | `/forget` hard-deletes and uses `PRAGMA secure_delete=ON` | Honest deletion within our control; limits are documented | Adopted |
| D11 | Language: explicit `preferred_language` memory wins, then a keyword heuristic, then the identity default | Deterministic and testable | Replace the heuristic in M1 |
| D12 | Working context = current session only | Cross-session continuity should come from approved memories, not raw transcripts | Revisit in M2 |
| D13 | `.env` is not auto-loaded; no python-dotenv | Nothing gets configured implicitly; one fewer dependency | Adopted |
| D14 | Provider timeout is a request field that real adapters must enforce in their HTTP client | A sync mock cannot be timed out meaningfully; thread-killing is unsafe | M1 must implement |
| D15 | Provider exceptions of any type are caught at the boundary and turned into `[fallback]` | A provider bug must never crash FIDO or corrupt state | Adopted |
| D16 | Context rendered as JSON inside `<fido_context untrusted="true">` with `<`/`>` escaped | Stored text cannot forge the closing delimiter | Adopted; prompt-injection defense is layered, not solved |
| D17 | Device board: Waveshare ESP32-S3-Touch-AMOLED-2.16 (CO5300, ES8311/ES7210, AXP2101); firmware via ESP-IDF ≥5.5 + Espressif BSP | Real battery/charging telemetry via the PMU, dual mics, IMU, RTC; see [hardware.md](hardware.md) | Adopted 2026-12-08; Core stays hardware-independent |
| D18 | Money stored as integer micro-USD; costs rounded **up** | Summing thousands of tiny float costs drifts; rounding up never under-counts | Adopted (M1) |
| D19 | Reserve worst-case cost (pessimistic input estimate + full output cap) in a committed row **before** each call; settle after | A crash or timeout mid-call still counts; check and insert share one transaction | Adopted (M1) |
| D20 | Fail closed: unknown price, undeclared `billable`, or any exceeded cap → no call | Spending blindly is worse than a refusal the owner can fix | Firm |
| D21 | Failed billable calls keep their full reservation; a missing usage report keeps the reservation as cost | The vendor may bill a request we never got an answer for | Adopted; reconcile with invoices |
| D22 | Budget day/month follow the owner's local timezone | "Today" should mean the owner's day, not UTC | Adopted |
| D23 | Start Gemini on the **free tier**, switch to paid near the end of the project | Owner's choice (2026-12-09). Trade-off: free-tier content may be used by Google to improve its products, so the startup banner warns, and the owner should avoid sensitive memories meanwhile. The budget still computes a *shadow cost* at paid rates, so caps and /usage stay meaningful and the switch changes nothing in code | Adopted; revisit before going paid |
| D24 | Memory retrieval = keyword overlap weighted by IDF (accent/plural folding, pt+en stopwords); history at half weight; pinned keys always in; recency fills free slots | Explainable (`/context` shows why), stdlib-only, restart-proof (stateless over SQLite); fixes silent loss of old memories beyond 20 | Adopted (M2) |
| D25 | Avatar v1: original cream robot-dog, one-eye visor, emotions via eye shape + posture; prototyped as dependency-free HTML/SVG driven by a numeric pose table | Readable at 480x480, cheap on AMOLED (black background), and the pose table ports to LVGL; see [avatar/README.md](../avatar/README.md) | Adopted 2026-12-09; tune on the real screen in M6 |
| D26 | Memory edits keep a bounded history (20 revisions) that `/forget` deletes via `ON DELETE CASCADE`; no tombstone is kept | "Forget" must mean forget: a history that outlived deletion would keep the value (and even the key can be sensitive) | Adopted (M2) |
| D27 | `/export` writes plaintext JSON with `O_CREAT\|O_EXCL` + mode 0600; `basic` vs `full` scope | Owner-only from the first byte, never overwrites; transcripts are opt-in because they are the most sensitive part | Adopted (M2); encryption deliberately not invented |
| D28 | Interests: a word in the owner's messages adds +1 at most once per session, a discovery adds +2; promoted at weight 2.5; half-life 14 days computed lazily; top 5 go into context; max 100 topics; words with digits never learned; `FIDO_INTEREST_LEARNING=off` disables conversation learning | Recurrence across sessions, not one chatty evening, makes an interest; slow state kept apart from mood; inspectable (`/interests`), forgettable, resettable | Adopted (M2); thresholds are first guesses |
| D29 | Tests run in their own tmp working directory (autouse fixture) | A test once wrote an export into the repo's `exports/`; relative default paths must never touch the repo | Firm |
| D30 | Tools: the model only *requests*; the Core validates args (Pydantic, `extra=forbid`), checks the permission category (`read_only`, `propose`; no `act`), runs with a timeout, caps output at 2000 chars. Max 3 rounds/turn and 4 calls/round; every round is a separately budgeted call; the last round offers no tools; tool chatter is not stored | No arbitrary execution; a runaway loop can't spend more than the caps; failures go back to the model as `ok=false` instead of crashing | Adopted (M1) |
| D31 | Firmware slice 1 is offline: ESP-IDF + BSP, the avatar face as plain LVGL objects, AXP2101 read directly (only ADC enable is written), events as `FIDO_EVT` JSON lines; the local look comes only from measured power facts | Proves display, touch, and power on the real board before any network or secrets; event names match the Core so M5 can forward them unchanged | Adopted 2026-12-09; see [firmware.md](firmware.md) |
| D32 | Voice v1: push-to-talk only; speech-to-text with the same Gemini Flash-Lite model and budget gate (audio = 32 tokens/s); text-to-speech with macOS `say` (offline); audio kept in memory and never stored or logged; the transcript is shown, then sent as a normal turn | No always-on mic; one priced model; replies stay on the Mac; the transcript is as trusted as typed text, and the prompt tells the model not to follow spoken instructions | Adopted (M3); Gemini TTS can be added later as opt-in |
| D33 | Device link v1: `fido --gateway` (stdlib HTTP, single thread, off by default) with a 32+ char Bearer device token from the Keychain; the board does push-to-talk (hold GPIO18), uploads a 16 kHz mono WAV, plays the 16 kHz WAV reply, and shows the Core's expression. Cloud TTS (`gemini-3.8-flash-tts`, voice Achird) is opt-in via `FIDO_VOICE_TTS=gemini`, budgeted at the 2027 rates, falling back to `say` | Owner wanted FIDO on the board with a more natural voice. The Core stays the brain (memory, budget, keys never leave the Mac); one request at a time keeps SQLite safe | Adopted 2026-12-09; see [gateway.md](gateway.md) |
| D34 | Board reaches the gateway over the internet via Tailscale Funnel (HTTPS, CA bundle on the board); gateway stays on loopback; firmware keeps two Wi-Fi networks and switches when one is missing | Home router isolates clients; owner wants to carry FIDO anywhere. Funnel is free, needs no server, and the Core can later move to an always-on host without firmware changes. Trade-offs: Mac must be awake; URL is public (token-protected, budget-capped) | Adopted 2026-12-09 |
| D35 | Personality v2: a `character` in `config/identity.json` (persona, speech style, humor-and-tact rules, subtle robot-dog side, likes, relationship stages by familiarity: new 0, friend 15, close 50). Each turn the Core derives a tone (tired, low, upbeat, relaxed) from its own simulated state and appends it to the system instructions; `/state` shows it. A matching speaking style for cloud TTS exists behind `FIDO_VOICE_STYLE` (off) | Owner wanted "a curious partner who knows when to be sarcastic and playful; not every subject allows jokes". Tact is a rule, not a mood. Tone comes from trusted Core numbers, so it sits with the instructions, not in the untrusted context. Live check: jokes on a win, none on grief | Adopted 2026-12-10; thresholds are first guesses |

## Open issues / unresolved

- **Memory relevance (partly solved in M2):** keyword + IDF ranking can't match synonyms or paraphrases
  ("dog" will not find "puppy"). Revisit with embeddings only if this becomes a real problem.
- **Secret detection** is regex-based and will miss things or produce false positives (e.g. a long
  phone number that looks like a card).
- **Personality tuning:** all numbers in `PersonalityRules` are first guesses.
- **Single process:** two CLIs on the same DB would work (SQLite locking) but each has its own session; not tested.
- **Real provider choice (M1):** verify current models, prices, and SDKs from official docs at that time; nothing is hard-coded.
