"""Gemeinsame Einstellungen; lädt beim Import die .env."""

import logging
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import find_dotenv, load_dotenv

ENV_FILE = find_dotenv(usecwd=True) or ".env"
load_dotenv(ENV_FILE)

DATA_DIR = Path(os.getenv("HANS_DATA_DIR", "data"))
TZ = ZoneInfo("Europe/Berlin")
WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def phone_digits(number: str) -> str:
    """Telefonnummer → nur Ziffern mit Ländervorwahl (0176… → 49176…)."""
    n = "".join(c for c in number if c.isdigit() or c == "+")
    if n.startswith("+"):
        return n[1:]
    if n.startswith("00"):
        return n[2:]
    if n.startswith("0"):
        return "49" + n[1:]
    return n


# Familie für den Prompt: HANS_FAMILY=Name: Rolle; Name: Rolle; … – der erste Eintrag ist der Hauptansprechpartner.
# Namen stehen nur in der .env, nicht im Code.
FAMILY = [m.strip() for m in os.getenv("HANS_FAMILY", "").split(";") if m.strip()]
OWNER = FAMILY[0].partition(":")[0].strip() if FAMILY else "Chef"


def persona(family: bool = True) -> str:
    """hans.md mit eingesetzter Familie. family=False (Telefonat mit Fremden): ohne die Namen –
    was Hans nicht weiß, kann er nicht ausplaudern."""
    if not FAMILY:
        logging.getLogger("hans.config").warning("HANS_FAMILY fehlt in der .env – Hans kennt die Familie nicht")
    if family:
        family = "\n".join(f"- {m}" for m in FAMILY) or "- (nicht hinterlegt)"
    else:
        family = "- In diesem Gespräch kennst du die Familie nicht mit Namen – nur, was im Auftrag steht."
    text = Path(__file__).with_name("hans.md").read_text().strip()
    return text.replace("{owner}", OWNER).replace("{family}", family)


# Familie mit Telefonnummern: HANS_FAMILY_PHONES=Name=+49176…,Name2=+49157…
FAMILY_PHONES = {
    name.strip(): phone_digits(num)
    for name, _, num in (p.partition("=") for p in os.getenv("HANS_FAMILY_PHONES", "").split(","))
    if name.strip() and num.strip()
}


# Eigennamen als Wortliste für die Spracherkennung („Name3 und Name4: die Kinder“ → Name3, Name4)
VOCABULARY = list(dict.fromkeys([
    "Hans",
    *(n.strip() for m in FAMILY for n in re.split(r",|&|\bund\b", m.partition(":")[0]) if n.strip()),
    *FAMILY_PHONES,
]))


def family_member(*numbers: str | None) -> str | None:
    """Name des Familienmitglieds zu einer der Nummern (WhatsApp-ID, +49…, 0176…) oder None."""
    wanted = {phone_digits(n) for n in numbers if n}
    return next((name for name, num in FAMILY_PHONES.items() if num in wanted), None)
