"""Telefon für Hans: Twilio-Nummer + Gemini Live.

- Hans ruft im Auftrag an (call_phone) und berichtet danach im WhatsApp-Chat.
- Familienmitglieder (HANS_ALLOWLIST) können Hans anrufen und mit ihm sprechen.
Im Gespräch hat Hans dieselben Tools wie in WhatsApp (Kalender, Notizen, …).

Benötigt in .env:
  TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN
  TWILIO_NUMBER     Twilio-Nummer (raus + rein) oder bei Twilio bestätigte eigene Nummer
                    („Verified Caller ID“, dann nur ausgehende Anrufe)
  HANS_PUBLIC_URL   feste öffentliche https-Adresse, die auf HANS_CALLS_PORT zeigt (Cloudflare Tunnel).
                    Leer = Hans startet selbst einen Schnelltunnel (tunnel.py, cloudflared nötig).
  CLOUDFLARE_TUNNEL_TOKEN  optional: Hans startet den festen Tunnel zu HANS_PUBLIC_URL selbst (tunnel.py)
Optional: HANS_CALLS_PORT (8780), HANS_CALLS_MODEL, HANS_CALLS_MAX_MINUTES (10),
          HANS_CALLS_MAX_PER_DAY (10), HANS_CALLS_ON_BEHALF_OF (erster Name aus HANS_FAMILY),
          HANS_CALLS_RECORD (true) – Tonaufnahme jedes Gesprächs neben der Mitschrift in data/calls/

Nur mit Twilio-Nummer – Webhook in der Twilio-Konsole (Nummer → Voice → „A call comes in“):
  POST  {HANS_PUBLIC_URL}/calls/incoming
Testen:  uv run python -m agentic_hans.tools.calls check
"""

import asyncio
import logging
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable, Literal

from langchain_core.runnables import RunnableConfig

from agentic_hans.config import DATA_DIR, FAMILY_PHONES, OWNER, TZ, family_member, phone_digits

log = logging.getLogger("hans.calls")

NAME = "Telefon"
PORT = int(os.getenv("HANS_CALLS_PORT", "8780"))
MODEL = os.getenv("HANS_CALLS_MODEL", "gemini-live-1")
VOICE = os.getenv("HANS_TTS_VOICE", "Charon")
MAX_MINUTES = int(os.getenv("HANS_CALLS_MAX_MINUTES", "10"))
MAX_PER_DAY = int(os.getenv("HANS_CALLS_MAX_PER_DAY", "10"))
ON_BEHALF_OF = os.getenv("HANS_CALLS_ON_BEHALF_OF") or OWNER
RECORD = os.getenv("HANS_CALLS_RECORD", "true").lower() in ("1", "true", "ja", "yes")
CALLS_DIR = DATA_DIR / "calls"
# Sonderrufnummern (teuer) und Service-/Notrufnummern (11x) sperren
BLOCKED_PREFIXES = ("+49900", "+49137", "+49138", "+49118", "+4911", "+49190")

# vom WhatsApp-Gateway gesetzt: report(chat_id, text, call_id) schickt den Bericht und trägt
# get_call_result(call_id) samt Ergebnis ins Gedächtnis des Chats ein
report: Callable[[str, str, str | None], Awaitable[None]] | None = None


@dataclass
class CallSession:
    direction: Literal["outbound", "inbound"]
    number: str
    task: str = ""
    details: str = ""
    chat_id: str | None = None  # wohin der Bericht geht
    family: str | None = None  # Name, wenn das Gegenüber zur Familie gehört (dann volle Tools)
    may_book: bool = False  # bei Fremden: Kalender prüfen und einen Termin eintragen erlaubt (nur Terminaufträge)
    first_audio_s: float | None = None  # Zeit bis zur ersten Silbe nach dem Abnehmen
    reply_latency: list[float] = field(default_factory=list)  # s vom letzten Wort des Gegenübers bis Hans antwortet
    events: list[str] = field(default_factory=list)  # technischer Ablauf mit Zeitpunkten (→ .log neben der Mitschrift)
    stats: dict[str, int] = field(default_factory=dict)  # Zähler: Unterbrechungen, Aussetzer, Anstöße
    warmup: object | None = None  # server.Warmup: Gemini-Verbindung + Vorstellung, vorbereitet beim Klingeln
    recording: object | None = None  # audio.Recorder, solange das Gespräch läuft
    sid: str | None = None
    transcript: list[str] = field(default_factory=list)
    started: datetime = field(default_factory=lambda: datetime.now(TZ))


# Einmalschlüssel → Gespräch; der Medienstrom muss den Schlüssel mitbringen
pending: dict[str, CallSession] = {}
active = 0  # laufende Gespräche (Medienstrom verbunden)
_recent_calls: deque[float] = deque()


def _env() -> tuple[str | None, str | None, str | None, str | None]:
    return (os.getenv("TWILIO_ACCOUNT_SID"), os.getenv("TWILIO_AUTH_TOKEN"),
            os.getenv("TWILIO_NUMBER"), os.getenv("HANS_PUBLIC_URL", "").rstrip("/") or None)


def available() -> bool:
    from agentic_hans.tools.calls import tunnel

    sid, token, number, url = _env()
    return bool(sid and token and number and (url or tunnel.binary()))


def public_url(path: str, scheme: str = "https") -> str:
    base = _env()[3]
    return re.sub(r"^https?", scheme, base) + path


def normalize(number: str) -> str:
    """Deutsche Schreibweisen → E.164 (+49…)."""
    n = re.sub(r"[^\d+]", "", number)
    if n.startswith("00"):
        n = "+" + n[2:]
    elif n.startswith("0"):
        n = "+49" + n[1:]
    elif not n.startswith("+"):
        n = "+" + n
    if not re.fullmatch(r"\+\d{7,15}", n):
        raise ValueError(f"Ungültige Telefonnummer: {number!r}")
    if n.startswith(BLOCKED_PREFIXES):
        raise ValueError(f"{n} ist eine Sonder- oder Servicenummer – dort rufe ich nicht an.")
    return n


def new_session(session: CallSession) -> str:
    key = secrets.token_urlsafe(24)
    pending[key] = session
    return key


def stream_twiml(key: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response><Connect>'
        f'<Stream url="{public_url("/calls/stream", "wss")}"><Parameter name="key" value="{key}"/></Stream>'
        "</Connect></Response>"
    )


def twilio_client():
    from twilio.rest import Client

    sid, token, _, _ = _env()
    return Client(sid, token)


def _rate_limited() -> bool:
    now = time.time()
    while _recent_calls and now - _recent_calls[0] > 86400:
        _recent_calls.popleft()
    return len(_recent_calls) >= MAX_PER_DAY


async def call_phone(number: str, task: str, details: str, book_appointment: bool, config: RunnableConfig) -> str:
    """Ruft eine Telefonnummer an und führt das Gespräch selbstständig (z. B. Termin vereinbaren,
    reservieren, nachfragen). Kehrt sofort zurück; das Ergebnis kommt nach dem Gespräch als eigene Nachricht.
    Nur aufrufen, nachdem der Nutzer Nummer und Auftrag ausdrücklich bestätigt hat.

    Familienmitglieder ({family}) können statt mit Nummer mit Namen angerufen werden, z. B. um sie zu
    erinnern oder etwas auszurichten – dann reicht eine kurze Rückfrage, wenn es nicht der Anfragende selbst ist.

    Args:
        number: Telefonnummer, z. B. "07071 123456", oder Name eines Familienmitglieds, z. B. "Anna".
        task: Der Auftrag in einem Satz, z. B. "Zahnarzttermin für Max zur Kontrolle vereinbaren".
        details: Alles, was am Telefon gebraucht wird: Namen, Geburtsdatum, Versicherung, Wunschzeiten,
            Personenzahl, was auf keinen Fall zugesagt werden darf usw. Leer lassen, wenn nichts weiter.
        book_appointment: true nur, wenn am Telefon ein Termin vereinbart werden soll – nur dann kann am Telefon
            der Kalender geprüft und der eine vereinbarte Termin eingetragen werden. Sonst false.
    """
    by_name = {n.lower(): num for n, num in FAMILY_PHONES.items()}
    if number.strip().lower() in by_name:
        number = "+" + by_name[number.strip().lower()]
    try:
        to = normalize(number)
    except ValueError as e:
        return str(e)
    if _rate_limited():
        return f"Tageslimit von {MAX_PER_DAY} Anrufen erreicht."
    from agentic_hans.tools.calls import tunnel

    if not _env()[3] or not await tunnel.reachable():
        if tunnel.managed() and await tunnel.ensure(PORT):
            log.info("Tunnel vor dem Anruf neu aufgebaut")
        else:
            return "Anruf nicht möglich: Hans ist gerade von außen nicht erreichbar (Tunnel). Später nochmal versuchen."
    session = CallSession("outbound", to, task, details, chat_id=config["configurable"].get("thread_id"),
                          family=family_member(to), may_book=book_appointment)
    key = new_session(session)
    from agentic_hans.tools.calls import server

    session.warmup = server.Warmup(session)  # läuft parallel zum Wählen und Klingeln
    try:
        call = await asyncio.to_thread(
            twilio_client().calls.create,
            to=to, from_=_env()[2], twiml=stream_twiml(key), time_limit=MAX_MINUTES * 60, timeout=30,
            status_callback=public_url("/calls/status"), status_callback_event=["completed"],
        )
    except Exception as e:
        pending.pop(key, None)
        session.warmup.discard()
        log.error("Anruf an %s fehlgeschlagen: %s", to, e)
        return f"Anruf konnte nicht gestartet werden: {str(e)[:200]}"
    session.sid = call.sid
    _recent_calls.append(time.time())
    log.info("Anruf an %s gestartet (%s): %s", to, call.sid, task)
    return (f"Anruf an {to} läuft (call_id: {call.sid}). "
            "Das Ergebnis kommt nach dem Gespräch automatisch per get_call_result.")


def transcript_path(session: CallSession) -> Path:
    return CALLS_DIR / f"{session.started:%Y%m%d-%H%M%S}-{session.direction}-{session.sid or 'ohne-id'}.md"


def call_results(call_id: str | None = None, number: str | None = None, full: int = 0) -> str:
    """Mitschrift eines Telefonats oder Übersicht der letzten; mit number nur Telefonate mit dieser Nummer.
    full: so viele der letzten Telefonate in der Übersicht gleich im Wortlaut anhängen."""
    paths = sorted(CALLS_DIR.glob("*.md")) if CALLS_DIR.is_dir() else []
    if number:
        # Kopfzeile: „# Anruf 30.12.2026 15:39 – outbound – +49…“
        paths = [p for p in paths
                 if phone_digits(p.read_text().split("\n", 1)[0].rsplit(" – ", 1)[-1]) == phone_digits(number)]
    if not paths:
        return "Noch keine früheren Telefonate mit dieser Person." if number else "Noch keine Telefonate."
    if call_id:
        match = [p for p in paths if p.stem.endswith(f"-{call_id}")]
        return match[-1].read_text() if match else f"Kein Telefonat mit call_id {call_id!r}."
    overview = "\n".join(" – ".join(p.read_text().split("\n", 2)[:2]) + f" (call_id: {p.stem.rsplit('-', 1)[-1]})"
                         for p in paths[-10:])
    return "\n\n".join([overview, *(p.read_text().strip() for p in paths[-full:])]) if full else overview


def get_call_result(call_id: str | None = None) -> str:
    """Liest Ergebnis und Mitschrift eines Telefonats, das du geführt hast.

    Args:
        call_id: call_id aus call_phone. Leer = Übersicht der letzten Telefonate (Datum, Nummer, Auftrag, call_id) –
            damit die passende call_id heraussuchen und für die ganze Mitschrift erneut aufrufen.
    """
    return call_results(call_id)


call_phone.__doc__ = call_phone.__doc__.replace("{family}", ", ".join(FAMILY_PHONES) or "keine hinterlegt")

TOOLS = [call_phone, get_call_result]
