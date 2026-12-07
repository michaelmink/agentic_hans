"""Sprachnachricht → Text, anbieterunabhängig.

Konfiguration in .env:  HANS_TRANSCRIBE=<anbieter>:<modell>
  openai:gpt-transcribe          (OPENAI_API_KEY)
  groq:whisper-large-v3-turbo    (GROQ_API_KEY, kostenlos)
  google_genai:gemini-3.5-flash-lite   (GEMINI_API_KEY)
"""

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
