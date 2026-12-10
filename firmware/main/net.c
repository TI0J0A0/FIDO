#include "net.h"

#include <stdlib.h>
#include <string.h>

#include "esp_check.h"
#include "esp_crt_bundle.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

static const char *TAG = "fido_net";
static EventGroupHandle_t s_events;
static int s_network;    // index into NETWORKS currently tried
static int s_failures;   // consecutive failures on that network

typedef struct {
    const char *ssid;
    const char *password;
} network_t;

static const network_t NETWORKS[] = {
    {CONFIG_FIDO_WIFI_SSID, CONFIG_FIDO_WIFI_PASSWORD},
    {CONFIG_FIDO_WIFI2_SSID, CONFIG_FIDO_WIFI2_PASSWORD},
};

static int network_count(void)
{
    return strlen(CONFIG_FIDO_WIFI2_SSID) ? 2 : 1;
}

static void use_network(int i)
{
    s_network = i;
    s_failures = 0;
    wifi_config_t cfg = {0};
    strlcpy((char *)cfg.sta.ssid, NETWORKS[i].ssid, sizeof cfg.sta.ssid);
    strlcpy((char *)cfg.sta.password, NETWORKS[i].password, sizeof cfg.sta.password);
    cfg.sta.threshold.authmode = strlen(NETWORKS[i].password) ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    esp_wifi_set_config(WIFI_IF_STA, &cfg);
    ESP_LOGI(TAG, "trying Wi-Fi %d '%s'", i + 1, NETWORKS[i].ssid);
}
#define CONNECTED_BIT BIT0

bool net_configured(void)
{
    return strlen(CONFIG_FIDO_WIFI_SSID) > 0 && strlen(CONFIG_FIDO_GATEWAY_URL) > 0 &&
           strlen(CONFIG_FIDO_DEVICE_TOKEN) >= 32;
}

bool net_connected(void)
{
    return s_events && (xEventGroupGetBits(s_events) & CONNECTED_BIT);
}

static void on_wifi(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_events, CONNECTED_BIT);
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
        // 201 = network not found (out of range, 5 GHz only, or name mismatch), 15/204 = password
        ESP_LOGW(TAG, "Wi-Fi %d disconnected (reason %d)", s_network + 1, d->reason);
        // Switch networks when this one is absent, or after a few failures (moved elsewhere).
        if (network_count() > 1 && (d->reason == WIFI_REASON_NO_AP_FOUND || ++s_failures >= 3)) {
            use_network((s_network + 1) % network_count());
        }
        vTaskDelay(pdMS_TO_TICKS(2000));
        esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "Wi-Fi connected, IP " IPSTR ", router " IPSTR, IP2STR(&ev->ip_info.ip),
                 IP2STR(&ev->ip_info.gw));
        s_failures = 0;
        xEventGroupSetBits(s_events, CONNECTED_BIT);
    }
}

esp_err_t net_start(void)
{
    if (!net_configured()) {
        ESP_LOGW(TAG, "Wi-Fi/gateway not configured (idf.py menuconfig -> FIDO device); offline");
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        err = nvs_flash_init();
    }
    ESP_RETURN_ON_ERROR(err, TAG, "nvs");
    s_events = xEventGroupCreate();
    ESP_RETURN_ON_ERROR(esp_netif_init(), TAG, "netif");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), TAG, "event loop");
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&init), TAG, "wifi init");
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi, NULL));
    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "mode");
    use_network(0);
    ESP_RETURN_ON_ERROR(esp_wifi_start(), TAG, "start");
    // Power save makes the radio doze and miss ARP/incoming packets; the board is on USB or a
    // battery that the voice turns drain far more than the radio does.
    esp_wifi_set_ps(WIFI_PS_NONE);
    ESP_LOGI(TAG, "%d Wi-Fi network(s) configured; gateway %s", network_count(),
             CONFIG_FIDO_GATEWAY_URL);
    return ESP_OK;
}

/* ------------------------------------------------------------------ HTTP */

typedef struct {
    gateway_reply_t *out;
} http_ctx_t;

static esp_err_t on_http(esp_http_client_event_t *e)
{
    http_ctx_t *ctx = e->user_data;
    if (e->event_id == HTTP_EVENT_ON_HEADER && ctx && ctx->out) {
        if (strcasecmp(e->header_key, "X-Fido-Expression") == 0) {
            strlcpy(ctx->out->expression, e->header_value, sizeof ctx->out->expression);
        } else if (strcasecmp(e->header_key, "X-Fido-State") == 0) {
            strlcpy(ctx->out->state, e->header_value, sizeof ctx->out->state);
        } else if (strcasecmp(e->header_key, "X-Fido-Command") == 0) {
            strlcpy(ctx->out->command, e->header_value, sizeof ctx->out->command);
        } else if (strcasecmp(e->header_key, "X-Fido-Timing") == 0) {
            strlcpy(ctx->out->timing, e->header_value, sizeof ctx->out->timing);
        } else if (strcasecmp(e->header_key, "X-Fido-Timer") == 0) {
            strlcpy(ctx->out->timer, e->header_value, sizeof ctx->out->timer);
        }
    }
    return ESP_OK;
}

static void set_auth(esp_http_client_handle_t c)
{
    char auth[16 + sizeof(CONFIG_FIDO_DEVICE_TOKEN)];
    snprintf(auth, sizeof auth, "Bearer %s", CONFIG_FIDO_DEVICE_TOKEN);
    esp_http_client_set_header(c, "Authorization", auth);
}

static esp_http_client_handle_t client_for(const char *path, int timeout_ms, http_ctx_t *ctx)
{
    char url[160];
    snprintf(url, sizeof url, "%s%s", CONFIG_FIDO_GATEWAY_URL, path);
    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_POST,
        .timeout_ms = timeout_ms,
        .event_handler = on_http,
        .user_data = ctx,
        .buffer_size = 2048,
        .crt_bundle_attach = esp_crt_bundle_attach,  // HTTPS (Tailscale Funnel); ignored for http
    };
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (c) {
        set_auth(c);
    }
    return c;
}

/* One persistent connection for voice turns: the TLS handshake through Funnel costs ~2 s, so it is
   paid once and reused (keep-alive). If the server or Funnel dropped it, the turn retries once on
   a fresh connection. Only the voice task uses it. */
static esp_http_client_handle_t s_voice;

static void voice_client_reset(void)
{
    if (s_voice) {
        esp_http_client_close(s_voice);
        esp_http_client_cleanup(s_voice);
        s_voice = NULL;
    }
}

static esp_http_client_handle_t voice_client(void)
{
    if (!s_voice) {
        s_voice = client_for("/v1/voice", 60000, NULL);
        if (s_voice) {
            // ADPCM replies (D37): 4x fewer bytes than WAV over the hotspot + Funnel link.
            esp_http_client_set_header(s_voice, "Accept", "audio/x-fido-adpcm");
        }
    }
    return s_voice;
}

static int64_t ms_now(void)
{
    return esp_timer_get_time() / 1000;
}

/* Returns ESP_ERR_INVALID_RESPONSE when the connection failed before any reply byte arrived
   (safe to retry), another error after that. */
static esp_err_t voice_attempt(const char *path, const char *content_type, const uint8_t *wav,
                               size_t wav_len, gateway_reply_t *out, net_audio_sink_t sink,
                               void *sink_ctx)
{
    static uint8_t buf[4096];
    http_ctx_t ctx = {.out = out};
    esp_http_client_handle_t c = voice_client();
    if (!c) {
        return ESP_ERR_NO_MEM;
    }
    char url[160];
    snprintf(url, sizeof url, "%s%s", CONFIG_FIDO_GATEWAY_URL, path);
    esp_http_client_set_url(c, url);  // same host: the open connection is kept
    esp_http_client_set_method(c, HTTP_METHOD_POST);
    esp_http_client_set_header(c, "Content-Type", content_type);
    esp_http_client_set_user_data(c, &ctx);
    int64_t t0 = ms_now();
    if (esp_http_client_open(c, (int)wav_len) != ESP_OK) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    int64_t t1 = ms_now();
    for (size_t sent = 0; sent < wav_len;) {
        int n = esp_http_client_write(c, (const char *)wav + sent, (int)(wav_len - sent));
        if (n <= 0) {
            return ESP_ERR_INVALID_RESPONSE;
        }
        sent += (size_t)n;
    }
    int64_t t2 = ms_now();
    int64_t len = esp_http_client_fetch_headers(c);
    out->http_status = esp_http_client_get_status_code(c);
    if (len < 0 || out->http_status <= 0) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    int64_t t3 = ms_now();
    esp_err_t err = ESP_OK;
    if (out->http_status == 200) {
        size_t got = 0;
        while (got < (size_t)len) {
            int n = esp_http_client_read(c, (char *)buf, (int)sizeof buf);
            if (n <= 0) {
                err = ESP_FAIL;
                break;
            }
            got += (size_t)n;
            if (sink) {
                sink(buf, (size_t)n, sink_ctx);  // playback starts with the first chunk
            }
        }
        out->audio_len = got;
    } else {
        char msg[160] = {0};
        esp_http_client_read(c, msg, sizeof msg - 1);
        ESP_LOGW(TAG, "gateway HTTP %d: %s", out->http_status, msg);
    }
    ESP_LOGI(TAG, "turn timing (ms): connect %lld, upload %lld, server %lld, stream %lld | %s",
             t1 - t0, t2 - t1, t3 - t2, ms_now() - t3, out->timing);
    if (err != ESP_OK || !esp_http_client_is_complete_data_received(c)) {
        voice_client_reset();  // a half-read response would poison the next turn
    }
    return err;
}

esp_err_t net_audio_post(const char *path, const uint8_t *wav, size_t wav_len,
                         const char *content_type, gateway_reply_t *out, net_audio_sink_t sink,
                         void *sink_ctx)
{
    memset(out, 0, sizeof *out);
    if (!net_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    esp_err_t err = voice_attempt(path, content_type, wav, wav_len, out, sink, sink_ctx);
    if (err == ESP_ERR_INVALID_RESPONSE) {
        ESP_LOGI(TAG, "connection was stale; retrying on a fresh one");
        voice_client_reset();
        memset(out, 0, sizeof *out);
        err = voice_attempt(path, content_type, wav, wav_len, out, sink, sink_ctx);
        if (err == ESP_ERR_INVALID_RESPONSE) {
            voice_client_reset();
            err = ESP_ERR_HTTP_CONNECT;
        }
    }
    return err;
}

esp_err_t net_voice_turn(const uint8_t *wav, size_t wav_len, gateway_reply_t *out,
                         net_audio_sink_t sink, void *sink_ctx)
{
    return net_audio_post("/v1/voice", wav, wav_len, "audio/x-fido-adpcm", out, sink, sink_ctx);
}

esp_err_t net_get_sync(int64_t *epoch, int32_t *utc_offset)
{
    if (!net_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    esp_http_client_handle_t c = client_for("/v1/sync", 8000, NULL);
    if (!c) {
        return ESP_ERR_NO_MEM;
    }
    esp_http_client_set_method(c, HTTP_METHOD_GET);
    char body[128] = {0};
    esp_err_t err = esp_http_client_open(c, 0);
    if (err == ESP_OK) {
        esp_http_client_fetch_headers(c);
        int status = esp_http_client_get_status_code(c);
        int n = esp_http_client_read(c, body, sizeof body - 1);
        err = (status == 200 && n > 0) ? ESP_OK : ESP_FAIL;
    }
    esp_http_client_cleanup(c);
    // {"epoch": 1765400000, "utc_offset": -18000}: tiny, fixed shape; no JSON library needed.
    const char *e = strstr(body, "\"epoch\":");
    const char *o = strstr(body, "\"utc_offset\":");
    if (err != ESP_OK || !e || !o) {
        return ESP_FAIL;
    }
    *epoch = strtoll(e + 8, NULL, 10);
    *utc_offset = (int32_t)strtol(o + 13, NULL, 10);
    return *epoch > 1700000000 ? ESP_OK : ESP_FAIL;
}

esp_err_t net_post_event(const char *json)
{
    if (!net_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    esp_http_client_handle_t c = client_for("/v1/events", 3000, NULL);
    if (!c) {
        return ESP_ERR_NO_MEM;
    }
    esp_http_client_set_header(c, "Content-Type", "application/json");
    esp_http_client_set_post_field(c, json, (int)strlen(json));
    esp_err_t err = esp_http_client_perform(c);
    esp_http_client_cleanup(c);
    return err;
}

static void probe(const char *what, const char *url)
{
    esp_http_client_config_t cfg = {
        .url = url, .timeout_ms = 8000, .crt_bundle_attach = esp_crt_bundle_attach};
    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    esp_err_t err = esp_http_client_perform(c);
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "probe %s: reachable (HTTP %d)", what, esp_http_client_get_status_code(c));
    } else {
        ESP_LOGW(TAG, "probe %s: NOT reachable (%s)", what, esp_err_to_name(err));
    }
    esp_http_client_cleanup(c);
}

static void probe_task(void *arg)
{
    (void)arg;
    xEventGroupWaitBits(s_events, CONNECTED_BIT, pdFALSE, pdTRUE, portMAX_DELAY);
    char url[160];
    snprintf(url, sizeof url, "%s/v1/health", CONFIG_FIDO_GATEWAY_URL);
    probe("internet", "http://example.com/");  // diagnostics: DNS + route out
    probe("gateway", url);
    vTaskDelete(NULL);
}

void net_probe_gateway(void)
{
    if (s_events) {
        xTaskCreate(probe_task, "fido_probe", 4096, NULL, 4, NULL);
    }
}
