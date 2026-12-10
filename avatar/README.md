# FIDO avatar

The character FIDO shows on the device's 480x480 AMOLED (see [docs/hardware.md](../docs/hardware.md)).
It is an **original design**: inspired by the idea of a sturdy work machine that acts like a loyal dog,
but not a copy of any existing character.

Open [v1/index.html](v1/index.html) in a browser. It has no dependencies and works offline. It starts in
demo mode; the buttons pick any `OperationalState` × `Expression` pair. Touching the screen stops the demo.

## v1 character (2026-12-09)

- **Body:** a small cream-colored robot, front view. Rounded head, compact chassis, four short legs
  (the back pair darker, peeking out). Black background, so the AMOLED stays mostly off.
- **Face:** no mouth. One glowing teal eye inside a dark visor. Every emotion comes from the eye's shape
  (round, `∩` happy arc, sleepy oval, X), plus a lid and a "cheek" that cover parts of it.
- **Dog cues:** two ear-flaps with amber tips, an antenna tail with a glowing tip that wags, and a red
  collar with an "F" tag.
- **Chest panel:** five segments. It is a small status bar: a slow scan when idle, voice level when
  speaking, filling up when charging, one red blinking segment on low battery.

## How it follows the Core

The avatar draws exactly the `VisualState` the Core returns (`src/fido/core/contracts.py`,
`derive_visual_state` in `core/personality.py`). The operational state wins. Expressions only modulate
`idle`, `listening`, `thinking` and `speaking`; in `resting`, `low_battery` and `charging` the Core pins
the expression (`calm`, `tired`, `happy`), and the avatar does the same.

| State | Look |
|---|---|
| `idle` | Slow breathing, random blinks and glances, an occasional ear twitch |
| `listening` | Ears straight up, body still, a ring pulses around the eye, sound waves at both sides |
| `thinking` | Eye shrinks, three dots orbit it, head sways, chest scans fast |
| `speaking` | Eye and visor bars pulse with the voice envelope; chest shows the level |
| `resting` | Lies down (legs tucked), ears flat, eye closed, floating "z" |
| `low_battery` | Half crouched, dim, amber sleepy eye, red battery icon, one red chest segment |
| `charging` | Lies down content, closed `∩` eye, lightning bolt, chest fills up in amber |
| `offline` | Grayscale, X eye, frozen, no-connection icon |

| Expression | Modifier |
|---|---|
| `neutral` | none |
| `happy` | `∩` eye, small hops, fast tail wag |
| `curious` | head tilt, one ear cocked, bigger eye, more glances |
| `calm` | slightly lowered lid, slow breathing and tail |
| `tired` | sleepy oval eye, ears drooped, body lower, tail down and still |

## Touch reactions (v1.1, 2026-12-09)

Click or touch the screen in the prototype. The hit test follows the current pose, so a crouched or
lying FIDO is hit where it is drawn.

| Gesture | Where | Reaction |
|---|---|---|
| Tap | head | Pat: happy `∩` eye, small hop, fast wag, ears back, hearts |
| Drag | head or eye | Petting: happy eye while dragging, head leans toward the finger, a heart now and then |
| Hold ≥ 0.55 s | head or eye | Relaxes while held: ears down, slow breathing, head leans |
| Tap | eye | Boop: quick startle (eye shrinks, pops), ears up, "!" |
| 3 taps in 2 s | eye | Dizzy: orbiting dots and a head wobble, then back to normal |
| Tap | body | Tickle: wiggles, chest lights up in a wave |
| Tap | ear | That ear flicks |
| Tap | elsewhere | Looks at the spot and tilts the head, ear on that side up |
| Finger down | anywhere | The eye follows the finger |

Reactions depend on the operational state: full in `idle`/`listening`, smaller in `charging` (75%),
`speaking`/`thinking` (55%) and `low_battery` (40%). In `resting` a tap only makes FIDO peek and fall back
asleep, and petting makes it smile in its sleep. In `offline` there is no reaction.

Rules behind it:
- **Touch is local and cosmetic.** A reaction is a short pose overlay (`REACT` and `withReactions()`),
  so it feels instant. It **never changes the operational state**: waking up, starting to listen, and so
  on stay the Core's decision.
- Reactions respond and never ask for attention. Nothing is "hurt": a boop is a playful startle.
- Single touch only, matching the board (the CST9220 reports one point; LVGL gesture recognition is
  off by default). Drags are detected from press/move/release, so no gesture driver is needed.

**Next step for the Core (M5):** report touches as an event, for example
`device.touched {region, gesture}` with `source=device`. Whether a pat should count toward
familiarity or mood is an open question: it would need a cooldown like D7, so repeated petting can't
inflate the values.

## Porting to the device (M6)

Every look is a **table of numbers** (`targetPose()` in `v1/index.html`): body offset, leg scale, head
tilt, ear angles, lid and cheek position, eye scale/openness/color, bob and wag amplitude and speed, and
overlay opacities. Each frame eases the current numbers toward the target, then adds procedural motion
(breathing, wag, blinks, glances, speech envelope).

That model maps directly onto LVGL 9 on the ESP32-S3: each part becomes an `lv_obj`/image with
transforms, the pose table becomes a C struct per state, and the easing runs in an `lv_timer`.
Things to verify then: the SVG blur glow likely needs pre-rendered sprites, and frame rate at 480x480
with several rotated layers must be measured on the board, not assumed.

## Not in v1

- IMU reactions (pick-up, shake), and side or walking views.
- Real speech amplitude: `speaking` uses a fake envelope until M3 audio exists.
- Final palette and proportions: tune on the real AMOLED, since colors look different on OLED.
