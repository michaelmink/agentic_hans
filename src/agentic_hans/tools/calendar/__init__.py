"""Google Calendar für Hans: alle Familienkalender lesen, im eigenen Kalender (HANS_CALENDAR_WRITABLE)
Termine anlegen, ändern und löschen.

Einmalige Anmeldung:   uv run python -m agentic_hans.tools.calendar auth  (zweistufig, siehe authorize)
Kalender auflisten:    uv run python -m agentic_hans.tools.calendar list
Termine testen:        uv run python -m agentic_hans.tools.calendar today

Zugang (in .env), bevorzugt:
  GOOGLE_SERVICE_ACCOUNT_JSON  Schlüssel eines Dienstkontos. Die Kalender werden mit dessen E-Mail-Adresse
                               geteilt (Hans-Kalender mit Schreibrecht). Kein Login, nichts läuft ab.
                               Freigegebene Kalender erscheinen nicht in der Kalenderliste des Dienstkontos –
                               Hans nimmt die IDs aus HANS_CALENDAR_ALIASES.
Alternativ OAuth: GOOGLE_CLIENT_ID/SECRET + GOOGLE_REFRESH_TOKEN (per `auth`, bei „Testing“ nur 7 Tage gültig).
"""

import json
import logging
import os
import threading
from datetime import date, datetime, time, timedelta
from functools import cache
from urllib.parse import parse_qs, urlparse

from dotenv import set_key
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from langchain_core.runnables import RunnableConfig

from agentic_hans import semantic
from agentic_hans.config import DATA_DIR, ENV_FILE, FAMILY_PHONES, TZ, WEEKDAYS

log = logging.getLogger("hans.calendar")

NAME = "Kalender"
SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",  # Kalenderliste + alle Termine lesen
    "https://www.googleapis.com/auth/calendar.events",    # Termine schreiben (im Code auf WRITABLE beschränkt)
]
TOKEN_URI = "https://oauth2.googleapis.com/token"
REDIRECT_URI = "http://localhost:8765/"
PENDING = DATA_DIR / ".google_auth_pending.json"

# Optionale Anzeigenamen: HANS_CALENDAR_ALIASES=kalender-id=Name,andere-id=Name
ALIASES = dict(
    pair.split("=", 1) for pair in os.getenv("HANS_CALENDAR_ALIASES", "").split(",") if "=" in pair
)
# Kalender (Anzeigenamen), die nur auf ausdrückliche Nachfrage abgefragt werden
HIDDEN = {n.strip().lower() for n in os.getenv("HANS_CALENDAR_HIDDEN", "").split(",") if n.strip()}
# einziger Kalender (Anzeigename), in den Hans schreiben darf
WRITABLE = os.getenv("HANS_CALENDAR_WRITABLE", "Hans")


def _client() -> tuple[str | None, str | None]:
    return os.getenv("GOOGLE_CLIENT_ID"), os.getenv("GOOGLE_CLIENT_SECRET")


def _service_account_info() -> dict | None:
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    return json.loads(raw) if raw else None


def available() -> bool:
    return bool(_service_account_info()) or (all(_client()) and bool(os.getenv("GOOGLE_REFRESH_TOKEN")))


def _flow(**kwargs) -> InstalledAppFlow:
    client_id, client_secret = _client()
    if not (client_id and client_secret):
        raise SystemExit("GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET fehlen in der .env.")
    flow = InstalledAppFlow.from_client_config(
        {"installed": {
            "client_id": client_id, "client_secret": client_secret, "token_uri": TOKEN_URI,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth", "redirect_uris": ["http://localhost"],
        }},
        SCOPES, **kwargs,
    )
    flow.redirect_uri = REDIRECT_URI
    return flow


def authorize(redirect_url: str | None = None) -> None:
    """Zweistufiger Login ohne lokalen Server (klappt auch über SSH/VS Code Remote).

    1. `auth`        → Login-Link ausgeben, Zwischenstand in data/ merken
    2. `auth <URL>`  → die URL aus der Adressleiste nach dem Login (Seite lädt nicht – egal) eintauschen
    """
    if redirect_url is None:
        flow = _flow(autogenerate_code_verifier=True)
        # prompt=consent: Google liefert nur dann sicher einen (neuen) Refresh-Token
        url, state = flow.authorization_url(access_type="offline", prompt="consent")
        PENDING.parent.mkdir(parents=True, exist_ok=True)
        PENDING.write_text(json.dumps({"state": state, "verifier": flow.code_verifier}))
        PENDING.chmod(0o600)
        print(f"1. Öffnen und mit Hans' Google-Konto anmelden:\n\n{url}\n")
        print("2. Danach lädt localhost:8765 nicht – das ist ok. Die komplette URL aus der Adressleiste kopieren und:")
        print("   uv run python -m agentic_hans.tools.calendar auth '<URL>'")
        return

    if not PENDING.exists():
        raise SystemExit("Kein laufender Login – zuerst `auth` ohne URL ausführen.")
    pending = json.loads(PENDING.read_text())
    params = parse_qs(urlparse(redirect_url.strip()).query)
    if "error" in params:
        raise SystemExit(f"Google meldet: {params['error'][0]}")
    if params.get("state", [None])[0] != pending["state"]:
        raise SystemExit("URL passt nicht zum aktuellen Login – `auth` neu starten.")
    flow = _flow(code_verifier=pending["verifier"])
    flow.fetch_token(code=params["code"][0])
    PENDING.unlink()
    creds = flow.credentials
    set_key(ENV_FILE, "GOOGLE_REFRESH_TOKEN", creds.refresh_token, quote_mode="never")
    print(f"✅ GOOGLE_REFRESH_TOKEN in {ENV_FILE} gespeichert (Rechte: {', '.join(creds.granted_scopes or SCOPES)})")


_local = threading.local()


def _service():
    """Eine Verbindung pro Thread: httplib2 ist nicht thread-sicher, Tools laufen aber parallel in Threads."""
    if not hasattr(_local, "service"):
        _local.service = _build_service()
    return _local.service


def _build_service():
    if info := _service_account_info():
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/calendar"]
        )
        return build("calendar", "v3", credentials=creds, cache_discovery=False)
    client_id, client_secret = _client()
    refresh_token = os.getenv("GOOGLE_REFRESH_TOKEN")
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError("Google-Login fehlt – einmalig `uv run python -m agentic_hans.tools.calendar auth` ausführen.")
    # ohne Zugriffstoken gestartet; google-auth holt sich vor der ersten Anfrage selbst eins
    creds = Credentials(None, refresh_token=refresh_token, token_uri=TOKEN_URI,
                        client_id=client_id, client_secret=client_secret)
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


@cache
def calendars() -> dict[str, str]:
    """Anzeigename → Kalender-ID für alle Kalender, die das Konto sieht."""
    items = _service().calendarList().list().execute().get("items", [])
    found = {ALIASES.get(c["id"], c.get("summaryOverride") or c["summary"]): c["id"] for c in items}
    if _service_account_info():
        # mit dem Dienstkonto geteilte Kalender stehen nicht in dessen Liste → aus HANS_CALENDAR_ALIASES
        found.update({name: cal_id for cal_id, name in ALIASES.items()})
    return found


def _format(name: str, ev: dict) -> tuple[str, str]:
    start = ev["start"].get("dateTime") or ev["start"]["date"]
    if "T" in start:
        dt = datetime.fromisoformat(start).astimezone(TZ)
        end = datetime.fromisoformat(ev["end"]["dateTime"]).astimezone(TZ)
        if end - dt < timedelta(days=1):
            when = f"{dt:%H:%M}–{end:%H:%M} Uhr"
        else:  # mehrtägig: Ende mit Tag nennen, sonst sähe es aus wie ein Termin nur am ersten Tag
            when = f"{dt:%H:%M} Uhr bis {WEEKDAYS[end.weekday()]}, {end:%d.%m.%Y} {end:%H:%M} Uhr"
    else:
        dt = datetime.fromisoformat(start)
        last = date.fromisoformat(ev["end"]["date"]) - timedelta(days=1)  # Google zählt das Ende exklusiv
        when = "ganztägig" if last <= dt.date() else f"ganztägig bis {WEEKDAYS[last.weekday()]}, {last:%d.%m.%Y}"
    line = f"{name}: {WEEKDAYS[dt.weekday()]}, {dt:%d.%m.%Y} – {when} {_title(ev)}"
    if loc := ev.get("location"):
        line += f" ({loc})"
    if name == WRITABLE:
        line += f" [id: {ev['id']}]"
    return dt.strftime("%Y%m%d%H%M"), line


def _title(ev: dict) -> str:
    return ev.get("summary", "(ohne Titel)")


_unreachable: set[str] = set()  # Kalender, auf die Hans gerade keinen Zugriff hat (z. B. nicht freigegeben)


def _fetch(cal_id: str, t_min: str, t_max: str) -> list[dict]:
    """Termine eines Kalenders; ist er nicht erreichbar, leer statt Abbruch der ganzen Abfrage."""
    try:
        items = _fetch_all(cal_id, t_min, t_max)
    except HttpError as e:
        if e.resp.status not in (403, 404):
            raise
        if cal_id not in _unreachable:
            log.warning("Kalender %s nicht erreichbar (HTTP %s) – übersprungen", cal_id, e.resp.status)
        _unreachable.add(cal_id)
        return []
    _unreachable.discard(cal_id)
    return items


def _skipped(names: list[str]) -> str:
    cals = calendars()
    missing = [n for n in names if cals.get(n) in _unreachable]
    return f"\n(Kein Zugriff auf: {', '.join(missing)} – Freigabe für Hans fehlt.)" if missing else ""


def _fetch_all(cal_id: str, t_min: str, t_max: str) -> list[dict]:
    events = _service().events()
    req = events.list(calendarId=cal_id, timeMin=t_min, timeMax=t_max, singleEvents=True, maxResults=2500)
    items = []
    while req is not None:
        resp = req.execute()
        items += resp.get("items", [])
        req = events.list_next(req, resp)
    return items


def _matches(search: str, tagged: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """Exakte Treffer (Titel, Ort, Beschreibung) plus inhaltlich ähnliche Termine."""
    def key(name: str, ev: dict) -> str:
        return f"{name}: {_title(ev)}"

    needle = search.lower()
    exact = {
        id(ev) for _, ev in tagged
        if needle in " ".join((_title(ev), ev.get("location", ""), ev.get("description", ""))).lower()
    }
    try:
        similar = semantic.select(
            search, sorted({key(n, ev) for n, ev in tagged}),
            what="Kalendereinträge (Format „Kalender: Titel“)",
            hint="Nennt die Anfrage eine Person, zählt deren Kalender.",
        )
    except Exception as e:
        log.warning("Semantische Suche fehlgeschlagen, nur exakte Treffer: %s", str(e)[:200])
        similar = set()
    log.info("Suche %r: %d exakt, %d Einträge semantisch", search, len(exact), len(similar))
    return [(n, ev) for n, ev in tagged if id(ev) in exact or key(n, ev) in similar]


def list_events(
    start_date: str, end_date: str, calendar_names: list[str] | None = None, search: str | None = None
) -> str:
    """Listet Termine aus den Google-Kalendern der Familie.

    Args:
        start_date: Erster Tag im Format YYYY-MM-DD (inklusive).
        end_date: Letzter Tag im Format YYYY-MM-DD (inklusive). Für einen einzelnen Tag gleich start_date.
        calendar_names: Optional nur diese Kalender (Anzeigenamen, i. d. R. Personen wie "Anna").
            Geht es um bestimmte Personen, deren Kalender hier angeben statt in search.
            Leer = alle Kalender außer: {hidden}.
        search: Optionale Suche nach Inhalt, z. B. "Zahnarzt" oder "Sport". Findet auch
            inhaltlich ähnliche Termine, nicht nur den exakten Wortlaut – also das Thema der Frage
            sinngemäß übernehmen statt raten, wie der Termin genau heißt. Keine Personennamen.
    """
    cals = calendars()
    wanted = {n.lower() for n in calendar_names or []}
    selected = {
        n: i for n, i in cals.items()
        if n.lower() in wanted or (not wanted and n.lower() not in HIDDEN)
    }
    if not selected:
        return f"Unbekannter Kalender. Verfügbar: {', '.join(cals)}"

    t_min = datetime.combine(date.fromisoformat(start_date), time.min, TZ).isoformat()
    t_max = datetime.combine(date.fromisoformat(end_date), time.max, TZ).isoformat()
    tagged = [(name, ev) for name, cal_id in selected.items() for ev in _fetch(cal_id, t_min, t_max)]
    if search:
        tagged = _matches(search, tagged)
        if not tagged:
            return f"Keine Termine zu {search!r} im Zeitraum."
    rows = [_format(name, ev) for name, ev in tagged]
    return ("\n".join(line for _, line in sorted(rows)) or "Keine Termine im Zeitraum.") + _skipped(list(selected))


def _writable_id() -> str:
    cal_id = calendars().get(WRITABLE)
    if not cal_id:
        raise ValueError(f"Kalender {WRITABLE!r} nicht gefunden (HANS_CALENDAR_WRITABLE prüfen).")
    return cal_id


def _when(value: str) -> dict:
    """'YYYY-MM-DD' → ganztägig, 'YYYY-MM-DDTHH:MM' (oder mit Leerzeichen) → mit Uhrzeit."""
    # ein angehängtes „Z“ kommt von Sprachmodellen aus Gewohnheit und meint Ortszeit, nicht Weltzeit –
    # wörtlich genommen läge der Termin eine oder zwei Stunden daneben
    value = value.strip().replace(" ", "T").removesuffix("Z")
    if "T" not in value:
        return {"date": date.fromisoformat(value).isoformat()}
    dt = datetime.fromisoformat(value)
    dt = dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt.astimezone(TZ)
    return {"dateTime": dt.isoformat(), "timeZone": str(TZ)}


def _shift(when: dict, delta: timedelta) -> dict:
    if "date" in when:
        return {"date": (date.fromisoformat(when["date"]) + delta).isoformat()}
    return {"dateTime": (datetime.fromisoformat(when["dateTime"]) + delta).isoformat(), "timeZone": str(TZ)}


def _end(start: dict, end: str | None) -> dict:
    if end is None:
        return _shift(start, timedelta(days=1) if "date" in start else timedelta(hours=1))
    e = _when(end)
    # Google zählt das Ende ganztägiger Termine exklusiv; der Nutzer meint den letzten Tag inklusive
    return _shift(e, timedelta(days=1)) if "date" in e else e


def _api_error(e: HttpError) -> str:
    if e.resp.status in (401, 403):
        return ("Keine Schreibrechte für den Kalender – Google-Login mit "
                "`uv run python -m agentic_hans.tools.calendar auth` erneuern.")
    if e.resp.status in (404, 410):
        return "Termin nicht gefunden – id per list_events nachschlagen."
    return f"Google-Kalender-Fehler {e.resp.status}: {e.reason}"


def _confirm(ev: dict) -> str:
    _, line = _format(WRITABLE, ev)
    return line


FOR_KEY = "hans_for"  # in extendedProperties.private: für wen der Termin ist (kommagetrennte Namen)


def _persons(ev: dict) -> list[str]:
    raw = ev.get("extendedProperties", {}).get("private", {}).get(FOR_KEY, "")
    return [p for p in raw.split(",") if p]


def _notify(persons: list[str], headline: str, ev: dict, config: RunnableConfig | None) -> str:
    """Betroffene Familienmitglieder per WhatsApp informieren – außer wer den Auftrag gerade gibt."""
    from agentic_hans.tools import messages

    sender = ((config or {}).get("configurable") or {}).get("sender_name")
    phones = {n.lower(): n for n in FAMILY_PHONES}
    notes = []
    for person in persons:
        name = phones.get(person.lower())
        if name is None:
            notes.append(f"{person} hat keine Nummer – nicht benachrichtigt")
        elif name != sender:
            text = f"{headline}\n{_format(WRITABLE, ev)[1].split(': ', 1)[1].split(' [id:')[0]}"
            err = messages.notify_from_thread(name, text, sender)
            notes.append(err or f"{name} benachrichtigt")
    return f" ({'; '.join(notes)})" if notes else ""


def create_event(
    title: str, start: str, end: str | None = None, location: str | None = None, description: str | None = None,
    for_persons: list[str] | None = None, config: RunnableConfig = None,
) -> str:
    """Legt einen Termin im eigenen Kalender von Hans an.

    Args:
        title: Titel, z. B. "Zahnarzt Max".
        start: "YYYY-MM-DDTHH:MM" für einen Termin mit Uhrzeit, "YYYY-MM-DD" für ganztägig.
        end: Ende im selben Format. Leer = 1 Stunde bzw. ein Tag. Bei ganztägig der letzte Tag (inklusive).
        location: Optionaler Ort.
        description: Optionale Notiz zum Termin.
        for_persons: Für wen der Termin ist, z. B. ["Anna"] oder ["Max", "Anna"]. Immer angeben, wenn der
            Termin jemanden betrifft. Betroffene mit Nummer werden automatisch per WhatsApp benachrichtigt –
            auch später bei Änderung oder Absage.
    """
    body = {"summary": title, "start": _when(start)}
    if for_persons:
        body["extendedProperties"] = {"private": {FOR_KEY: ",".join(p.strip() for p in for_persons if p.strip())}}
    body["end"] = _end(body["start"], end)
    if location:
        body["location"] = location
    if description:
        body["description"] = description
    try:
        ev = _service().events().insert(calendarId=_writable_id(), body=body).execute()
    except HttpError as e:
        return _api_error(e)
    log.info("Termin angelegt: %s", ev["id"])
    sender = ((config or {}).get("configurable") or {}).get("sender_name") or "Hans"
    return f"Angelegt: {_confirm(ev)}" + _notify(_persons(ev), f"📅 {sender} hat einen Termin für dich eingetragen:", ev, config)


def update_event(
    event_id: str, title: str | None = None, start: str | None = None, end: str | None = None,
    location: str | None = None, description: str | None = None, for_persons: list[str] | None = None,
    config: RunnableConfig = None,
) -> str:
    """Ändert einen Termin im Kalender von Hans. Die id steht bei list_events hinter jedem Hans-Termin.
    Betroffene (for_persons) werden automatisch über die Änderung informiert.

    Args:
        event_id: id des Termins.
        title: Optional neuer Titel.
        start: Optional neuer Beginn ("YYYY-MM-DDTHH:MM" oder "YYYY-MM-DD"). Ohne end bleibt die Dauer gleich.
        end: Optional neues Ende im selben Format (bei ganztägig der letzte Tag inklusive).
        location: Optional neuer Ort ("" = Ort entfernen).
        description: Optional neue Notiz ("" = Notiz entfernen).
        for_persons: Optional neue Liste, für wen der Termin ist (ersetzt die bisherige).
    """
    cal_id = _writable_id()
    events = _service().events()
    try:
        ev = events.get(calendarId=cal_id, eventId=event_id).execute()
        patch: dict = {}
        if title:
            patch["summary"] = title
        if start:
            patch["start"] = _when(start)
            if end is None:
                old_start, old_end = (
                    datetime.fromisoformat(ev[k].get("dateTime") or ev[k]["date"]) for k in ("start", "end")
                )
                same_kind = ("date" in patch["start"]) == ("date" in ev["start"])
                patch["end"] = _shift(patch["start"], old_end - old_start) if same_kind else _end(patch["start"], None)
        if end:
            patch["end"] = _end(patch.get("start", ev["start"]), end)
        if location is not None:
            patch["location"] = location
        if description is not None:
            patch["description"] = description
        before = set(_persons(ev))
        if for_persons is not None:
            patch["extendedProperties"] = {"private": {FOR_KEY: ",".join(p.strip() for p in for_persons if p.strip())}}
        if not patch:
            return "Nichts zu ändern angegeben."
        ev = events.patch(calendarId=cal_id, eventId=event_id, body=patch).execute()
    except HttpError as e:
        return _api_error(e)
    log.info("Termin geändert: %s", event_id)
    after = _persons(ev)
    changed = [p for p in after if p in before]
    added = [p for p in after if p not in before]
    note = _notify(changed, "📅 Termin geändert:", ev, config) if set(patch) - {"extendedProperties"} else ""
    note += _notify(added, "📅 Ein Termin betrifft jetzt auch dich:", ev, config)
    return f"Geändert: {_confirm(ev)}{note}"


def delete_event(event_id: str, config: RunnableConfig = None) -> str:
    """Löscht einen Termin aus dem Kalender von Hans. Nur nach ausdrücklicher Bestätigung aufrufen.
    Betroffene (for_persons) werden automatisch über die Absage informiert.

    Args:
        event_id: id des Termins (aus list_events).
    """
    events = _service().events()
    try:
        ev = events.get(calendarId=_writable_id(), eventId=event_id).execute()
        events.delete(calendarId=_writable_id(), eventId=event_id).execute()
    except HttpError as e:
        return _api_error(e)
    log.info("Termin gelöscht: %s", event_id)
    return f"Termin {event_id} gelöscht." + _notify(_persons(ev), "🗑️ Termin abgesagt:", ev, config)


def check_availability(start_date: str, end_date: str, calendar_names: list[str]) -> str:
    """Zeigt, wann die genannten Personen belegt sind – nur Zeiten, keine Inhalte.

    Args:
        start_date: Erster Tag im Format YYYY-MM-DD (inklusive).
        end_date: Letzter Tag im Format YYYY-MM-DD (inklusive).
        calendar_names: Kalender der Betroffenen, z. B. ["Max", "Anna"].
    """
    cals = calendars()
    wanted = {n.lower() for n in calendar_names}
    selected = [i for n, i in cals.items() if n.lower() in wanted]
    if not selected:
        return f"Unbekannter Kalender. Verfügbar: {', '.join(n for n in cals if n.lower() not in HIDDEN)}"
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    t_min = datetime.combine(first, time.min, TZ).isoformat()
    t_max = datetime.combine(last, time.max, TZ).isoformat()
    busy: dict[date, list[tuple[datetime, datetime]]] = {}
    all_day: set[date] = set()
    for cal_id in selected:
        for ev in _fetch(cal_id, t_min, t_max):
            if ev.get("transparency") == "transparent":  # als „frei“ markiert
                continue
            if "dateTime" in ev["start"]:
                b = datetime.fromisoformat(ev["start"]["dateTime"]).astimezone(TZ)
                e = datetime.fromisoformat(ev["end"]["dateTime"]).astimezone(TZ)
                # auf jeden berührten Tag verteilen – sonst gälten die Folgetage mehrtägiger Termine als frei
                d = b.date()
                while d <= e.date():
                    midnight = datetime.combine(d, time.min, TZ)
                    part = (max(b, midnight), min(e, midnight + timedelta(days=1)))
                    if part[1] - part[0] >= timedelta(days=1):
                        all_day.add(d)
                    elif part[0] < part[1] or b == e:
                        busy.setdefault(d, []).append(part)
                    d += timedelta(days=1)
            else:
                d, end = date.fromisoformat(ev["start"]["date"]), date.fromisoformat(ev["end"]["date"])
                while d < end:
                    all_day.add(d)
                    d += timedelta(days=1)
    lines, d = [], first
    while d <= last:
        label = f"{WEEKDAYS[d.weekday()]}, {d:%d.%m.}"
        if d in all_day:
            lines.append(f"{label}: ganztägig belegt")
        elif slots := sorted(busy.get(d, [])):
            merged: list[list[datetime]] = []
            for b, e in slots:
                if merged and b <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], e)
                else:
                    merged.append([b, e])
            lines.append(f"{label}: belegt " + ", ".join(
                f"{b:%H:%M}–{'24:00' if e.date() > d else f'{e:%H:%M}'}" for b, e in merged))
        else:
            lines.append(f"{label}: frei")
        d += timedelta(days=1)
    return "\n".join(lines)


# ausgeblendete Kalender im Tool-Docstring nennen, damit das Modell sie gezielt anfragen kann
list_events.__doc__ = list_events.__doc__.replace("{hidden}", ", ".join(sorted(HIDDEN)) or "keine")

TOOLS = [list_events, create_event, update_event, delete_event]
