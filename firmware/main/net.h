#pragma once
/*
 * Wi-Fi (station mode) and the authenticated link to the FIDO gateway on the Mac.
 * Networks: the ones joined on the settings screen (saved in NVS, newest first), then the ones
 * from Kconfig (idf.py menuconfig -> "FIDO device", in the git-ignored sdkconfig). The gateway
 * URL and token come from Kconfig only. Nothing here prints a password or the token.
 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

typedef struct {
    int http_status;
    size_t audio_len;      // reply bytes received (WAV, streamed to the sink)
    char expression[16];   // X-Fido-Expression
    char state[16];        // X-Fido-State
    char command[16];      // X-Fido-Command: volume_up, volume_down, sleep, wake (D36), or ""
    char timing[48];       // X-Fido-Timing: server stage times
    char timer[24];        // X-Fido-Timer: "<id>,<seconds>" for the timer command (D39)
} gateway_reply_t;

/* Receives the reply body (a WAV) chunk by chunk as it arrives, so playback can start early. */
typedef void (*net_audio_sink_t)(const uint8_t *data, size_t len, void *ctx);

/* True when the gateway URL and token are set (voice needs them; Wi-Fi does not). */
bool net_configured(void);
/* Starts Wi-Fi (call after nvs_flash_init). Returns ESP_ERR_INVALID_STATE when the gateway is not
   configured: Wi-Fi still runs then, so networks can be joined from the settings screen. */
esp_err_t net_start(void);
bool net_connected(void);
/* POST a WAV to /v1/voice over a persistent connection; the reply streams into `sink`.
   Blocks for the whole turn. */
esp_err_t net_voice_turn(const uint8_t *wav, size_t wav_len, gateway_reply_t *out,
                         net_audio_sink_t sink, void *sink_ctx);
/* POST any body to a gateway path over the same persistent connection and stream the audio reply
   (ADPCM) into `sink`. HTTP 204 means "nothing to say" (out->http_status == 204). */
esp_err_t net_audio_post(const char *path, const uint8_t *body, size_t len,
                         const char *content_type, gateway_reply_t *out, net_audio_sink_t sink,
                         void *sink_ctx);
/* GET /v1/sync: Unix time, the owner's UTC offset in seconds (D39) and today's date event
   ("birthday", "christmas" or "", D47) copied into `event`. */
esp_err_t net_get_sync(int64_t *epoch, int32_t *utc_offset, char *event, size_t event_cap);
/* POST one device event JSON to /v1/events (best effort, short timeout). */
esp_err_t net_post_event(const char *json);
/* Once connected, GET /v1/health and log whether the gateway answers (diagnostics). */
void net_probe_gateway(void);

/* ---- settings screen (D43) ---- */
typedef struct {
    char ssid[33];
    int rssi;     // dBm
    bool secure;  // needs a password
} net_ap_t;

typedef enum { NET_JOIN_NONE = 0, NET_JOIN_TRYING, NET_JOIN_OK, NET_JOIN_FAILED } net_join_t;

typedef struct {
    bool connected;
    char ssid[33];      // connected, or being tried
    int rssi;           // when connected
    char ip[16];        // when connected
    bool saved;         // this network was joined on the screen (can be forgotten)
    int known;          // networks in the list
    int gateway_age_s;  // seconds since the gateway last answered OK, -1 = never
} net_status_t;

/* Start a scan (non-blocking). Results: net_scan_results() returns -1 until it finishes. */
esp_err_t net_scan_start(void);
bool net_scan_busy(void);
int net_scan_results(net_ap_t *out, int max);  // strongest first
/* Try this network now; it is saved (top of the list) only once it gives an IP. */
esp_err_t net_join(const char *ssid, const char *password);
net_join_t net_join_state(void);
void net_join_clear(void);  // forget the last OK/FAILED result
void net_status(net_status_t *out);
/* Remove a network saved from the screen (menuconfig networks stay). */
esp_err_t net_forget(const char *ssid);
