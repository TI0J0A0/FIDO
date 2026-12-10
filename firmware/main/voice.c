#include "voice.h"

#include <stdlib.h>
#include <string.h>

#include "bsp/esp-bsp.h"
#include "driver/gpio.h"
#include "esp_codec_dev.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "face.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "net.h"
#include "sdkconfig.h"

static const char *TAG = "fido_voice";

#define RATE 16000
#define MAX_SECONDS 15  // same default as the Core (FIDO_VOICE_MAX_SECONDS)
#define CHUNK_FRAMES 1600  // 0.1 s
#define WAV_HEADER 44

static esp_codec_dev_handle_t s_mic, s_spk;
static int s_idle_level;

static void display_lock(void)
{
    (void)bsp_display_lock((uint32_t)-1);  // see docs/firmware.md (BSP lock quirks)
}

static void face_activity(face_activity_t a)
{
    display_lock();
    face_set_activity(a);
    bsp_display_unlock();
}

static bool button_down(void)
{
    return gpio_get_level(CONFIG_FIDO_TALK_BUTTON_GPIO) != s_idle_level;
}

static void put_le16(uint8_t *p, uint16_t v)
{
    p[0] = v & 0xFF;
    p[1] = v >> 8;
}

static void put_le32(uint8_t *p, uint32_t v)
{
    for (int i = 0; i < 4; i++) {
        p[i] = (v >> (8 * i)) & 0xFF;
    }
}

static void wav_header(uint8_t *h, uint32_t pcm_bytes)
{
    memcpy(h, "RIFF", 4);
    put_le32(h + 4, 36 + pcm_bytes);
    memcpy(h + 8, "WAVEfmt ", 8);
    put_le32(h + 16, 16);
    put_le16(h + 20, 1);  // PCM
    put_le16(h + 22, 1);  // mono
    put_le32(h + 24, RATE);
    put_le32(h + 28, RATE * 2);
    put_le16(h + 32, 2);
    put_le16(h + 34, 16);
    memcpy(h + 36, "data", 4);
    put_le32(h + 40, pcm_bytes);
}

/* Find the "data" chunk of a WAV (chunks like LIST/FLLR may come first). */
static const int16_t *wav_pcm(const uint8_t *wav, size_t len, size_t *samples, uint32_t *rate)
{
    if (len < WAV_HEADER || memcmp(wav, "RIFF", 4) || memcmp(wav + 8, "WAVE", 4)) {
        return NULL;
    }
    size_t pos = 12;
    *rate = 0;
    while (pos + 8 <= len) {
        uint32_t size = wav[pos + 4] | wav[pos + 5] << 8 | wav[pos + 6] << 16 | (uint32_t)wav[pos + 7] << 24;
        if (!memcmp(wav + pos, "fmt ", 4) && size >= 16) {
            *rate = wav[pos + 12] | wav[pos + 13] << 8 | wav[pos + 14] << 16 | (uint32_t)wav[pos + 15] << 24;
        } else if (!memcmp(wav + pos, "data", 4)) {
            size_t avail = len - (pos + 8);
            *samples = (size < avail ? size : avail) / 2;
            return (const int16_t *)(wav + pos + 8);
        }
        pos += 8 + size + (size & 1);
    }
    return NULL;
}

static void play(const uint8_t *wav, size_t len)
{
    size_t n = 0;
    uint32_t rate = 0;
    const int16_t *pcm = wav_pcm(wav, len, &n, &rate);
    if (!pcm || rate != RATE) {
        ESP_LOGW(TAG, "reply audio not playable (rate %lu)", (unsigned long)rate);
        return;
    }
    static int16_t stereo[CHUNK_FRAMES * 2];
    face_activity(FACE_SPEAKING);
    for (size_t i = 0; i < n; i += CHUNK_FRAMES) {
        size_t m = n - i < CHUNK_FRAMES ? n - i : CHUNK_FRAMES;
        int peak = 0;
        for (size_t k = 0; k < m; k++) {
            int16_t v = pcm[i + k];
            stereo[2 * k] = stereo[2 * k + 1] = v;
            int a = v < 0 ? -v : v;
            peak = a > peak ? a : peak;
        }
        display_lock();
        face_set_voice_level(peak / 32767.0f);
        bsp_display_unlock();
        esp_codec_dev_write(s_spk, stereo, (int)(m * 4));
    }
    face_activity(FACE_ACTIVITY_NONE);
}

static void talk_once(uint8_t *buf, size_t cap_samples)
{
    static int16_t chunk[CHUNK_FRAMES * 2];
    int16_t *pcm = (int16_t *)(buf + WAV_HEADER);
    size_t n = 0;
    int peak = 0;
    face_activity(FACE_LISTENING);
    while (button_down() && n + CHUNK_FRAMES <= cap_samples) {
        if (esp_codec_dev_read(s_mic, chunk, sizeof chunk) != ESP_CODEC_DEV_OK) {
            break;
        }
        for (int k = 0; k < CHUNK_FRAMES; k++) {
            int16_t v = chunk[2 * k];  // first mic channel
            pcm[n++] = v;
            int a = v < 0 ? -v : v;
            peak = a > peak ? a : peak;
        }
    }
    float seconds = (float)n / RATE;
    ESP_LOGI(TAG, "recorded %.1f s, peak %d", (double)seconds, peak);
    ESP_LOGI(TAG, "sending to the gateway...");
    if (seconds < 0.4f) {
        face_activity(FACE_ACTIVITY_NONE);
        return;  // a tap, not speech
    }
    face_activity(FACE_THINKING);
    wav_header(buf, (uint32_t)(n * 2));
    gateway_reply_t reply;
    esp_err_t err = net_voice_turn(buf, WAV_HEADER + n * 2, &reply);
    if (err == ESP_OK && reply.audio) {
        ESP_LOGI(TAG, "reply: %u bytes, state %s, expression %s", (unsigned)reply.audio_len,
                 reply.state, reply.expression);
        display_lock();
        face_set_expression(reply.expression);
        bsp_display_unlock();
        play(reply.audio, reply.audio_len);
        free(reply.audio);
    } else {
        ESP_LOGW(TAG, "voice turn failed (%s, HTTP %d)", esp_err_to_name(err), reply.http_status);
        face_activity(FACE_CONFUSED);
        vTaskDelay(pdMS_TO_TICKS(1500));
        face_activity(FACE_ACTIVITY_NONE);
    }
}

static void voice_task(void *arg)
{
    (void)arg;
    size_t cap = (size_t)RATE * MAX_SECONDS;
    uint8_t *buf = heap_caps_malloc(WAV_HEADER + cap * 2, MALLOC_CAP_SPIRAM);
    if (!buf) {
        ESP_LOGE(TAG, "no PSRAM for the recording buffer");
        vTaskDelete(NULL);
    }
    for (;;) {
        if (button_down()) {
            if (!net_connected()) {
                ESP_LOGW(TAG, "button pressed, but Wi-Fi/gateway is not connected");
                face_activity(FACE_CONFUSED);
                while (button_down()) {
                    vTaskDelay(pdMS_TO_TICKS(20));
                }
                face_activity(FACE_ACTIVITY_NONE);
                continue;
            }
            talk_once(buf, cap);
            while (button_down()) {
                vTaskDelay(pdMS_TO_TICKS(20));
            }
        }
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

esp_err_t voice_start(void)
{
    gpio_config_t io = {
        .pin_bit_mask = 1ULL << CONFIG_FIDO_TALK_BUTTON_GPIO,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    ESP_ERROR_CHECK(gpio_config(&io));
    vTaskDelay(pdMS_TO_TICKS(20));
    // Whatever level the button has at boot is "released" (it is not held while booting).
    s_idle_level = gpio_get_level(CONFIG_FIDO_TALK_BUTTON_GPIO);
    ESP_LOGI(TAG, "talk button GPIO%d idle level %d", CONFIG_FIDO_TALK_BUTTON_GPIO, s_idle_level);

    s_spk = bsp_audio_codec_speaker_init();
    s_mic = bsp_audio_codec_microphone_init();
    if (!s_spk || !s_mic) {
        ESP_LOGE(TAG, "audio codecs not available");
        return ESP_FAIL;
    }
    esp_codec_dev_sample_info_t fs = {.sample_rate = RATE, .channel = 2, .bits_per_sample = 16};
    if (esp_codec_dev_open(s_spk, &fs) != ESP_CODEC_DEV_OK ||
        esp_codec_dev_open(s_mic, &fs) != ESP_CODEC_DEV_OK) {
        ESP_LOGE(TAG, "could not open codecs");
        return ESP_FAIL;
    }
    esp_codec_dev_set_out_vol(s_spk, CONFIG_FIDO_SPEAKER_VOLUME);
    esp_codec_dev_set_in_gain(s_mic, (float)CONFIG_FIDO_MIC_GAIN_DB);
    xTaskCreate(voice_task, "fido_voice", 6144, NULL, 5, NULL);
    return ESP_OK;
}
