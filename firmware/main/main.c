/*
 * FIDO device firmware, slice 1: face + battery, fully offline.
 *
 * - Shows FIDO's face (avatar v1) on the AMOLED, with cosmetic touch reactions.
 * - Reads the AXP2101 every 5 s and prints device events (JSON lines) on the USB console.
 * - Picks its local look ONLY from measured facts: charging -> charging look,
 *   battery <= 20% -> low battery look, otherwise idle. Mood, resting and everything
 *   else stay the Core's decision once the M5 gateway exists. No Wi-Fi, no secrets.
 */
#include <string.h>

#include "bsp/esp-bsp.h"
#include "device_events.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "face.h"
#include "fido_clock.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net.h"
#include "nvs_flash.h"
#include "power.h"
#include "settings.h"
#include "voice.h"

static const char *TAG = "fido";

static void log_internal_ram(const char *when)
{
    ESP_LOGI(TAG, "internal RAM %s: %u free, %u largest block, %u DMA-capable free", when,
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA));
}

/*
 * BSP 2.0.2 quirks (see docs/firmware.md): its header says timeout 0 blocks forever, but the
 * LVGL adapter treats 0 as "don't wait" (only a negative value blocks); and it returns an
 * esp_err_t through a bool, so success reads as false. Always block, ignore the return.
 */
static void display_lock(void)
{
    (void)bsp_display_lock((uint32_t)-1);
}

#define POWER_PERIOD_MS 5000
#define BATTERY_REPORT_EVERY 12  // also report every ~60 s even without changes
#define LOW_BATTERY_PERCENT 20   // same default as the Core (PersonalityRules)

static face_state_t local_look(const power_reading_t *r)
{
    if (r->charging) {
        return FACE_CHARGING;
    }
    if (r->level_percent >= 0 && r->level_percent <= LOW_BATTERY_PERCENT) {
        return FACE_LOW_BATTERY;
    }
    return FACE_IDLE;
}

static bool battery_changed(const power_reading_t *a, const power_reading_t *b)
{
    return a->battery_present != b->battery_present || a->usb_power != b->usb_power ||
           a->charging != b->charging || a->level_percent != b->level_percent;
}

static void on_touch(const char *region, const char *gesture)
{
    if (strcmp(gesture, "swipe_left") == 0) {
        settings_open();  // LVGL task: the lock is already held (D43)
        return;
    }
    device_events_touched(region, gesture);
    voice_on_touch(region, gesture);  // wake on touch, petting, topics (D39); flags only
}

static void power_task(void *arg)
{
    (void)arg;
    power_reading_t last = {0};
    bool have_last = false;
    int since_report = 0;
    for (;;) {
        power_reading_t r;
        if (power_read(&r) == ESP_OK) {
            if (!have_last || r.charging != last.charging) {
                // At boot, only a real "charging" is reported; "USB plugged in" is not charging.
                if (have_last || r.charging) {
                    device_events_charging(r.charging);
                }
            }
            if (!have_last || battery_changed(&r, &last) || ++since_report >= BATTERY_REPORT_EVERY) {
                device_events_battery(&r);
                since_report = 0;
            }
            display_lock();
            if (!have_last || local_look(&r) != local_look(&last)) {
                face_set_state(local_look(&r));
            }
            face_set_battery(r.level_percent, r.charging);  // shown in the status panel
            settings_set_power(&r);                          // and on the settings screen
            bsp_display_unlock();
            last = r;
            have_last = true;
        } else {
            ESP_LOGW(TAG, "PMU read failed; keeping the last look");
        }
        vTaskDelay(pdMS_TO_TICKS(POWER_PERIOD_MS));
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "FIDO device firmware starting (offline slice: face + battery)");
    log_internal_ram("at boot");
    // NVS holds the saved Wi-Fi networks, brightness and volume.
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_ERROR_CHECK(err);
    settings_init();

    bsp_display_start();
    log_internal_ram("after display");
    bsp_display_brightness_set(settings_brightness());

    display_lock();
    face_create(on_touch);
    bsp_display_unlock();

    // Wi-Fi always starts (networks can be joined on the settings screen). Voice also needs the
    // gateway; without it the face still runs offline.
    if (net_start() == ESP_OK) {
        log_internal_ram("after Wi-Fi");
        net_probe_gateway();
        fido_clock_start();  // local time from the gateway: sky, clock, night nap (D39)
        voice_start();
        log_internal_ram("after audio");
    }

    if (power_init() == ESP_OK) {
        xTaskCreate(power_task, "fido_power", 4096, NULL, 4, NULL);
    } else {
        // Without the PMU we know nothing about power: say so, and keep the idle face.
        ESP_LOGE(TAG, "AXP2101 unavailable; battery stays unknown");
    }
}
