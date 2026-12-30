"""Sprachnachricht → Text, anbieterunabhängig.

Konfiguration in .env:  HANS_TRANSCRIBE=<anbieter>:<modell>
  openai:gpt-transcribe          (OPENAI_API_KEY)
  groq:whisper-large-v3-turbo    (GROQ_API_KEY, kostenlos)
  google_genai:gemini-transcribe-1     (GEMINI_API_KEY) – eigenes Spracherkennungsmodell, bekommt Deutsch als
                                       Sprache und die Namen aus der .env als Wortliste
  google_genai:gemini-3.5-flash-lite   (GEMINI_API_KEY) – Allzweckmodell mit Transkriptions-Prompt
"""

import base64
import os
from pathlib import Path

GROQ_BASE_URL = "https://api.groq.com/openai/v1"


def _spec() -> tuple[str, str]:
    provider, _, model = os.getenv("HANS_TRANSCRIBE", "openai:gpt-transcribe").partition(":")
    return provider, model


async def transcribe(path: Path, mime: str = "audio/ogg") -> str:
    provider, model = _spec()

    if provider in ("openai", "groq"):
        from openai import AsyncOpenAI

        client = AsyncOpenAI(
            api_key=os.getenv("GROQ_API_KEY") if provider == "groq" else None,
            base_url=GROQ_BASE_URL if provider == "groq" else None,
        )
        with path.open("rb") as f:
            # WhatsApp liefert .ogg (Opus); manche APIs erkennen das Format nur an der Endung
            resp = await client.audio.transcriptions.create(model=model, file=(path.name, f), language="de")
        return resp.text.strip()

    if provider == "google_genai" and "transcribe" in model:
        from google import genai

        from agentic_hans import usage
        from agentic_hans.config import VOCABULARY

        resp = await genai.Client(http_options={"api_version": "v1beta"}).aio.interactions.create(
            model=model,
            # ohne Zusätze wie „; codecs=opus“ – die Schnittstelle kennt nur den reinen Typ
            input=[{"type": "audio", "data": base64.b64encode(path.read_bytes()).decode(),
                    "mime_type": mime.partition(";")[0].strip()}],
            generation_config={"transcription_config": {"language_codes": ["de-DE"], "custom_vocabulary": VOCABULARY}},
        )
        usage.record_interaction("Transkription", model, resp.usage)
        return (resp.output_text or "").strip()

    if provider == "google_genai":
        from google import genai
        from google.genai import types

        resp = await genai.Client().aio.models.generate_content(
            model=model,
            contents=[
                types.Part.from_bytes(data=path.read_bytes(), mime_type=mime),
                "Transkribiere diese Sprachnachricht wörtlich. Gib nur den Text aus.",
            ],
        )
        from agentic_hans import usage

        usage.record_gemini("Transkription", model, resp.usage_metadata)
        return (resp.text or "").strip()

    raise ValueError(f"Unbekannter Transkriptions-Anbieter: {provider!r}")
