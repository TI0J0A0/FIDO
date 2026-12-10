# Firmware notes

Code: [firmware/](../firmware/README.md). Board facts: [hardware.md](hardware.md). Character: [avatar/README.md](../avatar/README.md).

## Slice 1: face + battery (2026-12-09)

Scope chosen by the owner: show FIDO's face and read the battery, **fully offline**. Wi-Fi and the Core
link wait for the M5 gateway (authenticated API), so no credentials live on the device yet.

### Decisions

- **ESP-IDF + Espressif BSP** `waveshare/esp32_s3_touch_amoled_2_16` 2.0.2, LVGL 9.6, ESP-IDF 5.5.6
  (same stack verified on arrival). Versions pinned in `firmware/dependencies.lock`.
- **The face is plain LVGL objects** (rounded rectangles, a shadow for the eye glow), no images.
  Same idea as the HTML prototype: a pose table of numbers per look, eased every 33 ms, plus procedural
  motion (breathing, blinks, glances, chest scan). The SVG blur glow became an LVGL shadow.
- **Local look only from measured facts:** charging → charging look; battery ≤ 20 % (the Core's default
  `low_battery_threshold`) → low-battery look; otherwise idle. Mood, resting, listening, and so on stay
  the Core's decisions once connected.
- **Touch is cosmetic** (D25): a head tap plays a pat (∩ eye and hops), any tap makes the eye look there.
  It never changes the operational state. Each tap is reported as a proposed `device.touched` event.
- **PMU registers read directly** instead of vendoring XPowersLib. Registers checked against XPowersLib
  (`AXP2101Constants.h`, `XPowersAXP2101.tpp`):
  - STATUS1 0x00: bit 5 VBUS good, bit 3 battery present.
  - STATUS2 0x01: bits 7:5 charge state (`01` charging), bit 3 set when VBUS is absent.
  - ADC 0x34/0x35 battery (14 bit, high byte & 0x1F), 0x38/0x39 VBUS and 0x3A/0x3B system (& 0x3F).
  - 0xA4 battery percent.
  - The only write: enabling the battery/VBUS/system ADC channels in 0x30. **Charger settings are not
    touched** (unlike the Waveshare example, which sets 400 mA / 4.2 V and disables the TS pin).
- **Unknown stays unknown:** no battery → `level_percent: null`, `battery_mv: null`. "USB present but not
  charging" is never reported as `charging_started` (rule from the arrival log, D4).

### Verified on the board (2026-12-09, USB power, no battery)

- Boot is clean: 8 MB PSRAM found, CO5300 panel and touch registered, AXP2101 answers.
- First event: `level_percent: null`, `battery_present: false`, `usb_power: true`, `charging: false`,
  VBUS 5140 mV, system 3729 mV. Matches the arrival test with the Waveshare example (5.14 V / 3.73 V).
- Owner check: the face renders, blinks, glances, and reacts to taps (head pat, look toward the touch).
- Serial capture during the owner's taps (2 min): 4 `device.touched` events (1 `head`, 3 `elsewhere`),
  the periodic `battery_updated` repeated after ~60 s, no errors. The `body` region was not tapped yet.
- Image size: ~0.4 MB of code in an 8 MB app partition; internal RAM 61 % used (LVGL buffers).

### Animation lessons (owner feedback, 2026-12-09)

- **v1 "trembled":** breathing moved the whole 480x480 body in 1 px steps. Each step redraws the full
  screen in 50-line chunks with no tear protection (`tear_avoid_mode` NONE in the BSP), so the body
  looked like it was shaking, and the small blinks and glances got lost.
- **Fix:** the body only moves when the look changes (an eased crouch, then still). Frequent motion stays
  in small areas: a head group that hops on a pat, the eye (glances ±20 px, 0.26 s blinks), the ears
  (each twitches on its own rhythm), and the chest. "Breathing" is now the eye glow pulsing.
  Owner check: **no trembling**, motions visible.
- **Measured:** about 30 rendered frames per second (the 33 ms timer), 11-13 ms per frame render+flush
  (`fido_face: perf:` log every 5 s). Rendering speed was never the problem.
- **Crash found while measuring:** logging a `float` (`%.1f`) from an LVGL timer overflowed the LVGL
  task's small stack. The board rebooted every 5 s, USB dropped each time, and recovery needed BOOT +
  replug. Rule: integers only in LVGL callbacks, or hand work to another task.

### BSP 2.0.2 quirks found

- `bsp_display_lock(0)` does **not** block, although the header says so: the LVGL adapter treats 0 as
  "don't wait" and only a negative timeout as "forever". Use `bsp_display_lock((uint32_t)-1)`.
- `bsp_display_lock()` returns `bool` but passes through an `esp_err_t`, so success (`ESP_OK` = 0) reads
  as `false`. Don't branch on its return value.
- First version hit both: `Failed to acquire LVGL lock` at boot. Fixed in `main.c` (`display_lock()`).

### Not yet verified

- Charging and low-battery looks on real hardware (no battery owned yet). Logic is exercised only by
  reading the code; test when the battery arrives (check the plug polarity first, hardware.md step 8).
- Power draw with the face running vs. screen off.

## Slice 2: Wi-Fi voice (2026-12-09)

Hold the user button (GPIO18), speak, release: the board records, sends the WAV to the gateway
([gateway.md](gateway.md)), plays the reply, and shows the Core's expression. Files: `net.c` (Wi-Fi,
HTTP/HTTPS client, boot probes), `voice.c` (button, codecs, WAV in/out), `Kconfig.projbuild`.

### Decisions

- **Settings in Kconfig** (`idf.py menuconfig` -> "FIDO device"): two Wi-Fi networks, gateway URL, device
  token, button GPIO, speaker volume, mic gain. They live in the git-ignored `sdkconfig`; the owner types
  Wi-Fi passwords.
- **Settings screen (D43, `settings.c`):** swipe left from the right edge of the face. Wi-Fi (scan, pick,
  type the password, forget), brightness, volume (beeps at the new level), and device info (battery, Core
  online, firmware, uptime, free RAM). Networks joined there are saved in NVS (`fido_wifi`, up to 4,
  newest first) only after they give an IP, and are tried before the menuconfig ones. Brightness and
  volume are saved in NVS (`fido`). The screen is built when opened and deleted when closed (no RAM or
  CPU while FIDO is shown); it closes after 90 s without a touch, or when the talk button is pressed.
  Labels are in English because LVGL's built-in fonts have no accented letters.
- **Wi-Fi reconnects from a timer:** the old handler slept 2 s inside the event loop, which blocked every
  other Wi-Fi and IP event meanwhile.
- **One sample rate:** mic and speaker share an I2S bus, so both run at 16 kHz / 16-bit stereo; the
  board sends mono and the gateway resamples replies to 16 kHz mono.
- **Audio in PSRAM, one turn at a time:** a 15 s buffer (~480 KB); replies up to 1.5 MB. Nothing is stored.
- **Face activities:** listening (eye wide, ears up), thinking (eye circling, fast chest scan), speaking
  (eye and chest follow the voice level), confused ("?" on errors). The Core's expression modulates idle.
- **Wi-Fi power save off:** the dozing radio missed packets; voice drains far more than the radio.
- **Mic gain 30 dB:** 24 dB was quiet (arrival test), 33 dB clipped (peak 32767).

### Memory: Wi-Fi and the display compete for internal RAM

The first Wi-Fi build broke the display (`spi transmit color failed: ESP_ERR_NO_MEM`) and then Wi-Fi
(`Expected to init 6 rx buffer, actual is 5`). Fixes, measured with a boot-time RAM log:

| Change | Internal RAM free after display |
|---|---|
| Before | ~75 KB |
| LVGL hot paths out of IRAM (`LV_ATTRIBUTE_FAST_MEM_USE_IRAM` off) and 32 KB data cache | ~200 KB |

Also: Wi-Fi/LWIP and mbedTLS buffers allocated in PSRAM, 64 KB of internal RAM reserved for DMA, fewer
static Wi-Fi RX buffers. After Wi-Fi and audio, ~160 KB internal RAM stays free; the face still runs at
~150 frames per 5 s.

### Network lessons

- **Client isolation:** on the home router the board reached the internet but never the Mac (ARP
  `incomplete`, no other neighbors visible). Fixed by going over the internet with Tailscale Funnel (D34).
- **iPhone hotspot:** needs "Maximize Compatibility" (2.4 GHz), and its name uses a curly apostrophe
  (U+2019): typing `'` gives Wi-Fi reason 201 (network not found).
- The boot probes (`internet`, `gateway`) tell these cases apart in one log.
- Opening the serial port resets the board (USB-JTAG), so capture logs before starting a test.

### Not yet verified

- A white screen seen once during a voice turn over Funnel; not reproduced (it may have been a reset
  while the serial port was opened). Watch for it.
- Battery-powered voice turns, and behaviour when Wi-Fi drops mid-turn.

## Slice 3: voice commands and lower latency (2026-12-10)

- **Commands (D36):** the gateway answers `X-Fido-Command` with an empty body. `volume_up/down` change
  the codec volume by 10 (10-100) and store it in NVS (`fido/volume`); `sleep` dims the screen to 12,
  closes the eye, darkens the chest and shows "z"; `wake` (voice or a tap) restores it and posts
  `device.woke`. Each plays a short triangle-wave chime (two or three 110 ms notes).
- **Persistent connection:** one `esp_http_client` handle for voice turns; the second turn connected in
  2 ms instead of ~2.1 s. A stale connection is detected before any reply byte and retried once.
- **Streamed playback:** the reply is decoded and written to the speaker chunk by chunk; WAV replies
  (header parsed incrementally) still work.
- **ADPCM (D37):** `adpcm.c`, identical to the gateway's Python codec. Upload of 5 s of speech dropped
  from up to 2 s to 0.3 s; the reply streams in real time.
- **TCP windows** 16 KB (send and receive), receive mailbox 32, buffers in PSRAM.
- **Mic gain 27 dB:** 30 dB still clipped (peak 32767) when speaking close.
- Logs per turn: `turn timing (ms): connect, upload, server, stream | stt= reply= tts=`.

## Slice 4: a livelier screen (D39, 2026-12-11)

- **Clock:** `fido_clock.c` fetches `GET /v1/sync` (Unix time + the owner's UTC offset), sets the
  system time, re-syncs every 3 h (every 5 s until the first success). No SNTP or timezone database.
- **Sky:** the screen background is a vertical gradient by time (night 19-5, dawn 5-7, day 7-17,
  dusk 17-19) with a ground strip, a sun (6:00-18:00) or moon on an arc behind FIDO, 14 twinkling
  stars, and two drifting clouds by day. Black, as before, until the clock is known.
- **Gestures** (screen events PRESSED/PRESSING/RELEASED): a stroke of 140 px on the head = pet (squint,
  ears back, hearts; posts `device.petted`); tap on the eye = blink; double tap (< 0.4 s) = trick
  (double hop, wiggling ears, hearts); swipe down = status panel (clock in 48 px, battery, Wi-Fi,
  timer), swipe up or tap closes it, auto-closes after 6 s.
- **Hearts:** one 28x28 ARGB8888 image drawn at boot from the heart curve with 3x3 supersampling,
  shared by six floating instances.
- **Idle life:** after 45 s without touch or voice, every 25-60 s a yawn, a stretch or a slow look
  around (more yawns at night); eyes a bit heavier from 22:00. Nap after 5 min idle (2 min at night):
  same as "vai dormir", posts `device.idle`; any touch wakes him and may start a topic.
- **Timer:** one at a time, counted on the board (rings without Wi-Fi). Bell chip at the top right; at
  the end: alert face, blinking bell, amber chest, chime, then the spoken reminder from the gateway
  (or a longer chime offline).
- The persistent HTTPS connection now serves `/v1/voice`, `/v1/topic` and `/v1/reminder`
  (`esp_http_client_set_url` keeps the connection for the same host).
- Measured: 30 fps, 12 ms per frame with the night sky; app 1.6 MB (80% of the partition free).

## Next slices

1. Battery arrives: verify charging/low-battery looks, percent accuracy, and voice on battery.
2. Send `FIDO_EVT` battery/charging events to `/v1/events` (code exists: `net_post_event`).
3. Stream audio instead of buffering. (Wi-Fi setup without menuconfig: done on the device, D43.)
