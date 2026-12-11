# FIDO visual design 2.0

Status: **V0 and V1 implemented (2026-12-10), the rest is a proposal.** V1 was measured on the board
with the face demo (section 7); V2-V5 have not run anywhere. Colors, effects and costs are
design suggestions until each stage is measured on hardware ([ANIMATION_DESIGN_SYSTEM.md](ANIMATION_DESIGN_SYSTEM.md),
rule 14). This is an evolution of avatar v1, not a new visual architecture: same `face.c`, same LVGL
objects-and-timer pipeline, same layer order.

## 1. Character: "retro-futuristic companion"

A small companion that mixes a robot pet, a digital character and an AI. It should not look like a
children's toy or like a generic assistant UI. Emotion comes from the **eyes, ears and posture**, never
from text or emoji.

| Part | v1 today (`face.c`) | 2.0 |
|---|---|---|
| Head | Cream rounded shell `0xE3DDCF` | Matte beige `0xE6E0D2`, plus small tech details: a forehead seam and side bolts |
| Visor | `0x081013`, 4 px edge | Deeper black `0x05080A`, so it reads as "off" on the AMOLED |
| Eyes | **One** teal eye (round, `∩` via a cheek mask, lid) | **Two** teal pill eyes `0x4DF5D8`, each with its own scale and lid (asymmetry gives curious and confused looks), `∩` arc, closed `‿` |
| Ears | Fixed flaps with amber tips | Articulated: rotate from the base (perked, cocked, back, drooped) |
| Cheeks | none (the "cheek" is a mask that makes the `∩` eye) | Two soft amber `0xFFB547` glows, on in happiness and affection |
| Body | Compact, `0xB8B1A1`, four legs | Same shape, lighter beige `0xCFC7B6`, side vents |
| Chest | Five-segment status bar | **Core** that pulses like breathing, inside a ring of 8 segments that keeps the status jobs (voice level, charge fill, low battery) |
| Collar | Red collar, "F" tag | Unchanged (identity) |

Two eyes change one v1 trait (one eye). The brief asks for "olhos" and the mockup shows them. If the
owner prefers the single eye, every other item still applies.

## 2. States: character and world react together

| State | Character | Background | How on the board (cheap version) |
|---|---|---|---|
| Happy | `∩` eyes, ears perked, cheeks on | A few rising sparkles | ≤ 6 small images sharing one ARGB sparkle, like the hearts |
| Curious | Head tilted, one eye bigger, one ear cocked | Subtle light | Set once at the transition (no animated glow) |
| Listening | Big attentive eyes, ears up | Simplified, still | Clouds stop, stars stop twinkling, dimmed sky palette |
| Thinking | Looks up | Small luminous dots | 3 small dots orbiting near the head |
| Speaking | Eyes and core follow the voice | Stable | Clouds and twinkle paused |
| Affection | Eyes closed `∩`, cheeks bright, ears back | Floating hearts | Existing hearts (D39) |
| Sleeping | Lying down, ears drooped, `‿` eyes | Dark sky and stars | Night palette whatever the hour |
| Charging | Slow breathing, core ring fills | Faint teal glow on the ground | Teal 2 px strip on `F.ground`, slow opacity pulse |
| Low battery | Heavy lids, dim eyes | Reduced light | **Pure black sky** (saves power, which is the point of this state) |
| Offline | Unequal eyes, head tilt: confused | Desaturated | Gray palette computed once from `SKIES` (luma) |

Dimming and desaturation are **palette swaps applied once**, not full-screen overlays: an overlay would
make every redraw of every area blend one more layer.

The head icons that work like text go away when their body language is validated: `z` (sleep) and `?`
(offline). The bolt and battery icons stay until the new charging and low-battery cues are tested,
because they carry information, not emotion.

## 3. The world that follows the owner's (future)

| Context | Look | Cost note |
|---|---|---|
| Rain | Small drops | ≤ 28 thin objects, each a tiny dirty area |
| Storm | Dark clouds, occasional lightning | The flash redraws the whole screen: at most once every few seconds |
| Cold | Small snowflakes | ≤ 24 dots |
| Heat | Stronger light | Palette swap |
| Christmas | Garland of slow blinking lights | 11 dots, opacity only |
| Birthday | Confetti | ≤ 26 small rectangles |

Needs a data source. The date already comes from `/v1/sync`; the owner's birthday would come from the
Core's memory. **Weather needs an external service: choosing one is the owner's decision** (cost,
privacy: it needs an approximate location). The Core would send a context field in `/v1/sync`, so the
board never talks to a weather API.

## 4. Technical rules (480×480 AMOLED, ESP32-S3)

1. The background is mostly static; only small regions animate.
2. Scene changes are slow and rare. Palettes change at transitions, not every frame.
3. Pure black `#000000` where power matters: the night top of the sky, sleep, low battery.
4. No heavy particles, dynamic shadows or real-time 3D. Particles: ≤ 28 small objects on screen.
5. Procedural motion through the existing `face.c` system: poses are numbers, `tick()` eases them.
6. Keep frames ≤ 28 ms (today's baseline: median 20 ms, p95 22 ms, worst 5 s window 30 ms).
7. FIDO stays the main element: world effects sit behind him, and only hearts and sparkles go in front.
8. The 14 rules of [ANIMATION_DESIGN_SYSTEM.md](ANIMATION_DESIGN_SYSTEM.md) apply.

## 5. Risks

| Risk | Why | Plan |
|---|---|---|
| Head tilt | Rotating the 240×210 head group in LVGL renders it through a layer each time anything in it changes (blinks, eyes) | Measure it alone (V4). Fallback: fake the tilt with asymmetric ears and eyes and a small sideways shift |
| Ear rotation | Rotated images cost more than plain boxes | Pre-render the ear as one ARGB image at boot (like the heart) and rotate that; ears are small |
| Bright day sky | A blue sky lights most pixels: more current on battery | Measure with the power protocol (hardware.md); consider a darker day palette |
| `face.c` size | Already 985 lines | Split the sky and world into `face_world.c` when V3 starts |
| Hard to test every state | Real events are needed to reach each state | A `FIDO_FACE_DEMO` menuconfig option that cycles the states, off by default |

## 6. Stages (each one reviewed, flashed only with the owner's OK)

| Stage | Change | Done when |
|---|---|---|
| V0 | Prerequisites from the animation plan: M1a (time-based motion) and M1b (worst frame in `perf:`) | Same look; the log shows spikes |
| V1 | Two eyes, cheeks, chest core and ring, palette 2.0, `FIDO_FACE_DEMO` | Every state readable on the board; p95 ≤ 28 ms, worst frame logged |
| V2 | Articulated ears (done, section 7b) | Ear poses per state; perf unchanged within 2 ms |
| V3 | Background reactions per state (section 2), `z` and `?` removed (done, section 7c) | Demo cycle on the board; perf within budget |
| V4 | Head tilt experiment, then keep or fall back (done: fallback kept, section 7d) | Measured cost written down; decision recorded |
| V5 | World: date events first (Christmas, birthday); weather only after the owner picks a source (date events done, section 7e) | Each effect within budget |
| V6a | FIDO in the scene (section 8): a small far FIDO walks along the horizon (done, section 7f) | Walk cycle on the board; perf within budget while walking |
| V6b | Run to the front: the far FIDO grows in 3-4 fixed sizes, then the full FIDO takes its place (done, section 7f) | Under 1 s; worst frames logged and accepted by the owner |
| V6c | Triggers: idle → wander off, touch or talk button → come running, night → lie down on the horizon (done, section 7f) | Real state always wins (FIDO comes to the front before speaking) |

## 7. V0 + V1 results (board on USB, night sky, brightness 80)

Built: time-based motion (`approach` scales by elapsed frames, `dt` clamped at 100 ms, `F.t` rebased
every hour), the extended `perf:` line, style setters that skip unchanged values, two eyes with their
own lids and smile discs, amber cheeks, the breathing core with 8 status dots, palette 2.0, seam,
bolts and vents, and `CONFIG_FIDO_FACE_DEMO` (off by default).

Measured with the demo (10 s per look, two cycles). Each `perf:` window is 5 s and can straddle the
change of look, so a window right after a change includes the transition:

| Look | Render avg (ms) | Worst frame (ms) | Note |
|---|---|---|---|
| neutral, calm, tired, confused, speaking | 15-18 | 23-27 | |
| happy, curious, listening, thinking | 16-19 | 29-34 | 1-5 frames over 28 ms per 5 s |
| affection | 15 | 23 | after the fix below |
| sleeping, charging, low battery, alarm | 16-21 | 61-67 | the spikes are the crouch: moving the body redraws the whole screen |

- v1 baseline for comparison: median 20 ms average per frame (ANIMATION_DESIGN_SYSTEM.md).
- **Fix found by measuring:** the head hop during petting and the alarm moved the whole 240x210 head
  every frame and ran 32-34 ms on average (budget 28). The hop now plays only for the short double-tap
  trick; petting and the alarm show it with eyes, cheeks, hearts, ears and the ring.
- **Open:** the crouch transitions (61-67 ms frames for about a second). Candidate fix for V3: move only
  the legs, or crouch in a few large steps instead of every frame.
- tick() itself costs 0.8-2.2 ms per frame at worst.
- Normal (non-demo) build on the board, idle look: avg 3-4 ms, worst 15-17 ms per 5 s window after the
  first frame. The overnight "board stopped answering" was the USB log going silent, not a hang (D42).
- **Not verified:** how the looks read to a person (needs the owner's eyes).

The interactive mockup in the conversation (browser canvas at 480×480, same geometry as `face.c`) is a
design aid only: browser timing says nothing about the board.

## 7b. V2 results: articulated ears (2026-12-10, day sky, brightness 80)

Built: each ear turns around its base, with an eased pose per state (`ear_lift`, `ear_l`, `ear_r` in
`face_pose_t`) plus quick extras: a random twitch every 4-10 s, a happy wag, a wiggle for the
double-tap trick, a shiver in the alarm, and a bob with the voice while speaking.

| Look | Ears |
|---|---|
| neutral | upright, a twitch now and then |
| happy | slightly out, gentle wag |
| curious | left perked, right tilted out |
| calm / tired | relaxed / hanging |
| listening | up and forward |
| thinking | one ear cocked |
| confused | one down, one up |
| affection | back and flat |
| sleeping | flat to the sides |
| charging / low battery | relaxed / hanging |
| alarm | up, shivering |

- **First try, measured and dropped:** turning the ear objects with LVGL's `transform_rotation`
  renders each ear into a layer and rotates it pixel by pixel: 35-40 ms frames whenever an ear moved,
  up to 25-29 frames over budget per 5 s. Moving the ears out of the head group did not help.
- **What shipped:** every 5 degrees from -70 to 70 is drawn once at boot (rounded-box distance field,
  antialiased edges) into ARGB8888 sprites in PSRAM; moving an ear swaps the sprite. Cost: 556 KB of
  PSRAM and ~0.7 s more at boot.
- **A/B on the board, same session and sky, demo build** (V1 vs V2, per 5 s window): averages equal
  or within 2 ms in most looks, up to 3 ms in three windows (speaking, confused, alarm); worst frames
  25-35 ms while ears change pose (V1: 19-31). The crouch spikes (66-70 ms) are unchanged.
- Normal build, neutral: avg 4-5 ms, worst 17-22 ms, 0 frames over budget.
- **Not verified:** how the poses read to a person.

## 7c. V3 results: the world reacts, cheaper crouch and night sky (2026-12-10)

Built (cheap versions from section 2):

| Look | World |
|---|---|
| listening | sky dimmed (palette at 55%), clouds and stars hold still |
| thinking | three teal dots circle above the head; sky holds still |
| speaking | sky holds still |
| happy | pale-gold sparkles rise beside him (6 images sharing one sprite) |
| curious | sky 15% lighter |
| sleeping | night sky whatever the hour, no sun |
| charging | faint teal strip on the ground, slow pulse |
| low battery | pure black sky, nothing else drawn |
| offline (Wi-Fi down) | gray palette (luma of the hour's sky, a bit darker) |

- The `z` (sleep) and `?` (confused) head icons are gone: eyes, ears and the sky carry those. The bolt
  and battery icons stay.
- Each sky change is one palette swap: one full-screen frame (~56-67 ms), not an overlay.
- **Crouch in steps:** the eased crouch now lands in 7 px steps, so a crouch costs two slow frames
  instead of about a second of them. The idle stretch no longer moves the body (ears up, eyes squeezed).
- **Night sky, found while measuring:** the 14 twinkling stars changed opacity every frame, each a
  separate small area to redraw and send: ~15-24 ms average at night (also in V1). Opacity now moves in
  steps of 32, so each star changes about once a second.
- **A/B on the board, same session, night sky, demo build** (per 5 s window): V2 averaged 15-24 ms with
  up to 20 frames over budget; V3 averages 2-12 ms with 0-6 over (mostly the single palette-swap or
  crouch-step frames). Normal build at night, neutral: avg 5-6 ms, worst 18-22 ms, 0 over.
- The demo now includes an `offline` look.
- **Not verified:** how the world reactions read to a person.

## 7d. V4 result: head tilt, measured and faked (2026-12-10, night sky)

- **Real rotation, measured and dropped:** turning the 240x210 head group 8 degrees with
  `transform_rotation` (curious and confused, demo build) gave 80-122 ms frames and up to 25 frames over
  budget per 5 s. Every blink or glance inside the head re-renders the whole head into a layer and turns
  it again. V3 in the same looks: one ~65 ms palette-swap frame, otherwise under budget.
- **Kept: a fake tilt.** A pose number `tilt` (-1..1) puts one eye up to 5 px higher than the other;
  with the asymmetric ears it reads as a tilted head. Curious tilts one way, confused the other. The
  eyes move every frame anyway, so it costs nothing measurable: same numbers as V3 in those looks.
- **Not verified:** whether the fake tilt reads as a tilt to a person.

## 7e. V5 results: date events (2026-12-10, night sky)

- **Where the decision lives:** the Core picks today's event and sends it in `/v1/sync` as `event`:
  `"birthday"` (the owner's birthday wins), `"christmas"` (December 1-25) or `""`. The board only
  draws it, and re-syncs right after local midnight so the event follows the date.
- **Birthday is personal data:** it is never in git. One line `FIDO_OWNER_BIRTHDAY=MM-DD` in the
  git-ignored `data/owner.env`; `scripts/run-gateway.sh` reads only that exact shape (the file is not
  executed). Without it there is simply no birthday.
- **Christmas:** a garland of 11 bulbs in a sagging line across the top, behind FIDO, blinking in a
  slow chase (all bulbs change together a little more than once a second). Measured: avg 5-6 ms, 0
  frames over budget. Bulbs have no glow: a shadow is recomputed on every redraw.
- **Birthday:** the garland in pastel colors plus confetti bursts of 4 s (on arrival, every 3 minutes,
  on a double tap). Weather (rain, snow) is still waiting for the owner to pick a data source.
- **Confetti, three fixes found by measuring:**
  1. 18 pieces anywhere: 41 ms average during a burst. Pieces crossing the head force the eye glows
     to be recomputed. Now 10 pieces, only beside FIDO.
  2. Still 72 ms frames: LVGL keeps at most 32 dirty areas per frame and redraws the whole screen past
     that. Each move adds two, and the happy sparkles add more. Now half the pieces move on each tick,
     and sparkles pause during a burst.
  3. Result: avg 13 ms, worst 33 ms, 3 frames over budget in the burst window; normal build, Christmas
     garland on: avg 5 ms, worst 16-23 ms, 0 over.
- **Not verified:** how the garland and confetti read to a person; the birthday path on a real birthday
  (tested with a unit test and the demo).

## 7f. V6 results: FIDO in the scene (2026-12-11, night sky)

- **Far FIDO:** a small side-view FIDO (64 x 56) drawn once at boot from rounded boxes into
  ARGB8888 sprites in PSRAM, like the ears: 4 walk frames, sitting and lying, each facing both ways,
  plus 3 front-view sizes for the run (scale 1, 1.7, 2.6). About 335 KB of PSRAM.
- **Wandering:** he walks along the horizon at 22 px/s, turns at the edges, and now and then sits
  for 3-6 s. Measured: avg 1-2 ms a frame (cheaper than home: the big FIDO is hidden).
- **Leaving and coming back:** full FIDO → big → medium → small (0.12 s each), then he walks off;
  coming back is the reverse, sliding to the center. About 0.4 s each way. Each trip has one
  ~41-43 ms frame (the big FIDO and the sprite swap places); accepted as a one-off.
- **Triggers:** 90 s with no touch or activity sends him for a walk. Any touch, the talk button,
  speaking, a timer alarm, a pat or a trick brings him back first: the real state always wins.
  Falling asleep while away, he lies down on the horizon instead of coming back.
- **Checked on the board:** the demo (`wander`, `wander_nap`), and the real trigger in the normal
  build ("scene: going for a walk" 90 s after boot). **Not verified:** coming back by touch and talk
  button on the real board (needs a finger), and how it reads to a person.

## 8. FIDO in the scene (owner idea, 2026-12-10; stages V6a-c)

FIDO walks around the background on his own, and runs to the front when called.

- **Why not move the full FIDO:** moving the body redraws the whole screen. The crouch already costs
  61-67 ms per frame (budget 28), so a large FIDO walking would stutter all the time.
- **Level of detail:** two FIDOs. A small, simple far FIDO (about 50-60 px) lives on the horizon:
  walk (2-4 leg poses), stop, sniff, sit, look at the sky. Its area is small, so it is cheap to redraw.
  The full FIDO is the one we have today.
- **Run to the front:** on a call, the far FIDO turns to the camera and grows in 3-4 fixed sizes, with a
  small dust puff, then the full FIDO appears in its place. Under 1 s; a few frames over budget are
  accepted, like the crouch.
- **Moments:** no talk for a while → wanders off; touch or talk button → comes running; night → lies down
  under the stars; a notification from the Core → comes carrying it.
- **Rules:**
  - The talk button stays push-to-talk. Pressing it may also bring FIDO running (you call, he comes),
    but it never gets a second meaning.
  - The real state always wins. If a voice reply arrives while FIDO is far, he comes to the front before
    speaking. `voice.c` keeps reading the real state, as with the demo.
  - Battery: wander in short bursts; most of the time FIDO stands still.
- **Order:** after the Wi-Fi drops are fixed and V3 has solved the crouch spikes, since both depend on
  moving large objects cheaply.
