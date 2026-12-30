"""Text → WhatsApp-Sprachnachricht (OGG/Opus) mit Gemini TTS.

Konfiguration in .env:
  HANS_TTS=google_genai:gemini-3.8-flash-tts   (GEMINI_API_KEY)
  HANS_TTS_VOICE=Charon                        Stimme, z. B. Charon, Puck, Kore, Fenrir, Aoede
Kodierung zu Opus über soundfile (libsndfile), kein ffmpeg nötig.
"""

import io
import os
import re
from dataclasses import dataclass

import numpy as np
import soundfile as sf

from agentic_hans import usage

@dataclass
class Voice:
    ogg: bytes
    seconds: int
    waveform: bytes  # 64 Werte 0–100 für die Wellenform-Anzeige in WhatsApp


def speakable(text: str) -> str:
    """WhatsApp-Formatierung entfernen, damit sie nicht mitgesprochen wird."""
    text = re.sub(r"[*_~`]", "", text)
    text = re.sub(r"^\s*[•\-–]\s*", "", text, flags=re.M)
    return re.sub(r"\n{2,}", "\n", text).strip()


def _waveform(samples: np.ndarray, bars: int = 64) -> bytes:
    chunks = np.array_split(np.abs(samples.astype(np.float32)), bars)
    levels = np.array([c.mean() if len(c) else 0.0 for c in chunks])
    peak = levels.max() or 1.0
    return bytes(int(v) for v in levels / peak * 100)


async def synthesize(text: str) -> Voice:
    provider, _, model = os.getenv("HANS_TTS", "google_genai:gemini-3.8-flash-tts").partition(":")
    if provider != "google_genai":
        raise ValueError(f"Unbekannter TTS-Anbieter: {provider!r}")

    from google import genai
    from google.genai import types

    # TTS-Modelle gibt es nur in der v1beta-API
    client = genai.Client(http_options=types.HttpOptions(api_version="v1beta"))
    resp = await client.aio.models.generate_content(
        model=model,
        # nur der reine Text: Stilanweisungen davor spricht das Modell teils mit,
        # eine system_instruction unterstützen die TTS-Modelle nicht
        contents=speakable(text),
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=os.getenv("HANS_TTS_VOICE", "Charon")
                    )
                )
            ),
        ),
    )
    usage.record_gemini("Sprachausgabe", model, resp.usage_metadata)
    audio = resp.candidates[0].content.parts[0].inline_data
    if audio.mime_type.startswith("audio/wav") or audio.data[:4] == b"RIFF":
        samples, rate = sf.read(io.BytesIO(audio.data), dtype="int16")
    else:  # rohes PCM, z. B. "audio/L16;codec=pcm;rate=24000"
        rate = int(m.group(1)) if (m := re.search(r"rate=(\d+)", audio.mime_type)) else 24000
        samples = np.frombuffer(audio.data, dtype="<i2")

    buf = io.BytesIO()
    sf.write(buf, samples, rate, format="OGG", subtype="OPUS")
    return Voice(buf.getvalue(), max(1, round(len(samples) / rate)), _waveform(samples))
