#pragma once
/*
 * Local time for the board (D39), from the gateway's GET /v1/sync: Unix time plus the owner's
 * UTC offset (the Core's timezone, so daylight saving follows the Mac). Re-synced every 3 hours.
 * Drives the time-of-day sky, the status clock, and the night-time nap.
 */
#include <stdbool.h>

void fido_clock_start(void);
/* Local hour (0-23) and minute; false until the first successful sync. */
bool fido_clock_local(int *hour, int *minute);
