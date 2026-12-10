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
#include "adpcm.h"
#include "net.h"
#include "nvs.h"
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

/* ------------------------------------------------------------------ streamed playback */

/* The reply WAV arrives in chunks; playback starts with the first PCM bytes instead of waiting for
   the whole file. The header ("RIFF ... fmt ... data") is collected first, then PCM is converted
   to stereo and written to the speaker as it comes. */
typedef struct {
    uint8_t hdr[256];
    size_t hdr_len;
    bool in_pcm, playable, speaking;
    bool decided, is_adpcm;  // the first bytes tell WAV ("RIFF") from ADPCM
    adpcm_state_t adpcm;
    uint8_t carry;  // odd byte left from the previous chunk
    bool has_carry;
} stream_t;

static void play_pcm(const int16_t *pcm, size_t n)
{
    static int16_t stereo[CHUNK_FRAMES * 2];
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
}

static void stream_pcm(stream_t *st, const uint8_t *data, size_t len)
{
    static int16_t samples[2048];
    if (!st->playable || len == 0) {
        return;
    }
    if (!st->speaking) {
        st->speaking = true;
        face_activity(FACE_SPEAKING);
    }
    while (len > 0) {
        size_t n = 0;
        uint8_t *out = (uint8_t *)samples;
        if (st->has_carry) {
            out[0] = st->carry;
            out[1] = data[0];
            n = 1;
            data++;
            len--;
            st->has_carry = false;
        }
        size_t take = len / 2;
        if (take > 2048 - n) {
            take = 2048 - n;
        }
        memcpy(out + 2 * n, data, take * 2);
        n += take;
        data += take * 2;
        len -= take * 2;
        if (len == 1) {
            st->carry = data[0];
            st->has_carry = true;
            len = 0;
        }
        play_pcm(samples, n);
    }
}

static void stream_adpcm(stream_t *st, const uint8_t *data, size_t len)
{
    static int16_t samples[2048];
    if (!st->speaking) {
        st->speaking = true;
        face_activity(FACE_SPEAKING);
    }
    while (len > 0) {
        size_t take = len < 1024 ? len : 1024;
        adpcm_decode(&st->adpcm, data, take, samples);
        play_pcm(samples, take * 2);
        data += take;
        len -= take;
    }
}

static void on_reply_chunk(const uint8_t *data, size_t len, void *ctx)
{
    stream_t *st = ctx;
    if (!st->decided) {
        st->decided = true;
        st->is_adpcm = !(len >= 4 && memcmp(data, "RIFF", 4) == 0);
    }
    if (st->is_adpcm) {
        stream_adpcm(st, data, len);
        return;
    }
    if (st->in_pcm) {
        stream_pcm(st, data, len);
        return;
    }
    size_t room = sizeof st->hdr - st->hdr_len;
    size_t take = len < room ? len : room;
    memcpy(st->hdr + st->hdr_len, data, take);
    st->hdr_len += take;
    size_t samples = 0;
    uint32_t rate = 0;
    const int16_t *pcm = wav_pcm(st->hdr, st->hdr_len, &samples, &rate);
    if (!pcm) {
        if (st->hdr_len == sizeof st->hdr) {
            ESP_LOGW(TAG, "reply is not a WAV we can play");
            st->in_pcm = true;  // swallow the rest
        }
        return;
    }
    st->in_pcm = true;
    st->playable = rate == RATE;
    if (!st->playable) {
        ESP_LOGW(TAG, "reply audio not playable (rate %lu)", (unsigned long)rate);
    }
    size_t offset = (size_t)((const uint8_t *)pcm - st->hdr);  // PCM bytes already in hdr
    stream_pcm(st, st->hdr + offset, st->hdr_len - offset);
    stream_pcm(st, data + take, len - take);
}

/* ------------------------------------------------------------------ chimes and commands */

static int s_volume = CONFIG_FIDO_SPEAKER_VOLUME;
static volatile bool s_wake_request;

static void tone(int freq, int ms, int amplitude)
{
    static int16_t stereo[CHUNK_FRAMES * 2];
    int total = RATE * ms / 1000;
    for (int done = 0; done < total;) {
        int m = total - done < CHUNK_FRAMES ? total - done : CHUNK_FRAMES;
        for (int k = 0; k < m; k++) {
            int i = done + k;
            // triangle wave with a short fade in/out (no clicks, no float math in a hot loop)
            int period = RATE / freq;
            int ph = i % period;
            int tri = ph < period / 2 ? (4 * amplitude * ph / period - amplitude)
                                      : (3 * amplitude - 4 * amplitude * ph / period);
            int edge = i < 160 ? i : (total - i < 160 ? total - i : 160);
            int16_t v = (int16_t)(tri * edge / 160);
            stereo[2 * k] = stereo[2 * k + 1] = v;
        }
        esp_codec_dev_write(s_spk, stereo, m * 4);
        done += m;
    }
}

static void chime(const int *freqs, int count)
{
    for (int i = 0; i < count; i++) {
        tone(freqs[i], 110, 9000);
    }
}

static void save_volume(void)
{
    nvs_handle_t h;
    if (nvs_open("fido", NVS_READWRITE, &h) == ESP_OK) {
        nvs_set_i32(h, "volume", s_volume);
        nvs_commit(h);
        nvs_close(h);
    }
}

static void load_volume(void)
{
    nvs_handle_t h;
    int32_t v;
    if (nvs_open("fido", NVS_READONLY, &h) == ESP_OK) {
        if (nvs_get_i32(h, "volume", &v) == ESP_OK && v >= 0 && v <= 100) {
            s_volume = (int)v;
        }
        nvs_close(h);
    }
}

static void set_sleeping(bool sleeping)
{
    display_lock();
    face_set_sleeping(sleeping);
    bsp_display_unlock();
    bsp_display_brightness_set(sleeping ? 12 : 80);
}

void voice_request_wake(void)
{
    s_wake_request = true;  // handled by the voice task (never inside an LVGL callback)
}

static void apply_command(const char *command)
{
    static const int UP[] = {660, 880}, DOWN[] = {880, 660};
    static const int SLEEP[] = {784, 523, 392}, WAKE[] = {523, 659, 784};
    if (strcmp(command, "volume_up") == 0 || strcmp(command, "volume_down") == 0) {
        bool up = command[7] == 'u';
        s_volume += up ? 10 : -10;
        s_volume = s_volume < 10 ? 10 : (s_volume > 100 ? 100 : s_volume);
        esp_codec_dev_set_out_vol(s_spk, s_volume);
        save_volume();
        ESP_LOGI(TAG, "volume %d", s_volume);
        chime(up ? UP : DOWN, 2);
    } else if (strcmp(command, "sleep") == 0) {
        chime(SLEEP, 3);
        set_sleeping(true);
    } else if (strcmp(command, "wake") == 0) {
        set_sleeping(false);
        chime(WAKE, 3);
    } else {
        ESP_LOGW(TAG, "unknown command '%s'", command);
    }
}

/* ------------------------------------------------------------------ one turn */

static void talk_once(uint8_t *buf, size_t cap_samples, uint8_t *packed)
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
    int tenths = (int)(n * 10 / RATE);
    ESP_LOGI(TAG, "recorded %d.%d s, peak %d", tenths / 10, tenths % 10, peak);
    if (tenths < 4) {
        face_activity(FACE_ACTIVITY_NONE);
        return;  // a tap, not speech
    }
    face_activity(FACE_THINKING);
    adpcm_state_t enc = {0};
    adpcm_encode(&enc, pcm, n, packed);  // 4x smaller upload (D37)
    gateway_reply_t reply;
    stream_t st = {0};
    esp_err_t err = net_voice_turn(packed, (n + 1) / 2, &reply, on_reply_chunk, &st);
    if (err == ESP_OK && reply.http_status == 200) {
        ESP_LOGI(TAG, "reply: %u bytes, state %s, expression %s, command '%s'",
                 (unsigned)reply.audio_len, reply.state, reply.expression, reply.command);
        face_activity(FACE_ACTIVITY_NONE);
        display_lock();
        face_set_expression(reply.expression);
        bsp_display_unlock();
        if (reply.command[0]) {
            apply_command(reply.command);
        }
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
    uint8_t *packed = heap_caps_malloc(cap / 2 + 1, MALLOC_CAP_SPIRAM);  // ADPCM upload
    if (!buf || !packed) {
        ESP_LOGE(TAG, "no PSRAM for the recording buffers");
        vTaskDelete(NULL);
    }
    for (;;) {
        if (s_wake_request) {
            s_wake_request = false;
            if (face_is_sleeping()) {
                static const int WAKE[] = {523, 659, 784};
                set_sleeping(false);
                chime(WAKE, 3);
                net_post_event("{\"type\":\"device.woke\",\"payload\":{}}");
            }
        }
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
            talk_once(buf, cap, packed);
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
    load_volume();  // last volume set by voice command (NVS), else the Kconfig default
    esp_codec_dev_set_out_vol(s_spk, s_volume);
    esp_codec_dev_set_in_gain(s_mic, (float)CONFIG_FIDO_MIC_GAIN_DB);
    xTaskCreate(voice_task, "fido_voice", 6144, NULL, 5, NULL);
    return ESP_OK;
}
