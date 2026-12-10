#pragma once
/*
 * Read-only access to the AXP2101 power chip (I2C 0x34 on the BSP's shared bus).
 *
 * We read registers directly instead of vendoring XPowersLib: the five values FIDO needs
 * take ~60 lines, and every register below was checked against XPowersLib's
 * AXP2101Constants.h / XPowersAXP2101.tpp (see docs/firmware.md).
 *
 * The only write is enabling the ADC measurement channels (register 0x30). Charger
 * settings (current, voltage, TS pin) are left exactly as the chip has them.
 */
#include <stdbool.h>

#include "esp_err.h"

typedef struct {
    bool battery_present;
    bool usb_power;      // VBUS present and good
    bool charging;       // the charger reports "charging" (not just "USB plugged in")
    int level_percent;   // 0-100, or -1 when unknown (no battery / invalid reading)
    int battery_mv;      // 0 when unknown
    int vbus_mv;         // 0 when no USB power
    int system_mv;
} power_reading_t;

esp_err_t power_init(void);
esp_err_t power_read(power_reading_t *out);
