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
#include "freertos/semphr.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

static const char *TAG = "fido_net";
static EventGroupHandle_t s_events;
#define CONNECTED_BIT BIT0

/* ------------------------------------------------------------------ networks
 * The list FIDO tries, in order: networks joined from the settings screen (NVS, newest first),
 * then the ones from menuconfig. On "network not found", or after a few failures, it moves on. */

#define MAX_SAVED 4
#define MAX_NETS (MAX_SAVED + 2)

typedef struct {
    char ssid[33];
    char password[65];
    bool saved;  // from the settings screen (NVS), not menuconfig
} network_t;

static SemaphoreHandle_t s_lock;  // guards the list, the join attempt and the scan results
static network_t s_nets[MAX_NETS];
static int s_count;
static int s_network;    // index into s_nets currently tried
static int s_failures;   // consecutive failures on that network

static esp_timer_handle_t s_reconnect;
static volatile bool s_hold;  // a scan is running: don't reconnect yet

/* Joining a network picked on the screen: tried alone; saved only once it gives an IP. */
static network_t s_join;
static volatile net_join_t s_join_state;
static int s_join_failures;

#define MAX_APS 16
static net_ap_t s_aps[MAX_APS];
static int s_ap_count;
static volatile bool s_scanning, s_scan_ready;

static int64_t s_gateway_ok_us;

static void lock(void) { xSemaphoreTake(s_lock, portMAX_DELAY); }
static void unlock(void) { xSemaphoreGive(s_lock); }

static void add_net(const char *ssid, const char *password, bool saved)
{
    if (!ssid[0] || s_count >= MAX_NETS) {
        return;
    }
    for (int i = 0; i < s_count; i++) {
        if (strcmp(s_nets[i].ssid, ssid) == 0) {
            return;  // the newer (saved) entry wins
        }
    }
    network_t *n = &s_nets[s_count++];
    strlcpy(n->ssid, ssid, sizeof n->ssid);
    strlcpy(n->password, password, sizeof n->password);
    n->saved = saved;
}

/* Rebuild s_nets from NVS + menuconfig. Call with the lock held. */
static void load_networks(void)
{
    s_count = 0;
    nvs_handle_t h;
    if (nvs_open("fido_wifi", NVS_READONLY, &h) == ESP_OK) {
        for (int i = 0; i < MAX_SAVED; i++) {
            char key[4], ssid[33] = {0}, pass[65] = {0};
            size_t ls = sizeof ssid, lp = sizeof pass;
            snprintf(key, sizeof key, "s%d", i);
            if (nvs_get_str(h, key, ssid, &ls) != ESP_OK) {
                break;
            }
            snprintf(key, sizeof key, "p%d", i);
            if (nvs_get_str(h, key, pass, &lp) != ESP_OK) {
                pass[0] = 0;
            }
            add_net(ssid, pass, true);
        }
        nvs_close(h);
    }
    add_net(CONFIG_FIDO_WIFI_SSID, CONFIG_FIDO_WIFI_PASSWORD, false);
    add_net(CONFIG_FIDO_WIFI2_SSID, CONFIG_FIDO_WIFI2_PASSWORD, false);
}

/* Write the saved networks back, `first` (if any) at the top, `drop` (if any) removed. */
static void store_networks(const network_t *first, const char *drop)
{
    network_t keep[MAX_SAVED];
    int n = 0;
    if (first) {
        keep[n++] = *first;
    }
    for (int i = 0; i < s_count && n < MAX_SAVED; i++) {
        if (!s_nets[i].saved || (first && !strcmp(s_nets[i].ssid, first->ssid)) ||
            (drop && !strcmp(s_nets[i].ssid, drop))) {
            continue;
        }
        keep[n++] = s_nets[i];
    }
    nvs_handle_t h;
    if (nvs_open("fido_wifi", NVS_READWRITE, &h) != ESP_OK) {
        ESP_LOGE(TAG, "could not open NVS to save Wi-Fi networks");
        return;
    }
    nvs_erase_all(h);
    for (int i = 0; i < n; i++) {
        char key[4];
        snprintf(key, sizeof key, "s%d", i);
        nvs_set_str(h, key, keep[i].ssid);
        snprintf(key, sizeof key, "p%d", i);
        nvs_set_str(h, key, keep[i].password);
    }
    nvs_commit(h);
    nvs_close(h);
}

static void apply_config(const network_t *n)
{
    wifi_config_t cfg = {0};
    strlcpy((char *)cfg.sta.ssid, n->ssid, sizeof cfg.sta.ssid);
    strlcpy((char *)cfg.sta.password, n->password, sizeof cfg.sta.password);
    cfg.sta.threshold.authmode = n->password[0] ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    esp_wifi_set_config(WIFI_IF_STA, &cfg);
}

static void use_network(int i)
{
    if (s_count == 0) {
        return;
    }
    s_network = i % s_count;
    s_failures = 0;
    apply_config(&s_nets[s_network]);
    ESP_LOGI(TAG, "trying Wi-Fi %d '%s'", s_network + 1, s_nets[s_network].ssid);
}

static void schedule_connect(int ms)
{
    esp_timer_stop(s_reconnect);
    esp_timer_start_once(s_reconnect, (uint64_t)ms * 1000);
}

static void on_reconnect_timer(void *arg)
{
    (void)arg;
    if (!s_hold && (s_count > 0 || s_join_state == NET_JOIN_TRYING)) {
        esp_wifi_connect();
    }
}

bool net_configured(void)
{
    return strlen(CONFIG_FIDO_GATEWAY_URL) > 0 && strlen(CONFIG_FIDO_DEVICE_TOKEN) >= 32;
}

bool net_connected(void)
{
    return s_events && (xEventGroupGetBits(s_events) & CONNECTED_BIT);
}

static void scan_finished(void)
{
    uint16_t n = 0;
    esp_wifi_scan_get_ap_num(&n);
    lock();
    s_ap_count = 0;
    wifi_ap_record_t rec;
    while (n-- > 0 && esp_wifi_scan_get_ap_record(&rec) == ESP_OK) {
        const char *ssid = (const char *)rec.ssid;
        if (!ssid[0]) {
            continue;  // hidden network
        }
        int found = -1;
        for (int i = 0; i < s_ap_count; i++) {
            if (!strcmp(s_aps[i].ssid, ssid)) {
                found = i;
            }
        }
        if (found >= 0) {  // same name on several access points: keep the strongest
            if (rec.rssi > s_aps[found].rssi) {
                s_aps[found].rssi = rec.rssi;
            }
            continue;
        }
        if (s_ap_count < MAX_APS) {
            net_ap_t *a = &s_aps[s_ap_count++];
            strlcpy(a->ssid, ssid, sizeof a->ssid);
            a->rssi = rec.rssi;
            a->secure = rec.authmode != WIFI_AUTH_OPEN;
        }
    }
    esp_wifi_clear_ap_list();
    // strongest first
    for (int i = 1; i < s_ap_count; i++) {
        for (int j = i; j > 0 && s_aps[j].rssi > s_aps[j - 1].rssi; j--) {
            net_ap_t t = s_aps[j];
            s_aps[j] = s_aps[j - 1];
            s_aps[j - 1] = t;
        }
    }
    unlock();
    s_scanning = false;
    s_scan_ready = true;
    s_hold = false;
    ESP_LOGI(TAG, "scan: %d network(s)", s_ap_count);
    if (!net_connected()) {
        schedule_connect(100);
    }
}

static bool join_auth_failed(int reason)
{
    return reason == WIFI_REASON_AUTH_FAIL || reason == WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT ||
           reason == WIFI_REASON_HANDSHAKE_TIMEOUT || reason == WIFI_REASON_MIC_FAILURE ||
           reason == WIFI_REASON_CONNECTION_FAIL;
}

static void on_wifi(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    (void)arg;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        schedule_connect(10);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_SCAN_DONE) {
        scan_finished();
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        xEventGroupClearBits(s_events, CONNECTED_BIT);
        wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
        if (s_hold) {
            return;  // we stopped it for a scan; scan_finished reconnects
        }
        lock();
        if (s_join_state == NET_JOIN_TRYING) {
            if (d->reason == WIFI_REASON_ASSOC_LEAVE) {
                // our own disconnect from the previous network: just go
            } else if (join_auth_failed(d->reason) || ++s_join_failures >= 3) {
                ESP_LOGW(TAG, "could not join '%s' (reason %d)", s_join.ssid, d->reason);
                s_join_state = NET_JOIN_FAILED;
                use_network(0);  // back to the known networks
            }
            unlock();
            schedule_connect(500);
            return;
        }
        // 201 = network not found (out of range, 5 GHz only, or name mismatch), 15/204 = password
        ESP_LOGW(TAG, "Wi-Fi %d disconnected (reason %d)", s_network + 1, d->reason);
        // Switch networks when this one is absent, or after a few failures (moved elsewhere).
        if (s_count > 1 && (d->reason == WIFI_REASON_NO_AP_FOUND || ++s_failures >= 3)) {
            use_network(s_network + 1);
        }
        unlock();
        schedule_connect(2000);
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        ESP_LOGI(TAG, "Wi-Fi connected, IP " IPSTR ", router " IPSTR, IP2STR(&ev->ip_info.ip),
                 IP2STR(&ev->ip_info.gw));
        lock();
        if (s_join_state == NET_JOIN_TRYING) {
            s_join.saved = true;
            store_networks(&s_join, NULL);
            load_networks();
            s_network = 0;  // the joined network is now first
            s_join_state = NET_JOIN_OK;
            ESP_LOGI(TAG, "joined and saved '%s'", s_join.ssid);
        }
        s_failures = 0;
        unlock();
        xEventGroupSetBits(s_events, CONNECTED_BIT);
    }
}

esp_err_t net_start(void)
{
    s_events = xEventGroupCreate();
    s_lock = xSemaphoreCreateMutex();
    esp_timer_create_args_t ta = {.callback = on_reconnect_timer, .name = "fido_wifi_retry"};
    ESP_RETURN_ON_ERROR(esp_timer_create(&ta, &s_reconnect), TAG, "timer");
    ESP_RETURN_ON_ERROR(esp_netif_init(), TAG, "netif");
    ESP_RETURN_ON_ERROR(esp_event_loop_create_default(), TAG, "event loop");
    esp_netif_create_default_wifi_sta();
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_RETURN_ON_ERROR(esp_wifi_init(&init), TAG, "wifi init");
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi, NULL));
    ESP_RETURN_ON_ERROR(esp_wifi_set_storage(WIFI_STORAGE_RAM), TAG, "storage");
    ESP_RETURN_ON_ERROR(esp_wifi_set_mode(WIFI_MODE_STA), TAG, "mode");
    lock();
    load_networks();
    use_network(0);
    unlock();
    ESP_RETURN_ON_ERROR(esp_wifi_start(), TAG, "start");
    // Power save makes the radio doze and miss ARP/incoming packets; the board is on USB or a
    // battery that the voice turns drain far more than the radio does.
    esp_wifi_set_ps(WIFI_PS_NONE);
    ESP_LOGI(TAG, "%d Wi-Fi network(s) known; gateway %s", s_count,
             net_configured() ? CONFIG_FIDO_GATEWAY_URL : "(not configured)");
    if (!net_configured()) {
        ESP_LOGW(TAG, "gateway not configured (idf.py menuconfig -> FIDO device); voice is off");
        return ESP_ERR_INVALID_STATE;  // Wi-Fi still runs, so the settings screen works
    }
    return ESP_OK;
}

/* ------------------------------------------------------------------ settings screen API */

esp_err_t net_scan_start(void)
{
    if (!s_lock) {
        return ESP_ERR_INVALID_STATE;
    }
    if (s_scanning) {
        return ESP_OK;
    }
    s_scan_ready = false;
    s_hold = true;
    if (!net_connected()) {
        esp_timer_stop(s_reconnect);
        esp_wifi_disconnect();  // a scan can't run while the radio is busy connecting
    }
    wifi_scan_config_t sc = {.show_hidden = false};
    esp_err_t err = esp_wifi_scan_start(&sc, false);
    if (err != ESP_OK) {
        s_hold = false;
        if (!net_connected()) {
            schedule_connect(100);
        }
        return err;
    }
    s_scanning = true;
    return ESP_OK;
}

bool net_scan_busy(void)
{
    return s_scanning;
}

int net_scan_results(net_ap_t *out, int max)
{
    if (!s_lock || !s_scan_ready) {
        return -1;
    }
    lock();
    int n = s_ap_count < max ? s_ap_count : max;
    memcpy(out, s_aps, (size_t)n * sizeof *out);
    unlock();
    return n;
}

esp_err_t net_join(const char *ssid, const char *password)
{
    if (!s_lock || !ssid || !ssid[0] || strlen(ssid) > 32 || strlen(password) > 64) {
        return ESP_ERR_INVALID_ARG;
    }
    lock();
    memset(&s_join, 0, sizeof s_join);
    strlcpy(s_join.ssid, ssid, sizeof s_join.ssid);
    strlcpy(s_join.password, password, sizeof s_join.password);
    s_join_failures = 0;
    s_join_state = NET_JOIN_TRYING;
    unlock();
    ESP_LOGI(TAG, "joining '%s' from the settings screen", ssid);
    esp_timer_stop(s_reconnect);
    esp_wifi_disconnect();
    apply_config(&s_join);
    schedule_connect(300);
    return ESP_OK;
}

net_join_t net_join_state(void)
{
    return s_join_state;
}

void net_join_clear(void)
{
    if (s_join_state != NET_JOIN_TRYING) {
        s_join_state = NET_JOIN_NONE;
    }
}

void net_status(net_status_t *out)
{
    memset(out, 0, sizeof *out);
    out->connected = net_connected();
    if (out->connected) {
        wifi_ap_record_t ap;
        if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
            strlcpy(out->ssid, (const char *)ap.ssid, sizeof out->ssid);
            out->rssi = ap.rssi;
        }
        esp_netif_ip_info_t ip;
        esp_netif_t *nif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
        if (nif && esp_netif_get_ip_info(nif, &ip) == ESP_OK) {
            snprintf(out->ip, sizeof out->ip, IPSTR, IP2STR(&ip.ip));
        }
    } else if (s_lock) {
        lock();
        if (s_join_state == NET_JOIN_TRYING) {
            strlcpy(out->ssid, s_join.ssid, sizeof out->ssid);
        } else if (s_count > 0) {
            strlcpy(out->ssid, s_nets[s_network].ssid, sizeof out->ssid);
        }
        unlock();
    }
    if (s_lock) {
        lock();
        out->known = s_count;
        for (int i = 0; i < s_count; i++) {
            if (s_nets[i].saved && !strcmp(s_nets[i].ssid, out->ssid)) {
                out->saved = true;
            }
        }
        unlock();
    }
    out->gateway_age_s = s_gateway_ok_us ? (int)((esp_timer_get_time() - s_gateway_ok_us) / 1000000) : -1;
}

esp_err_t net_forget(const char *ssid)
{
    if (!s_lock) {
        return ESP_ERR_INVALID_STATE;
    }
    lock();
    bool current = s_count > 0 && !strcmp(s_nets[s_network].ssid, ssid);
    store_networks(NULL, ssid);
    load_networks();
    if (current) {
        use_network(0);  // the next known network, if any
    }
    unlock();
    ESP_LOGI(TAG, "forgot '%s'", ssid);
    if (current) {
        esp_wifi_disconnect();  // the disconnect event reconnects with the new config
    }
    return ESP_OK;
}

static void gateway_ok(void)
{
    s_gateway_ok_us = esp_timer_get_time();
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
    if (out->http_status / 100 == 2) {
        gateway_ok();
    }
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

esp_err_t net_get_sync(int64_t *epoch, int32_t *utc_offset, char *event, size_t event_cap)
{
    if (!net_connected()) {
        return ESP_ERR_INVALID_STATE;
    }
    esp_http_client_handle_t c = client_for("/v1/sync", 8000, NULL);
    if (!c) {
        return ESP_ERR_NO_MEM;
    }
    esp_http_client_set_method(c, HTTP_METHOD_GET);
    char body[160] = {0};
    esp_err_t err = esp_http_client_open(c, 0);
    if (err == ESP_OK) {
        esp_http_client_fetch_headers(c);
        int status = esp_http_client_get_status_code(c);
        int n = esp_http_client_read(c, body, sizeof body - 1);
        err = (status == 200 && n > 0) ? ESP_OK : ESP_FAIL;
        if (err == ESP_OK) {
            gateway_ok();
        }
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
    if (event && event_cap) {
        event[0] = 0;
        const char *ev = strstr(body, "\"event\": \"");  // Python's json.dumps puts a space
        if (ev) {
            ev += 10;
            size_t n = 0;
            while (ev[n] && ev[n] != '"' && n + 1 < event_cap) {
                n++;
            }
            memcpy(event, ev, n);
            event[n] = 0;
        }
    }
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
    if (err == ESP_OK && esp_http_client_get_status_code(c) / 100 == 2) {
        gateway_ok();
    }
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
