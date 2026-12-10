#pragma once
/*
 * Push-to-talk on the board: hold the user button, speak, release.
 * Mic (ES7210) and speaker (ES8311) share one I2S bus, so both run at 16 kHz / 16-bit
 * stereo (the setup verified on arrival). The recording keeps one channel and is sent as
 * a mono WAV; the gateway answers with 16 kHz mono WAV, which is played on both channels.
 * Audio lives in PSRAM only for the duration of one turn.
 */
#include "esp_err.h"

esp_err_t voice_start(void);
/* Wake from sleep (e.g. a tap on the screen). Safe to call from an LVGL callback. */
void voice_request_wake(void);
/* A touch gesture from the face (LVGL task): wakes FIDO, counts a pet, may start a topic (D39).
   Only sets flags; the voice task does the network work. */
void voice_on_touch(const char *region, const char *gesture);
/* Speaker volume 10-100 (saved in NVS). The voice task applies it and beeps once. */
int voice_volume(void);
void voice_set_volume(int volume);
