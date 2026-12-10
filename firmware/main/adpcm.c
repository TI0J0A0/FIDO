#include "adpcm.h"

static const int8_t INDEX[8] = {-1, -1, -1, -1, 2, 4, 6, 8};
static const int16_t STEPS[89] = {
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60,
    66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371,
    408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878,
    2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845,
    8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086,
    29794, 32767};

static int16_t step_update(adpcm_state_t *st, int code)
{
    int step = STEPS[st->index];
    int diff = step >> 3;
    if (code & 4) diff += step;
    if (code & 2) diff += step >> 1;
    if (code & 1) diff += step >> 2;
    int p = st->predictor + ((code & 8) ? -diff : diff);
    st->predictor = p < -32768 ? -32768 : (p > 32767 ? 32767 : p);
    int i = st->index + INDEX[code & 7];
    st->index = i < 0 ? 0 : (i > 88 ? 88 : i);
    return (int16_t)st->predictor;
}

void adpcm_encode(adpcm_state_t *st, const int16_t *pcm, size_t n, uint8_t *out)
{
    for (size_t i = 0; i < n; i++) {
        int step = STEPS[st->index];
        int delta = pcm[i] - st->predictor;
        int code = 0;
        if (delta < 0) {
            code = 8;
            delta = -delta;
        }
        if (delta >= step) {
            code |= 4;
            delta -= step;
        }
        if (delta >= step >> 1) {
            code |= 2;
            delta -= step >> 1;
        }
        if (delta >= step >> 2) {
            code |= 1;
        }
        step_update(st, code);
        if (i & 1) {
            out[i >> 1] |= (uint8_t)(code << 4);
        } else {
            out[i >> 1] = (uint8_t)code;
        }
    }
}

void adpcm_decode(adpcm_state_t *st, const uint8_t *in, size_t len, int16_t *out)
{
    for (size_t i = 0; i < len; i++) {
        out[2 * i] = step_update(st, in[i] & 0x0F);
        out[2 * i + 1] = step_update(st, in[i] >> 4);
    }
}
