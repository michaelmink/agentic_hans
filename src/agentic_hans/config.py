"""Gemeinsame Einstellungen; lädt beim Import die .env."""

import os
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


# Familie mit Telefonnummern: HANS_FAMILY_PHONES=Michi=+49176…,Janine=+49157…
FAMILY_PHONES = {
    name.strip(): phone_digits(num)
    for name, _, num in (p.partition("=") for p in os.getenv("HANS_FAMILY_PHONES", "").split(","))
    if name.strip() and num.strip()
}


def family_member(*numbers: str | None) -> str | None:
    """Name des Familienmitglieds zu einer der Nummern (WhatsApp-ID, +49…, 0176…) oder None."""
    wanted = {phone_digits(n) for n in numbers if n}
    return next((name for name, num in FAMILY_PHONES.items() if num in wanted), None)
