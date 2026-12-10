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
    uint8_t *audio;        // reply WAV in PSRAM (caller frees with free()), or NULL
    size_t audio_len;
    char expression[16];   // from X-Fido-Expression
    char state[16];        // from X-Fido-State
} gateway_reply_t;

bool net_configured(void);
esp_err_t net_start(void);
bool net_connected(void);
/* POST a WAV to /v1/voice and collect the reply. Blocks (a voice turn takes seconds). */
esp_err_t net_voice_turn(const uint8_t *wav, size_t wav_len, gateway_reply_t *out);
/* POST one device event JSON to /v1/events (best effort, short timeout). */
esp_err_t net_post_event(const char *json);
/* Once connected, GET /v1/health and log whether the gateway answers (diagnostics). */
void net_probe_gateway(void);
