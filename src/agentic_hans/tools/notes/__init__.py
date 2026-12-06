"""Notizbuch für Hans: eine Markdown-Datei pro Notiz in data/notes/.

Format (Obsidian-kompatibel):
    ---
    title: Mützen
    tags: [Ort, Winter]
    created: 2026-12-06 13:45
    updated: 2026-12-06 13:45
    ---
    Liegen im Keller, Kiste oben links.

Die Notiz-ID ist der Dateiname ohne .md. Gelöschte Notizen landen in data/notes/.papierkorb/.
Testen:  uv run python -m agentic_hans.tools.notes [suchbegriff]
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from agentic_hans import semantic
from agentic_hans.config import DATA_DIR, TZ

log = logging.getLogger("hans.notes")

NAME = "Notizen"
NOTES_DIR = DATA_DIR / "notes"
TRASH_DIR = NOTES_DIR / ".papierkorb"
MAX_RESULTS = 10
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


@dataclass
class Note:
    id: str
    title: str
    text: str
    tags: list[str] = field(default_factory=list)
    created: str = ""
    updated: str = ""

    def render(self) -> str:
        tags = f" [{', '.join(self.tags)}]" if self.tags else ""
        return f"### {self.title}{tags} (id: {self.id}, geändert {self.updated})\n{self.text}"


def available() -> bool:
    return True


def _now() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M")


def _slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower().translate(UMLAUTS)).strip("-")
    return slug[:60] or "notiz"


def _clean_tags(tags: list[str] | None) -> list[str]:
    return [t.strip().lstrip("#") for t in tags or [] if t.strip().lstrip("#")]


def _read(note_id: str) -> Note | None:
    path = NOTES_DIR / f"{note_id}.md"
    if not path.is_file():
        return None
    raw = path.read_text()
    meta: dict[str, str] = {}
    body = raw
    if raw.startswith("---\n") and "\n---\n" in raw[4:]:
        head, body = raw[4:].split("\n---\n", 1)
        for line in head.splitlines():
            key, _, value = line.partition(":")
            meta[key.strip()] = value.strip()
    tags = [t.strip() for t in meta.get("tags", "").strip("[]").split(",") if t.strip()]
    return Note(note_id, meta.get("title", note_id), body.strip(), tags, meta.get("created", ""),
                meta.get("updated", ""))


def _write(note: Note) -> None:
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    (NOTES_DIR / f"{note.id}.md").write_text(
        f"---\ntitle: {note.title}\ntags: [{', '.join(note.tags)}]\n"
        f"created: {note.created}\nupdated: {note.updated}\n---\n{note.text.strip()}\n"
    )


def _all() -> list[Note]:
    if not NOTES_DIR.is_dir():
        return []
    return [n for p in sorted(NOTES_DIR.glob("*.md")) if (n := _read(p.stem))]


def add_note(title: str, text: str, tags: list[str] | None = None) -> str:
    """Legt eine neue Notiz an (z. B. wo etwas liegt, ein Rezept, eine Info zum Merken).

    Args:
        title: Kurzer, aussagekräftiger Titel, z. B. "Mützen" oder "Pizza mit Lachs".
        text: Vollständiger Inhalt der Notiz. Bei Rezepten Zutaten mit Mengen und alle Schritte.
        tags: Optionale Schlagwörter, z. B. ["Rezept"] oder ["Ort", "Winter"].
    """
    base = _slug(title)
    note_id, n = base, 2
    while (NOTES_DIR / f"{note_id}.md").exists():
        note_id, n = f"{base}-{n}", n + 1
    now = _now()
    _write(Note(note_id, title.strip(), text, _clean_tags(tags), now, now))
    log.info("Notiz angelegt: %s", note_id)
    return f"Notiz gespeichert (id: {note_id})."


def search_notes(query: str | None = None, tag: str | None = None) -> str:
    """Sucht Notizen nach Inhalt und/oder Schlagwort und gibt die passenden vollständig zurück.

    Args:
        query: Wonach gesucht wird, sinngemäß, z. B. "Wintersachen" oder "Lachs". Findet auch inhaltlich
            ähnliche Notizen. Leer = alle Notizen (nur Titel), z. B. für „was hab ich mir notiert?“.
        tag: Optional nur Notizen mit diesem Schlagwort, z. B. "Rezept".
    """
    notes = _all()
    if tag:
        notes = [n for n in notes if tag.lower().lstrip("#") in (t.lower() for t in n.tags)]
    if not notes:
        return "Keine Notizen vorhanden." if not tag else f"Keine Notizen mit Schlagwort {tag!r}."
    if not query:
        return "\n".join(f"• {n.title} [{', '.join(n.tags)}] (id: {n.id})" for n in notes)

    needle = query.lower()
    exact = {n.id for n in notes if needle in f"{n.title} {' '.join(n.tags)} {n.text}".lower()}
    entries = {f"{n.id}: {n.title} [{', '.join(n.tags)}] – {n.text[:200]}".replace("\n", " "): n.id for n in notes}
    try:
        similar = {entries[e] for e in semantic.select(query, list(entries), what="Notizen")}
    except Exception as e:
        log.warning("Semantische Suche fehlgeschlagen, nur exakte Treffer: %s", str(e)[:200])
        similar = set()
    log.info("Notizsuche %r: %d exakt, %d semantisch", query, len(exact), len(similar))
    hits = [n for n in notes if n.id in exact | similar]
    if not hits:
        return f"Keine Notiz zu {query!r} gefunden."
    more = f"\n\n(+{len(hits) - MAX_RESULTS} weitere Treffer)" if len(hits) > MAX_RESULTS else ""
    return "\n\n".join(n.render() for n in hits[:MAX_RESULTS]) + more


def update_note(
    note_id: str, text: str | None = None, append: bool = False, title: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Ändert eine bestehende Notiz. Die id liefert search_notes.

    Args:
        note_id: ID der Notiz.
        text: Neuer Inhalt. Ersetzt den bisherigen Text, außer append ist true.
        append: true = text unten an die Notiz anhängen statt zu ersetzen.
        title: Optional neuer Titel.
        tags: Optional neue Schlagwörter (ersetzen die bisherigen).
    """
    note = _read(note_id)
    if note is None:
        return f"Keine Notiz mit id {note_id!r}."
    if text is not None:
        note.text = f"{note.text}\n\n{text}" if append else text
    if title:
        note.title = title.strip()
    if tags is not None:
        note.tags = _clean_tags(tags)
    note.updated = _now()
    _write(note)
    log.info("Notiz geändert: %s", note_id)
    return f"Notiz {note_id} aktualisiert."


def delete_note(note_id: str) -> str:
    """Löscht eine Notiz (verschiebt sie in den Papierkorb). Nur nach ausdrücklicher Bestätigung aufrufen.

    Args:
        note_id: ID der Notiz.
    """
    path = NOTES_DIR / f"{note_id}.md"
    if not path.is_file():
        return f"Keine Notiz mit id {note_id!r}."
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    path.rename(TRASH_DIR / f"{note_id}-{datetime.now(TZ):%Y%m%d%H%M%S}.md")
    log.info("Notiz gelöscht: %s", note_id)
    return f"Notiz {note_id} gelöscht."


TOOLS = [add_note, search_notes, update_note, delete_note]
