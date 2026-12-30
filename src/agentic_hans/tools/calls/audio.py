"""Telefon-Audio ↔ Gemini Live.

Twilio Media Streams: G.711 μ-law, 8 kHz, mono.
Gemini Live: rein PCM16 16 kHz, raus PCM16 24 kHz.
(audioop gibt es seit Python 3.13 nicht mehr, daher numpy.)
"""

import math
from pathlib import Path

import numpy as np
import soundfile as sf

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


class Resampler:
    """Wandelt die Abtastrate um und merkt sich den Filterzustand über Paketgrenzen hinweg.

    Jedes Paket für sich zu filtern dämpft dessen Ränder – das knackt im Takt der Pakete."""

    def __init__(self, src: int, dst: int):
        g = math.gcd(src, dst)
        self._up, self._down = dst // g, src // g
        taps = 16 * max(self._up, self._down) + 1
        # Tiefpass knapp unter der halben niedrigeren Rate (gefensterter sinc), sonst klirrt es (Aliasing)
        n = np.arange(taps) - (taps - 1) / 2
        h = np.sinc(2 * 0.45 * min(src, dst) / (src * self._up) * n) * np.hamming(taps)
        self._h = (h / h.sum() * self._up).astype(np.float32)
        self._tail = np.zeros(taps - 1, dtype=np.float32)  # Ende des letzten Pakets
        self._skip = 0  # so viele gefilterte Werte bis zum nächsten, der behalten wird

    def process(self, samples: np.ndarray) -> np.ndarray:
        x = samples.astype(np.float32)
        if self._up > 1:
            stuffed = np.zeros(len(x) * self._up, dtype=np.float32)
            stuffed[:: self._up] = x
            x = stuffed
        x = np.concatenate((self._tail, x))
        self._tail = x[-len(self._tail):]
        y = np.convolve(x, self._h, mode="valid")
        out = y[self._skip :: self._down]
        self._skip = (self._skip - len(y)) % self._down
        return np.clip(np.rint(out), -32768, 32767).astype(np.int16)


def rms(ulaw: bytes) -> float:
    """Lautstärke eines μ-law-Pakets (int16-Skala)."""
    s = ulaw_to_pcm16(ulaw).astype(np.float32)
    return float(np.sqrt(np.mean(s * s))) if len(s) else 0.0


class Codec:
    """Audio-Umwandlung für ein Gespräch – eine Instanz pro Anruf, wegen des Filterzustands."""

    def __init__(self) -> None:
        self._to_gemini = Resampler(8000, 16000)
        self._to_phone = Resampler(24000, 8000)
        self._odd = b""  # halbes Sample am Paketende

    def to_gemini(self, ulaw: bytes) -> bytes:
        return self._to_gemini.process(ulaw_to_pcm16(ulaw)).astype("<i2").tobytes()

    def to_phone(self, pcm24k: bytes) -> bytes:
        data = self._odd + pcm24k
        cut = len(data) - len(data) % 2
        self._odd = data[cut:]
        return pcm16_to_ulaw(self._to_phone.process(np.frombuffer(data[:cut], dtype="<i2")))


class Recorder:
    """Mitschnitt eines Gesprächs in Stereo: links das Gegenüber, rechts Hans – so, wie es am Telefon zu hören war."""

    def __init__(self) -> None:
        self._phone, self._hans = bytearray(), bytearray()
        self._queue = bytearray()  # an Twilio geschickt, aber dort noch nicht abgespielt

    def phone(self, ulaw: bytes) -> None:
        """Paket vom Telefon. Twilio schickt sie lückenlos – sie sind der Takt, zu dem Hans' Audio „abgespielt“ wird."""
        self._phone += ulaw
        self._hans += bytes(self._queue[:len(ulaw)]).ljust(len(ulaw), b"\xff")
        del self._queue[:len(ulaw)]

    def hans(self, ulaw: bytes) -> None:
        self._queue += ulaw

    def clear(self) -> None:
        """Twilio hat den Puffer geleert (Unterbrechung) – der Rest wurde nie gehört."""
        self._queue.clear()

    def save(self, path: Path) -> bool:
        if not self._phone:
            return False
        stereo = np.stack((ulaw_to_pcm16(bytes(self._phone)), ulaw_to_pcm16(bytes(self._hans))), axis=1)
        sf.write(str(path), stereo, 8000, format="FLAC", subtype="PCM_16")
        return True
