#pragma once
/*
 * Wi-Fi (station mode) and the authenticated link to the FIDO gateway on the Mac.
 * Credentials come from Kconfig (idf.py menuconfig -> "FIDO device"), stored in the
 * git-ignored sdkconfig. Nothing here prints the password or the token.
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

bool net_configured(void);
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
/* GET /v1/sync: Unix time and the owner's UTC offset in seconds (D39). */
esp_err_t net_get_sync(int64_t *epoch, int32_t *utc_offset);
/* POST one device event JSON to /v1/events (best effort, short timeout). */
esp_err_t net_post_event(const char *json);
/* Once connected, GET /v1/health and log whether the gateway answers (diagnostics). */
void net_probe_gateway(void);
