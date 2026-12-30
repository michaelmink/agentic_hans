"""Erinnerungen an einzelne Kalendertermine – per WhatsApp-Nachricht oder Anruf an Familienmitglieder.

Gespeichert in data/reminders.json. Ein Hintergrund-Task (run) prüft alle 30 s, ob eine Erinnerung fällig ist,
und liest den Termin dafür neu aus dem Kalender: Wurde er verschoben, verschiebt sich die Erinnerung mit,
wurde er gelöscht, entfällt sie. Der Kalender wird nur abgefragt, wenn nötig: weit vor dem Zeitpunkt alle
15 Minuten, in den letzten 15 Minuten davor bei jedem Durchlauf.

Testen:  uv run python -m agentic_hans.tools.reminders
"""

import asyncio
import json
import logging
import secrets
import threading
from datetime import date, datetime, time, timedelta
from typing import Awaitable, Callable, Literal

from googleapiclient.errors import HttpError
from langchain_core.runnables import RunnableConfig

from agentic_hans import semantic
from agentic_hans.config import DATA_DIR, FAMILY_PHONES, TZ, WEEKDAYS
from agentic_hans.tools import calendar

log = logging.getLogger("hans.reminders")

NAME = "Erinnerungen"
FILE = DATA_DIR / "reminders.json"
CHECK_EVERY = 30  # s
GRACE = timedelta(minutes=30)  # verpasste Erinnerungen (Hans war aus) noch so lange nachholen
NEAR = timedelta(minutes=15)  # so lange vor dem Zeitpunkt wird bei jedem Durchlauf geprüft, vorher seltener

# vom WhatsApp-Gateway gesetzt: Nachricht an ein Familienmitglied schicken → Fehlertext oder None
deliver: Callable[[str, str, str | None], Awaitable[str | None]] | None = None


def available() -> bool:
    return calendar.available() and bool(FAMILY_PHONES)


# Tool-Aufrufe laufen parallel in Threads (z. B. fünf Erinnerungen auf einmal): Laden, Ändern und Speichern
# gehören unter eine Sperre – sonst überschreiben sie sich gegenseitig oder stolpern über die Zwischendatei.
_lock = threading.Lock()


def _load() -> list[dict]:
    try:
        return json.loads(FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _save(items: list[dict]) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1))
    tmp.replace(FILE)


def _add(r: dict) -> None:
    with _lock:
        _save([*_load(), r])


def _start(ev: dict) -> datetime:
    if "dateTime" in ev["start"]:
        return datetime.fromisoformat(ev["start"]["dateTime"]).astimezone(TZ)
    return datetime.combine(date.fromisoformat(ev["start"]["date"]), time.min, TZ)


def _fire_at(r: dict, ev: dict) -> datetime:
    if r.get("at"):
        return datetime.fromisoformat(r["at"])
    return _start(ev) - timedelta(minutes=r["minutes_before"])


def _find(day: str, title: str, calendar_name: str | None) -> list[tuple[str, dict]]:
    cals = calendar.calendars()
    if calendar_name:
        selected = {n: i for n, i in cals.items() if n.lower() == calendar_name.lower()}
    else:
        selected = {n: i for n, i in cals.items() if n.lower() not in calendar.HIDDEN}
    d = date.fromisoformat(day)
    t_min = datetime.combine(d, time.min, TZ).isoformat()
    t_max = datetime.combine(d, time.max, TZ).isoformat()
    tagged = [(n, ev) for n, i in selected.items() for ev in calendar._fetch(i, t_min, t_max)]
    hits = [(n, ev) for n, ev in tagged if title.lower() in calendar._title(ev).lower()]
    if not hits and tagged:
        keys = {f"{n}: {calendar._title(ev)}": (n, ev) for n, ev in tagged}
        try:
            hits = [keys[k] for k in semantic.select(title, list(keys), what="Kalendereinträge")]
        except Exception as e:
            log.warning("Semantische Terminsuche fehlgeschlagen: %s", e)
    return hits


def set_reminder(
    date_of_event: str, title: str, config: RunnableConfig, calendar_name: str | None = None,
    minutes_before: int = 60, remind_at: str | None = None, recipients: list[str] | None = None,
    channel: Literal["nachricht", "anruf"] = "nachricht",
) -> str:
    """Stellt eine Erinnerung an einen bestehenden Kalendertermin ein.

    Args:
        date_of_event: Tag des Termins, YYYY-MM-DD.
        title: Titel oder Thema des Termins, z. B. "Zahnarzt" (muss nicht exakt sein).
        calendar_name: Optional der Kalender, z. B. "Max". Leer = alle Kalender.
        minutes_before: Wie viele Minuten vor Beginn erinnert wird (z. B. 60, 1440 = ein Tag vorher).
        remind_at: Stattdessen ein fester Zeitpunkt "YYYY-MM-DDTHH:MM", z. B. am Vorabend um 19 Uhr.
        recipients: Wer erinnert wird ({family}). Leer = wer gerade schreibt.
        channel: "nachricht" (WhatsApp) oder "anruf".
    """
    sender = config.get("configurable", {}).get("sender_name")
    names = recipients or ([sender] if sender else [])
    known = {n.lower(): n for n in FAMILY_PHONES}
    if not names or any(n.lower() not in known for n in names):
        return f"Empfänger müssen aus der Familie sein: {', '.join(FAMILY_PHONES)}."
    names = [known[n.lower()] for n in names]

    hits = _find(date_of_event, title, calendar_name)
    if not hits:
        return f"Keinen Termin zu {title!r} am {date_of_event} gefunden."
    if len({calendar._title(ev) for _, ev in hits}) > 1:
        return "Mehrere Termine passen – bitte genauer angeben:\n" + "\n".join(calendar._format(n, ev)[1] for n, ev in hits)
    name, ev = hits[0]
    r = {
        "id": secrets.token_hex(3), "calendar_id": calendar.calendars()[name], "calendar": name,
        "event_id": ev["id"], "title": calendar._title(ev), "minutes_before": minutes_before,
        "at": None, "recipients": names, "channel": channel, "created_by": sender,
    }
    if remind_at:
        at = datetime.fromisoformat(remind_at.replace(" ", "T"))
        r["at"] = (at.replace(tzinfo=TZ) if at.tzinfo is None else at).isoformat()
    when = _fire_at(r, ev)
    if when < datetime.now(TZ):
        return f"Der Erinnerungszeitpunkt ({when:%d.%m. %H:%M}) liegt schon in der Vergangenheit."
    _add(r)
    log.info("Erinnerung %s: %s am %s an %s per %s", r["id"], r["title"], when, names, channel)
    return (f"Erinnerung eingestellt (id {r['id']}): {calendar._format(name, ev)[1]} – "
            f"{WEEKDAYS[when.weekday()]}, {when:%d.%m. %H:%M} Uhr per {channel} an {', '.join(names)}.")


def list_reminders() -> str:
    """Listet alle offenen Erinnerungen an Termine."""
    items = _load()
    if not items:
        return "Keine Erinnerungen eingestellt."
    lines = []
    for r in items:
        when = r["at"] or f"{r['minutes_before']} min vorher"
        lines.append(f"• {r['title']} ({r['calendar']}) – {when}, {r['channel']} an {', '.join(r['recipients'])} (id {r['id']})")
    return "\n".join(lines)


def delete_reminder(reminder_id: str) -> str:
    """Löscht eine Erinnerung (der Termin selbst bleibt).

    Args:
        reminder_id: id aus list_reminders.
    """
    with _lock:
        items = _load()
        rest = [r for r in items if r["id"] != reminder_id]
        if len(rest) == len(items):
            return f"Keine Erinnerung mit id {reminder_id!r}."
        _save(rest)
    return "Erinnerung gelöscht."


set_reminder.__doc__ = set_reminder.__doc__.replace("{family}", ", ".join(FAMILY_PHONES) or "keine")

TOOLS = [set_reminder, list_reminders, delete_reminder]


def _text(r: dict, ev: dict) -> str:
    start = _start(ev)
    line = f"⏰ Erinnerung: *{calendar._title(ev)}*"
    if "dateTime" in ev["start"]:
        line += f" – {WEEKDAYS[start.weekday()]}, {start:%d.%m.} um {start:%H:%M} Uhr"
    else:
        line += f" – {WEEKDAYS[start.weekday()]}, {start:%d.%m.} (ganztägig)"
    if loc := ev.get("location"):
        line += f"\n📍 {loc}"
    return line


async def _notify(r: dict, ev: dict) -> None:
    from agentic_hans import trace

    text = _text(r, ev)
    turn = trace.start("reminder", None, input=r["title"])
    try:
        await _deliver(r, text)
    finally:
        trace.finish(turn, text, recipients=r["recipients"], channel=r["channel"],
                     minutes_before=r["minutes_before"], fixed_time=bool(r.get("at")))


async def _deliver(r: dict, text: str) -> None:
    for name in r["recipients"]:
        if r["channel"] == "anruf":
            from agentic_hans.tools import calls

            if calls.available():
                result = await calls.call_phone(
                    name, f"{name} an einen Termin erinnern", text.replace("*", ""), book_appointment=False,
                    config={"configurable": {"thread_id": None}},  # Bericht nirgendwohin, die Erinnerung ist der Zweck
                )
                if "läuft" in result:
                    continue
                log.warning("Erinnerungsanruf an %s ging nicht: %s – schicke Nachricht", name, result)
        if deliver:
            if err := await deliver(name, text, None):
                log.warning("Erinnerung an %s nicht zugestellt: %s", name, err)


async def check_once(now: datetime | None = None) -> None:
    now = now or datetime.now(TZ)
    items, keep = _load(), []
    for r in items:
        if r.get("next_check") and now < datetime.fromisoformat(r["next_check"]):
            keep.append(r)  # noch weit weg – Kalender nicht abfragen
            continue
        try:
            ev = await asyncio.to_thread(
                lambda: calendar._service().events().get(calendarId=r["calendar_id"], eventId=r["event_id"]).execute()
            )
        except HttpError as e:
            if e.resp.status in (404, 410):
                log.info("Termin zu Erinnerung %s gelöscht – entfällt", r["id"])
                continue
            keep.append(r)  # vorübergehender Fehler, später nochmal
            continue
        if ev.get("status") == "cancelled":
            log.info("Termin zu Erinnerung %s abgesagt – entfällt", r["id"])
            continue
        when = _fire_at(r, ev)
        if now < when:
            # nächste Prüfung: in 15 min, aber spätestens 15 min vor dem Zeitpunkt (Termin könnte vorgezogen werden)
            r["next_check"] = min(now + NEAR, when - NEAR).isoformat() if when - now > NEAR else None
            keep.append(r)
        elif now - when <= GRACE and now < _start(ev) + timedelta(hours=1):
            log.info("Erinnerung %s fällig: %s", r["id"], r["title"])
            await _notify(r, ev)
        else:
            log.info("Erinnerung %s verpasst (fällig %s) – verworfen", r["id"], when)
    # in der Zwischenzeit neu angelegte Erinnerungen nicht überschreiben
    done = {r["id"] for r in items} - {r["id"] for r in keep}
    checked = {r["id"]: r.get("next_check") for r in keep}
    with _lock:
        current = _load()
        for r in current:
            if r["id"] in checked:
                r["next_check"] = checked[r["id"]]
        _save([r for r in current if r["id"] not in done])


async def run() -> None:
    while True:
        try:
            await check_once()
        except Exception:
            log.exception("Fehler beim Prüfen der Erinnerungen")
        await asyncio.sleep(CHECK_EVERY)
