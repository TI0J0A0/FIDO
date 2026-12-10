#pragma once
/*
 * IMA ADPCM, 4 bits per sample (D37): the board link carries 8 KB/s instead of 32 KB/s for 16 kHz
 * speech. One continuous stream per direction, starting at predictor 0 / index 0, low nibble first.
 * Mirrors src/fido/gateway/adpcm.py exactly.
 */
#include <stddef.h>
#include <stdint.h>

typedef struct {
    int predictor;
    int index;
} adpcm_state_t;

/* Encode n samples into out (n/2 bytes, rounded up). */
void adpcm_encode(adpcm_state_t *st, const int16_t *pcm, size_t n, uint8_t *out);
/* Decode len bytes (2*len samples) into out. */
void adpcm_decode(adpcm_state_t *st, const uint8_t *in, size_t len, int16_t *out);
