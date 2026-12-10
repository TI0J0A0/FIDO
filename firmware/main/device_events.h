#pragma once
/*
 * Device events, printed as one JSON object per line on the USB console:
 *
 *   FIDO_EVT {"seq":3,"uptime_ms":5012,"type":"device.battery_updated","source":"device",
 *             "payload":{"level_percent":null},"facts":{...}}
 *
 * The names and payloads match the Core's contract (src/fido/core/events.py), so the M5
 * gateway can forward them unchanged. Until then a human (or a script) can read them with
 * `idf.py monitor`. The firmware only reports what it measured: unknown stays null.
 */
#include <stdbool.h>

#include "power.h"

typedef enum {
    TOUCH_TAP = 0,
} touch_gesture_t;

void device_events_battery(const power_reading_t *r);
void device_events_charging(bool started);
/* Proposed event, not in the Core contract yet (avatar/README.md, "Next step for the Core"). */
void device_events_touched(const char *region, touch_gesture_t gesture);
