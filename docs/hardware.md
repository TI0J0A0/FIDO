# Hardware: Waveshare ESP32-S3-Touch-AMOLED-2.16

Chosen board for the FIDO Device (bought 2026-12-07). Facts below come from the
official Waveshare docs and Espressif component registry, read 2026-12-08. Anything
marked **verify** was not stated in the docs and must be checked on the real board.

Sources:
- Wiki: https://docs.waveshare.com/ESP32-S3-Touch-AMOLED-2.16
- Flashing: https://docs.waveshare.com/ESP32-S3-Touch-AMOLED-2.16/Firmware-Flashing
- Demo code: https://github.com/waveshareteam/ESP32-S3-Touch-AMOLED-2.16
- BSP: https://components.espressif.com/components/waveshare/esp32_s3_touch_amoled_2_16 (v2.0.2)

## What is on the board

| Part | Chip | Notes |
|---|---|---|
| SoC | ESP32-S3R8 | dual-core up to 240 MHz, 8 MB PSRAM (in-package) |
| Flash | 16 MB NOR | |
| Display | 2.16" AMOLED 480x480, **CO5300** over QSPI | |
| Touch | **CST9220** over I2C | INT GPIO11, RESET GPIO40 |
| Speaker codec | **ES8311** | amp enable `PA_CTRL` = GPIO46; amp chip and speaker connector: **verify** |
| Microphones | **ES7210** ADC, dual-mic design | I2S: MCLK 42, BCLK 9, LRCK 45, DSDIN 8, ASDOUT 10 |
| Power / charger | **AXP2101** PMU over I2C | battery %, voltage, charging, VBUS readable in software (XPowersLib) |
| Battery | MX1.25 2-pin, 3.7 V Li-ion/LiPo | polarity and whether one is included: **verify** |
| IMU | QMI8658 | INT GPIO17/21 -> future `device.motion_detected` |
| RTC | PCF85063ATL | INT GPIO13 -> keeps time in sleep |
| Storage | microSD slot (SPI) | CMD 1, CLK 2, D0 3, CS 41 |
| Buttons | BOOT = GPIO0, PWR = PMU `PWRON`, user = GPIO18 | GPIO18 -> manual wake path before wake word |
| USB | Type-C, native ESP32-S3 USB (GPIO19/20) | no UART bridge chip; appears as `/dev/cu.usbmodem*` on macOS |

Shared I2C bus on GPIO14/15 (touch, PMU, IMU, RTC, codecs). Do not reuse
GPIO19/20 (USB) or GPIO0 (boot strapping).

## How it maps to FIDO Core

| Board capability | FIDO event / feature | Milestone |
|---|---|---|
| AXP2101 battery % | `device.battery_updated` (real, `source=device`) | M5 |
| AXP2101 charge/VBUS | `device.charging_started` / `stopped` | M5 |
| User button GPIO18 | `device.button_pressed` (manual wake) | M5/M6 |
| ES7210 dual mics | push-to-talk capture, later local wake word | M3/M6 |
| ES8311 + amp | TTS playback | M3/M6 |
| QMI8658 IMU | `device.motion_detected` (e.g. pick-up to wake) | M6 |
| AMOLED + touch | expression contract (`idle`, `listening`, ... / `happy`, `tired`...), drawn by the avatar ([avatar/README.md](../avatar/README.md)); touches -> `device.touched` | M5/M6 |

The firmware only reports facts it measures. The Core never invents telemetry, and
nothing in M0–M4 depends on this board being connected.

## Software versions (per Waveshare)

- **ESP-IDF v5.5 or newer** (screenshots use v5.5.2). Older versions may fail to build.
- ESP-IDF examples use LVGL v9; the Arduino examples need **LVGL v8.4.0** (v9 breaks them).
- Arduino examples: Arduino-ESP32 3.3.5 package, GFX Library for Arduino 1.6.4,
  SensorLib 0.3.3, XPowersLib 0.2.6.
- Decision: use **ESP-IDF + the Espressif BSP** for FIDO firmware (matches the spec's
  ESP-IDF/C++ direction); Arduino examples only as quick hardware checks.

## Toolchain on this Mac (installed 2026-12-08)

- Homebrew: `cmake`, `ninja`, `dfu-util`
- ESP-IDF **v5.5.6** at `~/esp/esp-idf-v5.5.6` (target `esp32s3`); tools and Python venv
  in `~/.espressif` (Python 3.13). Lives outside this repo on purpose.

Activate it in each new terminal (it is not activated automatically). The first line is
required because macOS's built-in `python3` is 3.9, while the tools were installed for 3.13;
without it `export.sh` fails with "Python virtual environment ... py3.9 ... not found":

```bash
export IDF_PYTHON_ENV_PATH=~/.espressif/python_env/idf5.5_py3.13_env
. ~/esp/esp-idf-v5.5.6/export.sh
```

Optional shortcut in `~/.zshrc`:
`alias get_idf='export IDF_PYTHON_ENV_PATH=~/.espressif/python_env/idf5.5_py3.13_env; . ~/esp/esp-idf-v5.5.6/export.sh'`

Verified 2026-12-08: `hello_world` builds for `esp32s3` (no board needed).

Quick toolchain check (no board needed):

```bash
cp -r $IDF_PATH/examples/get-started/hello_world ~/esp/hello_world
cd ~/esp/hello_world && idf.py set-target esp32s3 && idf.py build
```

With the board connected: `idf.py -p /dev/cu.usbmodemXXXX flash monitor` (exit monitor with `Ctrl-]`).

## Arrival-day checklist

1. Inspect the board: battery connector, speaker connector, and whether a battery came in the box.
2. **First power-on WITHOUT battery**, over a USB-C *data* cable. The factory demo should
   start; try the touch and the screen.
3. Check macOS sees it: `ls /dev/cu.usbmodem*`.
4. **Back up the factory flash** before flashing anything (with ESP-IDF installed):
   `esptool.py --chip esp32s3 -p /dev/cu.usbmodemXXXX read_flash 0 0x1000000 factory_backup.bin`
   Keep the backup outside the repo (it is git-ignored only if under `data/` or `backups/`).
5. If flashing fails with "Waiting for power-on sync": hold **BOOT**, power-cycle, release.
6. Build and flash ESP-IDF `hello_world` to prove the toolchain works.
7. Run the Waveshare examples, in this order: PMU/battery readout, display/LVGL, then audio.
8. Only then connect a battery: check the **polarity** of the MX1.25 plug against the board
   silkscreen (third-party LiPo cables are often reversed). Never leave a charging LiPo
   unattended until you've measured the charge current and temperature.

## Arrival log (2026-12-09)

- macOS sees the board as `/dev/cu.usbmodem101` ("USB JTAG_serial debug unit", vendor Espressif).
  The port name may change on another USB port; always check with `ls /dev/cu.usbmodem*`.
- `esptool flash_id`: ESP32-S3 chip rev v0.2, embedded PSRAM 8 MB, 40 MHz crystal, 16 MB quad flash at 3.3 V.
- **Factory firmware = Xiaozhi** (open-source voice assistant), built with ESP-IDF v5.5.2, Waveshare
  board file plus esp-brookesia UI. Its OTA endpoint is a third-party cloud server, so don't give it
  Wi-Fi credentials if you restore it. Useful later as a reference for wiring audio and display on this board.
- Factory flash backed up (full 16 MB, valid image header 0xE9), kept **outside the repo**:
  `~/esp/fido-backups/factory_backup_2026-12-09.bin`,
  sha256 `c06a7499db193c76a1d86f8fbeef7584a59019e42078f68918dc84988b623597`.
  Restore: `esptool.py --chip esp32s3 -p /dev/cu.usbmodem101 write_flash 0 ~/esp/fido-backups/factory_backup_2026-12-09.bin`
- `hello_world` (ESP-IDF v5.5.6) flashed and ran: "Hello world! ... esp32s3 chip with 2 CPU core(s)".
  Note: the stock sdkconfig assumes 2 MB flash and no PSRAM. Real FIDO firmware must set 16 MB flash
  and octal PSRAM, which the BSP/Waveshare sdkconfig defaults do.

- Waveshare repo shallow-cloned to `~/esp/waveshare-amoled-2.16` (commit `4608af9`), outside this repo.
- `examples/esp-idf/01_AXP2101` built and ran on USB-C power, **no battery** (none owned yet):
  - PMU found at I2C 0x34. Rails: DC1 3.3 V, ALDO1/2 3.3 V, ALDO3 3.0 V, BLDO2 2.8 V, and others.
    The example only enables measurements and sets charge to 400 mA / 4.2 V; it does not change rail voltages.
  - `isVbusIn/isVbusGood: YES`, VBUS ≈ 5.14 V, system ≈ 3.73 V, PMU temperature ≈ 36.5 °C.
  - `isCharging: NO`, `Charger Status: not charge`, `getBattVoltage: 0 mV`, **`battery percentage: -1`**.
  - Firmware rule for M5: `-1`, or 0 mV with no battery detected, means **unknown**. Send
    `level_percent: null` (never 0), matching the Core rule that missing telemetry stays unknown (see D4).
    "USB present but not charging" must not be reported as `device.charging_started`.
- `examples/esp-idf/02_lvgl_demo_v9` (`lv_demo_benchmark`) built and flashed. Resolved components:
  BSP `waveshare/esp32_s3_touch_amoled_2_16` 2.0.2, LVGL 9.6.0, `esp_lcd_co5300` 2.2.0,
  `esp_lvgl_adapter` 0.8.0. The app image is ~1.0 MB in an 8 MB app partition.
  - Octal PSRAM detected and tested OK: 8 MB at 80 MHz, ~7.1 MB added to the heap.
  - CO5300 panel created. Touch reports itself as **CST9217** driver, chip type 0x9220, 480x480, IRQ mode.
  - Expected, harmless warnings: CO5300 init-sequence override, I2C pull-up notice, gesture recognition
    disabled (single-touch only, so FIDO swipe gestures would need `LV_USE_GESTURE_RECOGNITION`).
  - The benchmark's FPS results are shown **on screen only** (not over serial); visual check by owner: **passed** (benchmark animations render on the AMOLED).
- `examples/esp-idf/05_Spec_Analyzer` (mic FFT on screen) built and flashed, with a temporary local
  `FIDO_MIC` peak log added (in the clone only):
  - ES7210 (MIC1 + MIC2) and ES8311 both open in I2S slave mode, 16 kHz, 16-bit stereo, ADC gain 24 dB.
  - Quiet room, 15 s: both channels live and varying, peak ≈ 120–460 of 32767 (about -37 to -49 dBFS),
    L and R nearly equal. This is the noise floor, a reference for a future voice-activity threshold.
  - Response to loud sound: **passed**. Owner saw the bars move. Over 40 s of claps and speech, peaks rose
    from a floor of ~75–95 to 540, 820 and **1458** (about +25 dB over the floor, roughly -27 dBFS), L ≈ R.
  - Note for M3: at the default 24 dB gain, loud sound only reaches ~4% of full scale, so speech is fairly
    quiet. Test a higher ES7210 input gain and/or software AGC before push-to-talk capture to the STT provider.
  - The temporary log patch was reverted in the clone afterwards. The board still runs the patched build until reflashed.
- **Speaker: included in the box** (per owner). Speaker test at `~/esp/fido-audio-test` (outside this repo),
  built from the Spec_Analyzer project and its `bsp_extra` codec helper. It plays a C5-E5-G5 chime
  (250 ms notes, 10 ms fades, 35% amplitude) at codec volume 50 every 3 s.
  - ES8311 opened in slave mode; I2S writes complete at real-time pace; no errors.
  - Owner **heard the chime**, so the whole playback path works: I2S → ES8311 DAC → amp (PA_CTRL GPIO46) → speaker.
  - Quirk: `bsp_extra_codec_volume_set()` never fills `*volume_set`. Use `bsp_extra_codec_volume_get()` instead.

## FIDO firmware

Slice 1 (offline face + battery) lives in [firmware/](../firmware/README.md); notes and BSP quirks in
[firmware.md](firmware.md). Flashing it replaces the Waveshare demos; the factory backup above still restores Xiaozhi.

## Open questions to verify on the real board

- Speaker connector type and amplifier power (a speaker is included and works).
- Is a battery included with SKU 33969 vs 33970 ("-EN")?
- Actual battery percentage accuracy from the AXP2101 (it needs calibration/learning).
- Microphone placement and quality at 1 m (for M3/M6).
- Idle and deep-sleep current draw (measure, don't assume).

## Power-measurement protocol (M8, not run yet)

No battery is installed (the board shipped without one), so there are **no battery measurements yet**.
Before connecting a cell: check the board's battery connector type and polarity, that the cell has a
protection circuit, and that the AXP2101 charge voltage (4.2 V) and current suit its capacity. The
connector pitch alone does not prove compatibility; never charge a swollen or damaged cell.

1. **Measure on the battery side** with an inline USB-C-free meter (e.g. a shunt-based power meter
   between cell and board). USB input readings include charging and conversion losses.
2. **States to measure** (60 s each, record voltage, current, brightness, network): boot; idle face
   with the sky; idle at brightness 12 (napping); Wi-Fi reconnecting; listening (button held); waiting
   for the reply; speaking at volume 70; status panel open; timer ringing.
3. **12-hour mixed-use profile (proposal):** 30 voice turns (~15 min talking), 10 minutes of touch,
   2 timers, napping whenever idle (as the firmware does), Wi-Fi on the iPhone hotspot.
4. **Budget:** a 3000 mAh cell for 12 h allows 250 mA average in theory; plan for 200 mA to leave room
   for conversion losses, reserve and aging. Integrate energy (V x I over time), not just mAh.
5. Report measured numbers as measured and estimates as estimates; if 12 h is not reached, name the
   biggest consumer and the change to try next.
