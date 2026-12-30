"""Semantische Auswahl für die Tool-Suchen (Kalender, Notizen, …).

Ein kleines, günstiges LLM bekommt eine nummerierte Liste kurzer Einträge und wählt die aus,
die inhaltlich zur Suchanfrage passen – auch bei Synonymen, Oberbegriffen oder Tippfehlern.
Modell: HANS_SEARCH_MODEL (Standard: gemini-3.5-flash-lite).
"""

import os

from langchain.chat_models import init_chat_model
from pydantic import BaseModel, Field

from agentic_hans import usage


class _Matches(BaseModel):
    numbers: list[int] = Field(description="Nummern der passenden Einträge")


def select(query: str, entries: list[str], what: str = "Einträge", hint: str = "") -> set[str]:
    """Gibt die Einträge zurück, die inhaltlich zu query passen. Wirft bei API-Fehlern."""
    if not entries:
        return set()
    listing = "\n".join(f"{i}: {e}" for i, e in enumerate(entries))
    prompt = (
        f"Suchanfrage: {query!r}\n\n"
        f"Welche dieser {what} passen inhaltlich zur Suchanfrage? "
        "Berücksichtige Synonyme, Ober- und Unterbegriffe, Abkürzungen, Tippfehler und andere Sprachen "
        "(z. B. 'Arzt' passt zu 'Dr. Huber' und 'Zahnreinigung'). "
        f"{hint} Lieber einen Grenzfall mehr als einen Treffer zu wenig, aber nichts thematisch Fremdes."
        "\n\n" + listing
    )
    model = init_chat_model(
        os.getenv("HANS_SEARCH_MODEL", "google_genai:gemini-3.5-flash-lite"),
        max_retries=2, timeout=30, callbacks=[usage.Tracker("Suche")],
    )
    result = model.with_structured_output(_Matches).invoke(prompt)
    return {entries[i] for i in result.numbers if 0 <= i < len(entries)}
