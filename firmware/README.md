# FIDO device firmware

ESP-IDF firmware for the Waveshare ESP32-S3-Touch-AMOLED-2.16 ([docs/hardware.md](../docs/hardware.md)).
Design notes and verified results: [docs/firmware.md](../docs/firmware.md).

- **Slice 1: face + battery.** The avatar face blinks, glances, breathes and reacts to touch; the
  AXP2101 is read every 5 s and device events are printed as JSON lines on the USB console.
- **Slice 2: voice.** Hold the side button (GPIO18), speak, release: the board sends the audio to
  `fido --gateway` and plays FIDO's reply. Without Wi-Fi settings it still runs the face offline.

## Settings (once)

```bash
idf.py menuconfig    # -> "FIDO device"
```

| Setting | Notes |
|---|---|
| Wi-Fi 1 / Wi-Fi 2 | 2.4 GHz only. iPhone hotspot: turn on "Maximize Compatibility"; its name uses a curly apostrophe (’) |
| Gateway URL | The Mac's Tailscale Funnel address, `https://<mac>.<tailnet>.ts.net` ([docs/gateway.md](../docs/gateway.md)) |
| Device token | Same as the Keychain item `fido-device-token` |
| Volume, mic gain, button GPIO | Defaults 70, 30 dB, 18 |

They are saved in `sdkconfig`, which is git-ignored and holds secrets: never commit or share it.
At boot the log shows `probe internet` and `probe gateway`, which tell Wi-Fi, internet, and gateway
problems apart.

## Build and flash

```bash
export IDF_PYTHON_ENV_PATH=~/.espressif/python_env/idf5.5_py3.13_env
. ~/esp/esp-idf-v5.5.6/export.sh
cd firmware
idf.py set-target esp32s3   # first time only
idf.py build
idf.py -p /dev/cu.usbmodem101 flash monitor   # Ctrl-] exits the monitor
```

The first build downloads the BSP and LVGL into `managed_components/` (git-ignored; versions pinned in
`dependencies.lock`). Check the port name with `ls /dev/cu.usbmodem*`.

## Device events

Lines starting with `FIDO_EVT` are one JSON object each:

```json
{"seq":1,"uptime_ms":1602,"type":"device.battery_updated","source":"device",
 "payload":{"level_percent":null},
 "facts":{"battery_present":false,"usb_power":true,"charging":false,
          "battery_mv":null,"vbus_mv":5140,"system_mv":3729}}
```

| Type | When | Payload |
|---|---|---|
| `device.battery_updated` | boot, any change, and every ~60 s | `level_percent` (0-100 or `null` when unknown) |
| `device.charging_started` / `stopped` | the charger state changes (USB alone is not charging) | `{}` |
| `device.touched` | a tap on the screen (proposed; the Core does not accept it yet) | `region`: `head`, `body`, `elsewhere`; `gesture`: `tap` |

Names and payloads match `src/fido/core/events.py`, so the M5 gateway can forward them unchanged.
`facts` is extra raw telemetry for debugging; the Core payload is only `payload`.

## Files

| File | Role |
|---|---|
| `main/main.c` | startup, power polling task, local look |
| `main/face.c` | the face: LVGL objects, pose table, animation timer, touch hit test |
| `main/power.c` | AXP2101 register reads (read-only except enabling ADC channels) |
| `main/device_events.c` | `FIDO_EVT` JSON lines |
| `main/net.c` | Wi-Fi (two networks), HTTP/HTTPS client for the gateway, boot probes |
| `main/voice.c` | push-to-talk button, codecs, WAV recording and playback |
| `main/Kconfig.projbuild` | the "FIDO device" settings |
