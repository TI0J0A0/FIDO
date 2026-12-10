#pragma once
/*
 * Settings screen (D43): swipe left from the right edge of FIDO's screen to open it.
 * Wi-Fi (scan, pick, password, forget), brightness, volume, and device info.
 *
 * Call these with the BSP display lock held, except from LVGL callbacks (already under it).
 * settings_init() and settings_brightness() need no lock.
 */
#include <stdbool.h>

#include "power.h"

/* Load the saved brightness (NVS must be initialized). */
void settings_init(void);
/* Screen brightness 10-100 chosen by the owner (default 80). */
int settings_brightness(void);

void settings_open(void);
void settings_close(void);  // no-op when closed
bool settings_is_open(void);

/* Latest PMU reading, shown in the info card. */
void settings_set_power(const power_reading_t *r);
