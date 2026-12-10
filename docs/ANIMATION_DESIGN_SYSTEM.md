# FIDO animation design system

How FIDO's face moves, and the rules every new animation follows. FIDO should feel alive through
small, meaningful movement, while staying responsive, efficient and dependable.

Status: **M0 baseline (2026-12-11).** Rules written; nothing in the firmware changed for this document.
Code references are to `firmware/main/face.c` unless stated.

## 1. Current pipeline (verified in code)

| Piece | Where | Facts |
|---|---|---|
| Renderer | LVGL 9.6 through `esp_lvgl_adapter` (BSP 2.0.2), FreeRTOS LVGL task | `bsp_display_start()`, no tear avoidance (`TEAR_AVOID_MODE_NONE`), `LV_DEF_REFR_PERIOD` 15 ms, RGB565 |
| Animation clock | `tick()`, an `lv_timer` every `TICK_MS` = 33 ms | `dt` is a **constant** 33 ms, not the measured elapsed time |
| Pose | `face_pose_t` (body_y, lid, cheek, eye_scale, eye_opa, glow_speed); `POSES[]` per power state | Ears, gaze, hop and chest are computed directly in `tick()`, not part of the pose |
| Easing | `approach(cur, target, rate)`: `cur + (target - cur) * rate`, per tick | Rates 0.1-0.2; frame-rate dependent |
| Randomness | `frand(a, b)` on `esp_random()` | Not seedable (no host tests) |
| Transients | `pat_t`, `trick_t`, `yawn_t`, `stretch_t`, `sweep_t`, `blink_t`, `heart_t[]` count down by `dt` | Envelope `sinf(pi * progress)`; repeated triggers restart the countdown |
| Touch | `on_press` / `on_pressing` / `on_release` on the screen object (LVGL task) | Only set state and call `on_touch` -> `voice_on_touch()`, which sets flags; no network |
| Other writers | `voice.c` (activity, expression, sleep, timer, alarm, Wi-Fi), `main.c` (power state, battery), `fido_clock.c` (time) | Always under `bsp_display_lock`; `face_idle_seconds()` is read without the lock (benign float race) |
| Instrumentation | `perf_log()` every 5 s: frames and average render+flush ms per frame | Averages per 5 s window; no per-frame maximum or missed-deadline count |

**Layer order as implemented in `tick()`** (later wins): power pose (`POSES[state]`) -> Core expression
(idle only) -> night heaviness -> activity (listening, thinking, speaking, confused) -> sleep ->
yawn / stretch / look-around -> pat -> trick -> alarm. Blink, gaze and ears are resolved after the pose.

### Baseline measurements (board on USB, iPhone hotspot, night sky, brightness 80)

From 200 `perf:` windows (each the average of ~150 frames over 5 s) during the D39 tests:

| Metric | Value | Note |
|---|---|---|
| Frame rate | ~30 fps (150-152 frames / 5 s) | Matches `TICK_MS` |
| Avg render+flush per frame | median 20 ms, p95 22 ms, max 30 ms | Max is a **5 s average**, so single-frame spikes are hidden |
| Right after boot (idle, night sky) | 12 ms | Rises to ~20 ms after interaction; cause not isolated yet |

**Not measured yet:** per-frame maximum and dropped frames; render vs. transfer time; heap/PSRAM over
hours; current draw of any state (no battery installed, see hardware.md). Hardware acceptance of
anything below is **pending** until measured.

## 2. The fourteen rules

Each new animation must state: **purpose, layer, parameters it owns, blend policy, lifecycle, and
how it was measured.** Use the checklist in section 4.

### Rule 1: Animate numbers, not frames
A look is a target in `face_pose_t` (or a bounded modifier of it); `approach()` moves the current
value toward it. No GIFs, video, sprite sheets or full-frame animation. New parameters join the pose
rather than being written directly in `tick()` when they need easing.
*Gap:* `dt` and `approach()` assume 33 ms per tick, so a stall slows animations down instead of
catching up. Planned fix (M1): measure elapsed time, clamp it (e.g. at 100 ms), and make the rate
time-based (`1 - powf(1 - rate, dt / 0.033f)`), which keeps today's feel at 30 fps.

### Rule 2: Keep dirty regions small
Frequent motion only in small objects: eye, eyelid, cheek, ears, head hop (240x210), chest segments,
hearts (28x28), stars, clouds. The whole body (`rig`, 480x480) moves only for crouch and stretch.
Check `perf:` after every change; **28 ms average is the review threshold**, 33 ms the deadline.
*Watch:* the sky gradient is drawn under every moving object, so each small area now costs more than
on plain black; the status panel (360x200) slides over ~8 frames when opened.

### Rule 3: Respect layer precedence
From lowest to highest: (1) measured facts (battery, charging), (2) Core expression, (3) activity,
(4) sleep, (5) transient reactions (pet, trick, yawn), (6) alarm. Combine with `fmaxf`/`fminf` where a
parameter has a meaningful direction (lid can only get heavier from a yawn), clamp to valid ranges,
and never let a decoration hide an alarm, a low-battery cue or a connectivity cue.
*Verified:* alarm is applied last, so it wins over pet, trick and sleep; `ring_timer()` also wakes
FIDO. *Gap:* there is no offline cue on the face (only a "?" after a failed turn and the Wi-Fi icon in
the status panel).

### Rule 4: The board renders; the Core owns personality
The board owns cosmetic behavior and measured facts (blink, hearts, sky, battery, touch). The Core
owns mood, familiarity, interests, memory, paid AI calls and when to speak first. The board only
reports events (`device.petted`, `device.idle`, `device.woke`) and shows a local reaction at once,
without waiting for the Core. Duplicate events are harmless (pet cooldown in the Core, D39).

### Rule 5: Every transient has a lifecycle
A countdown (`*_t`) with start, peak and end, shaped by `sinf(pi * progress)` with progress clamped
to [0, 1]. It must end on its own even if the network fails, the screen sleeps, or another event
interrupts. Current policy for repeats: **restart** (petting keeps refreshing `pat_t`). Document any
other policy (queue or ignore) when adding one.

### Rule 6: Controlled variability
Bounded randomness with `frand`: blinks every 2.5-6 s, glances every 1.5-4 s, idle acts every 25-60 s
after 45 s alone. Gate by context: no idle acts while speaking, listening, sleeping, charging or with
low battery (already in `tick_idle()`). Randomness never changes Core-owned personality.
*Gap:* not seedable, so no deterministic host tests yet.

### Rule 7: Never block rendering
`tick()` and touch handlers do bounded math and set flags. Network, audio and waits live in the voice
task (`voice.c`) and clock task (`fido_clock.c`). No per-frame heap allocation (`refresh_status()`
formats labels once per second while the panel is open).

### Rule 8: Keep avatar v1's identity
Colors from `avatar/v1/index.html`, as defined at the top of `face.c`: teal `#4DF5D8`, amber `#FFB547`,
shell `#E3DDCF` / `#B8B1A1`, visor `#081013`, collar `#E8604C`. Rounded, simple shapes. Dark
backgrounds suit the AMOLED, but power savings are claims only after measurement.

### Rule 9: Every animation has a purpose
It conveys a state, gives touch feedback, or adds a subtle sense of life. Record the purpose. Calm idle,
never anxious.

| Animation | Purpose |
|---|---|
| Blink, glances, ear twitch, eye glow "breathing" | Alive at rest |
| Ears up, wide eye | Listening |
| Eye circling, chest scan | Thinking (waiting for the Core) |
| Eye and chest follow the voice | Speaking |
| "?" and tilted look | Something failed |
| Squint, ears back, hearts | Being petted |
| Double hop, ear wiggle | Trick (double tap) |
| Yawn, stretch, look around | Alone for a while |
| Closed dim eye, "z" | Sleeping |
| Wide eye, ears up, amber chest, blinking bell | Timer ringing (highest priority) |
| Sky, sun/moon, stars, clouds | Time of day |

### Rule 10: Separate emotion from expression
A Core mood is not a fixed face. Today the Core sends a category (`neutral`, `happy`, `curious`,
`calm`, `tired`) and the board applies a small idle modifier (`happy` -> cheek 0.35, not a permanent
grin). Activity and context still decide the final pose. Missing or unknown expression = neutral.

### Rule 11: Continuous intensity
Where the protocol allows, map intensity in [0, 1] to bounded parameters instead of new looks. Today
only categories exist; a future, backward-compatible header (for example `X-Fido-Intensity`) could
scale the modifier. Valence, intensity and energy stay separate ideas.

### Rule 12: Consistent body language
| State | Today | Proposal (only after review) |
|---|---|---|
| Curious | Eye 1.1x | Small gaze offset up and to one side |
| Listening | Ears up, wide eye, centered gaze | Keep |
| Thinking | Small circling eye, fast chest scan | Keep |
| Speaking | Eye/chest follow level | Keep |
| Confused | "?" and gaze to the side | Keep |
| Happy | Cheek 0.35 | Plus a softer ear twitch |
| Tired | Lid 0.35, dimmer eye | Slower blinks and glances |
| Charging | Crouch, bolt, amber chest fill | Keep |
| Offline | **Nothing on the face** | Slow "searching" glances plus a small Wi-Fi-off icon |
| Alarm | Wide eye, hop, amber flash, bell | Keep |

No claims of seeing the owner: the board has no camera.

### Rule 13: Adapt animation to energy and activity
Experimental targets: 30 fps while interacting, 15-20 idle, 10-15 low battery, 1-5 or event-driven
while sleeping. Requires Rule 1's time-based easing first (so a lower rate does not slow motion), and
a battery-side current measurement to prove it saves anything. Touch wake, timers and alarms must stay
immediate.

### Rule 14: Prevent visual regressions
Check interpolation bounds, transient completion, layer conflicts, repeated gestures, sleep/wake,
alarm priority, battery changes, Core offline, delayed replies and audio during animation. Pure logic
should get host tests (the way `adpcm.c` is compiled and compared on the Mac); display, audio and power
acceptance needs the real board.

## 3. Risks found in the baseline

1. **Frame-rate dependent motion** (Rule 1): constant `dt` and per-tick `approach` rates.
2. **No offline cue on the face** (Rules 3 and 12).
3. **`perf:` hides spikes** (averages over 5 s); no worst-frame or missed-deadline count.
4. **`F.t` is a float of seconds since boot:** after ~11 days its resolution drops to ~0.06 s, which
   can make blinks and waves step visibly. Wrap it or use integer milliseconds.
5. **No host tests** for the pose logic: everything sits inside `face.c` next to LVGL calls.
6. Frame time rose from 12 ms (boot) to ~20 ms after interaction; cause not isolated.

## 4. Checklist for a new animation

- [ ] Purpose (Rule 9) written in the table above
- [ ] Layer (Rule 3) and the parameters it owns; blend policy (`fmaxf`, `fminf`, additive, exclusive)
- [ ] Lifecycle (Rule 5): duration, envelope, what happens if triggered again
- [ ] Small dirty area (Rule 2); `perf:` before and after, on the board
- [ ] No blocking work in `tick()` or touch handlers (Rule 7)
- [ ] Colors and shapes from avatar v1 (Rule 8)
- [ ] Device vs. Core ownership respected (Rule 4)
- [ ] Tests: host test for pure logic, manual board test listed in section 5

## 5. Hardware test scenarios (manual until instrumented)

Idle for 5 minutes; repeated petting; tap on the eye; double tap; listen -> think -> speak; speech with
hearts; sleep and touch wake; simulated low battery; charging; Wi-Fi off and back; timer alarm while
sleeping, while petting and while speaking. Record firmware commit, brightness, power source, network
and duration. Never record estimates as measurements.

## 6. Plan (each step reviewed before it starts)

| Step | Change | Proof |
|---|---|---|
| M1a | **Done (V0, 2026-12-10).** Elapsed-time `dt` with a 100 ms clamp, time-based `approach`, `F.t` rebased hourly | Same look at 30 fps; induced-stall test not run yet |
| M1b | **Done (V0).** `perf:` adds worst frame, frames over 28 ms, worst tick cost and worst gap | It showed 61-67 ms crouch spikes and the 32-34 ms head hop that averages hid |
| M1c | Move pure pose/blend logic to a file compiled on the Mac for tests | Host tests for bounds, lifecycles and alarm priority |
| M2 | Offline cue (searching glances + Wi-Fi-off icon), tired/curious refinements | Board test with Wi-Fi off |
| M3 | Lower frame rate when idle or sleeping | Before/after `perf:` and battery-side current |
| M4 | Regression pass, decisions, rollback notes | Section 5 scenarios on the board |
