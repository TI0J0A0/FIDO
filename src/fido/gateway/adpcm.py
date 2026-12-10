"""IMA ADPCM for the board link: 4 bits per sample, so 16 kHz speech needs 8 KB/s instead of 32.

The board talks to the gateway over a phone hotspot and Tailscale Funnel, which measured ~25 KB/s:
raw 16-bit audio (32 KB/s) arrived slower than it played and the voice stuttered (D37).

Format ("audio/x-fido-adpcm"): mono, 16 kHz, one continuous IMA ADPCM stream that starts with
predictor 0 and step index 0; two samples per byte, low nibble first. No blocks or headers, so the
board can decode while bytes arrive. The same tables run in firmware/main/adpcm.c.

Design notes for study: ADPCM stores the *difference* from a prediction, quantized to 4 bits with
an adaptive step size. Speech changes smoothly, so the guess is usually close. Pure Python is fast
enough here: a 10 s reply is 160,000 samples (~0.1 s to encode).
"""

from __future__ import annotations

import array

MIME = "audio/x-fido-adpcm"

_INDEX = (-1, -1, -1, -1, 2, 4, 6, 8)
_STEPS = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66,
    73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408,
    449, 494, 544, 598, 658, 724, 796, 876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630,
    9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
)  # fmt: skip


def _step_update(predictor: int, index: int, code: int) -> tuple[int, int]:
    step = _STEPS[index]
    diff = step >> 3
    if code & 4:
        diff += step
    if code & 2:
        diff += step >> 1
    if code & 1:
        diff += step >> 2
    predictor += -diff if code & 8 else diff
    predictor = max(-32768, min(32767, predictor))
    index = max(0, min(88, index + _INDEX[code & 7]))
    return predictor, index


def encode(pcm: bytes) -> bytes:
    """16-bit little-endian mono PCM -> IMA ADPCM (two samples per byte, low nibble first)."""
    samples = array.array("h", pcm[: len(pcm) // 2 * 2])
    out = bytearray((len(samples) + 1) // 2)
    predictor, index = 0, 0
    for i, sample in enumerate(samples):
        step = _STEPS[index]
        delta = sample - predictor
        code = 0
        if delta < 0:
            code, delta = 8, -delta
        if delta >= step:
            code |= 4
            delta -= step
        if delta >= step >> 1:
            code |= 2
            delta -= step >> 1
        if delta >= step >> 2:
            code |= 1
        predictor, index = _step_update(predictor, index, code)
        if i & 1:
            out[i >> 1] |= code << 4
        else:
            out[i >> 1] = code
    return bytes(out)


def decode(data: bytes, samples: int | None = None) -> bytes:
    """IMA ADPCM -> 16-bit little-endian mono PCM. `samples` trims the padding nibble."""
    n = len(data) * 2 if samples is None else min(samples, len(data) * 2)
    out = array.array("h", bytes(2 * n))
    predictor, index = 0, 0
    for i in range(n):
        code = (data[i >> 1] >> 4) if i & 1 else (data[i >> 1] & 0x0F)
        predictor, index = _step_update(predictor, index, code)
        out[i] = predictor
    return out.tobytes()
