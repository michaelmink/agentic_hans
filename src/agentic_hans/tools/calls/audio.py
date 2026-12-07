"""Telefon-Audio ↔ Gemini Live.

Twilio Media Streams: G.711 μ-law, 8 kHz, mono.
Gemini Live: rein PCM16 16 kHz, raus PCM16 24 kHz.
(audioop gibt es seit Python 3.13 nicht mehr, daher numpy.)
"""

import numpy as np

_BIAS, _CLIP = 0x84, 32635


def _ulaw_decode_table() -> np.ndarray:
    u = ~np.arange(256, dtype=np.int32) & 0xFF
    sign, exponent, mantissa = u & 0x80, (u >> 4) & 0x07, u & 0x0F
    magnitude = (((mantissa << 3) + _BIAS) << exponent) - _BIAS
    return np.where(sign, -magnitude, magnitude).astype(np.int16)


_DECODE = _ulaw_decode_table()


def ulaw_to_pcm16(data: bytes) -> np.ndarray:
    return _DECODE[np.frombuffer(data, dtype=np.uint8)]


def pcm16_to_ulaw(samples: np.ndarray) -> bytes:
    s = samples.astype(np.int32)
    sign = np.where(s < 0, 0x80, 0)
    s = np.minimum(np.abs(s), _CLIP) + _BIAS
    exponent = np.clip(np.floor(np.log2(s)).astype(np.int32) - 7, 0, 7)
    mantissa = (s >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa) & 0xFF).astype(np.uint8).tobytes()


def resample(samples: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or not len(samples):
        return samples
    x = samples.astype(np.float32)
    if dst < src:  # vor dem Ausdünnen glätten, sonst klirrt es (Aliasing)
        k = int(round(src / dst))
        x = np.convolve(x, np.ones(k, dtype=np.float32) / k, mode="same")
    positions = np.arange(0, len(x), src / dst)
    return np.interp(positions, np.arange(len(x)), x).astype(np.int16)


def rms(ulaw: bytes) -> float:
    """Lautstärke eines μ-law-Pakets (int16-Skala)."""
    s = ulaw_to_pcm16(ulaw).astype(np.float32)
    return float(np.sqrt(np.mean(s * s))) if len(s) else 0.0


def twilio_to_gemini(payload: bytes) -> bytes:
    return resample(ulaw_to_pcm16(payload), 8000, 16000).astype("<i2").tobytes()


def gemini_to_twilio(pcm24k: bytes) -> bytes:
    return pcm16_to_ulaw(resample(np.frombuffer(pcm24k, dtype="<i2"), 24000, 8000))
