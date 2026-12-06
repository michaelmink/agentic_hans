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
