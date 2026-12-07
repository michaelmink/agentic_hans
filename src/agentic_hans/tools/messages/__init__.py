"""WhatsApp-Nachrichten an Familienmitglieder (HANS_FAMILY_PHONES) – nur an diese, an niemanden sonst."""

import logging
from typing import Awaitable, Callable

from langchain_core.runnables import RunnableConfig

from agentic_hans.config import FAMILY_PHONES

log = logging.getLogger("hans.messages")

NAME = "Nachrichten"

# vom WhatsApp-Gateway gesetzt: deliver(name, text, sender) → Fehlertext oder None
deliver: Callable[[str, str, str | None], Awaitable[str | None]] | None = None


def available() -> bool:
    return bool(FAMILY_PHONES)


async def send_message(recipient: str, text: str, config: RunnableConfig) -> str:
    """Schickt einem Familienmitglied eine WhatsApp-Nachricht ({family}).

    Args:
        recipient: Name des Familienmitglieds, z. B. "Janine".
        text: Die Nachricht, so wie sie ankommen soll – direkt an den Empfänger formuliert.
    """
    name = next((n for n in FAMILY_PHONES if n.lower() == recipient.strip().lower()), None)
    if name is None:
        return f"Nachrichten gehen nur an die Familie: {', '.join(FAMILY_PHONES)}."
    if deliver is None:
        return "WhatsApp ist gerade nicht verbunden."
    sender = config.get("configurable", {}).get("sender_name")
    if sender and sender != name:
        text = f"💬 Von {sender}:\n{text}"
    if error := await deliver(name, text, sender):
        return error
    log.info("Nachricht an %s gesendet", name)
    return f"Nachricht an {name} gesendet."


send_message.__doc__ = send_message.__doc__.replace("{family}", ", ".join(FAMILY_PHONES) or "keine")

TOOLS = [send_message]
