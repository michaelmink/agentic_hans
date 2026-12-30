"""LLM-Anbindung, anbieterunabhängig über LangChain.

Konfiguration in .env:  HANS_MODEL=<anbieter>:<modell>[,<ausweichmodell>,...]
  openai:gpt-6-luna                (OPENAI_API_KEY)
  anthropic:claude-sonnet-5-6      (ANTHROPIC_API_KEY)
  google_genai:gemini-4-hydrogen   (GEMINI_API_KEY)
Fällt ein Modell aus (Überlastung, kein Guthaben, …), wird das nächste probiert.
"""

import base64
import logging
import os

from langchain.chat_models import init_chat_model
from langchain_core.tools import BaseTool

from agentic_hans import usage

log = logging.getLogger("hans.llm")


def model_specs() -> list[str]:
    return [m.strip() for m in os.getenv("HANS_MODEL", "openai:gpt-6-luna").split(",") if m.strip()]


def chat_model(tools: list[BaseTool], purpose: str = "Chat"):
    """Erstes Modell aus HANS_MODEL, die übrigen als automatische Ausweichmodelle."""
    models = []
    for spec in model_specs():
        try:
            # 2 Wiederholungen (mit Backoff) überbrücken kurze Überlastungen, bevor das Ausweichmodell übernimmt
            m = init_chat_model(spec, max_retries=2, timeout=60, callbacks=[usage.Tracker(purpose)])
        except Exception as e:  # z. B. fehlender API-Key
            log.warning("%s nicht nutzbar: %s", spec, str(e)[:150])
            continue
        m = m.bind_tools(tools) if tools else m
        if spec.startswith("anthropic:"):
            # zusätzlich automatische Cache-Marke am Ende: Folgeaufrufe derselben Runde (Tool-Schleife)
            # lesen auch den Gesprächsverlauf aus dem Cache
            m = m.bind(cache_control={"type": "ephemeral"})
        models.append(m)
    if not models:
        return None
    return models[0].with_fallbacks(models[1:]) if len(models) > 1 else models[0]


def media_block(data: bytes, mime: str) -> dict:
    """Bild/PDF als LangChain-Standardblock – jeder Anbieter übersetzt das selbst."""
    kind = "image" if mime.startswith("image/") else "file"
    return {"type": kind, "base64": base64.b64encode(data).decode(), "mime_type": mime}
