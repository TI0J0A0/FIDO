#include "fido_clock.h"

#include <sys/time.h>
#include <time.h>

#include "bsp/esp-bsp.h"
#include "esp_log.h"
#include "face.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net.h"

static const char *TAG = "fido_clock";
static volatile bool s_synced;
static volatile int32_t s_offset;  // seconds east of UTC

#define RESYNC_MS (3 * 3600 * 1000)
#define RETRY_MS (60 * 1000)

bool fido_clock_local(int *hour, int *minute)
{
    if (!s_synced) {
        return false;
    }
    time_t t = time(NULL) + s_offset;
    struct tm tm;
    gmtime_r(&t, &tm);
    *hour = tm.tm_hour;
    *minute = tm.tm_min;
    return true;
}

static void push_to_face(void)
{
    int h, m;
    if (fido_clock_local(&h, &m)) {
        (void)bsp_display_lock((uint32_t)-1);  // see docs/firmware.md (BSP lock quirks)
        face_set_time(h, m);
        bsp_display_unlock();
    }
}

static void clock_task(void *arg)
{
    (void)arg;
    TickType_t next_sync = 0;
    for (;;) {
        TickType_t now = xTaskGetTickCount();
        if (now >= next_sync) {
            int64_t epoch;
            int32_t offset;
            if (net_get_sync(&epoch, &offset) == ESP_OK) {
                struct timeval tv = {.tv_sec = (time_t)epoch};
                settimeofday(&tv, NULL);
                s_offset = offset;
                s_synced = true;
                int h = 0, m = 0;
                fido_clock_local(&h, &m);
                ESP_LOGI(TAG, "synced: local %02d:%02d (UTC%+ld min)", h, m, (long)(offset / 60));
                next_sync = now + pdMS_TO_TICKS(RESYNC_MS);
            } else {
                // Until the first sync, retry quickly (Wi-Fi may still be connecting).
                next_sync = now + pdMS_TO_TICKS(s_synced ? RETRY_MS : 5000);
            }
        }
        push_to_face();
        // The sky and clock move by the minute; poll faster while waiting for the first sync.
        vTaskDelay(pdMS_TO_TICKS(s_synced ? 20 * 1000 : 5000));
    }
}

void fido_clock_start(void)
{
    xTaskCreate(clock_task, "fido_clock", 4096, NULL, 3, NULL);
}
