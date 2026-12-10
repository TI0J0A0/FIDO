#include "device_events.h"

#include <inttypes.h>
#include <stdio.h>

#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static uint32_t s_seq;
static SemaphoreHandle_t s_lock;

static void begin(const char *type)
{
    if (s_lock == NULL) {
        s_lock = xSemaphoreCreateMutex();  // first call happens before tasks race (app_main)
    }
    xSemaphoreTake(s_lock, portMAX_DELAY);
    uint64_t uptime_ms = esp_timer_get_time() / 1000;
    printf("FIDO_EVT {\"seq\":%" PRIu32 ",\"uptime_ms\":%" PRIu64
           ",\"type\":\"%s\",\"source\":\"device\"",
           ++s_seq, uptime_ms, type);
}

static void end(void)
{
    printf("}\n");
    fflush(stdout);
    xSemaphoreGive(s_lock);
}

static void print_mv(const char *name, int mv)
{
    if (mv > 0) {
        printf(",\"%s\":%d", name, mv);
    } else {
        printf(",\"%s\":null", name);
    }
}

void device_events_battery(const power_reading_t *r)
{
    begin("device.battery_updated");
    if (r->level_percent >= 0) {
        printf(",\"payload\":{\"level_percent\":%d}", r->level_percent);
    } else {
        printf(",\"payload\":{\"level_percent\":null}");
    }
    printf(",\"facts\":{\"battery_present\":%s,\"usb_power\":%s,\"charging\":%s",
           r->battery_present ? "true" : "false", r->usb_power ? "true" : "false",
           r->charging ? "true" : "false");
    print_mv("battery_mv", r->battery_mv);
    print_mv("vbus_mv", r->vbus_mv);
    print_mv("system_mv", r->system_mv);
    printf("}");
    end();
}

void device_events_charging(bool started)
{
    begin(started ? "device.charging_started" : "device.charging_stopped");
    printf(",\"payload\":{}");
    end();
}

void device_events_touched(const char *region, touch_gesture_t gesture)
{
    (void)gesture;  // only taps for now
    begin("device.touched");
    printf(",\"payload\":{\"region\":\"%s\",\"gesture\":\"tap\"}", region);
    end();
}
