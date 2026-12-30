"""Wartung von data/: Gedächtnis aufräumen und Backups.

Gedächtnis (memory.sqlite3): Der Checkpointer speichert nach jedem Schritt den kompletten Verlauf. Gebraucht
wird nur der jeweils letzte Stand pro Chat – ältere Stände werden gelöscht und die Datei verkleinert.
Bestehende Chats werden einmalig wie neue kompaktiert (Fotos/PDFs → Platzhalter, siehe graph.compact).

Backup: data/ ohne Medien-Cache und Gesprächsaufnahmen → HANS_BACKUP_DIR (Standard ~/hans-backups), die letzten 14 bleiben.
SQLite-Dateien werden über die Backup-API kopiert, damit sie auch bei laufendem Hans konsistent sind.

Von Hand:  uv run python -m agentic_hans.maintenance [backup|prune]
"""

import asyncio
import logging
import os
import sqlite3
import sys
import tarfile
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path

from agentic_hans.config import DATA_DIR, TZ

log = logging.getLogger("hans.maintenance")

MEMORY_DB = DATA_DIR / "memory.sqlite3"
BACKUP_DIR = Path(os.getenv("HANS_BACKUP_DIR", str(Path.home() / "hans-backups")))
KEEP_BACKUPS = 14
KEEP_CHECKPOINTS = 3  # pro Chat
NIGHTLY_AT = time(3, 30)
SKIP = {"media"}  # empfangene Medien sind nur Zwischenablage


def prune_checkpoints(db_path: Path = MEMORY_DB) -> tuple[float, float]:
    """Alte Checkpoints löschen und Datei verkleinern. Gibt (MB vorher, MB nachher) zurück."""
    if not db_path.exists():
        return 0.0, 0.0
    before = db_path.stat().st_size / 1e6
    db = sqlite3.connect(db_path, timeout=30)
    try:
        # checkpoint_id ist eine zeitlich sortierbare UUID → die neuesten sind die größten
        db.execute(f"""
            DELETE FROM checkpoints WHERE rowid IN (
              SELECT rowid FROM (
                SELECT rowid, ROW_NUMBER() OVER (
                  PARTITION BY thread_id, checkpoint_ns ORDER BY checkpoint_id DESC) AS n
                FROM checkpoints) WHERE n > {KEEP_CHECKPOINTS})""")
        db.execute("""
            DELETE FROM writes WHERE NOT EXISTS (
              SELECT 1 FROM checkpoints c WHERE c.thread_id = writes.thread_id
                AND c.checkpoint_ns = writes.checkpoint_ns AND c.checkpoint_id = writes.checkpoint_id)""")
        db.commit()
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # im WAL-Modus landet VACUUM erst im -wal
    finally:
        db.close()
    after = db_path.stat().st_size / 1e6
    log.info("Gedächtnis aufgeräumt: %.1f MB → %.1f MB", before, after)
    return before, after


async def compact_threads(agent, db_path: Path = MEMORY_DB) -> int:
    """Bestehende Chats einmal durch graph.compact schicken (Medien raus, alte Nachrichten weg)."""
    from agentic_hans.graph import compact

    if not db_path.exists():
        return 0
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        threads = [r[0] for r in db.execute("SELECT DISTINCT thread_id FROM checkpoints")]
    finally:
        db.close()
    changed = 0
    for thread_id in threads:
        cfg = {"configurable": {"thread_id": thread_id}}
        state = await agent.aget_state(cfg)
        if state.values.get("messages") and (update := compact(state.values)):
            await agent.aupdate_state(cfg, update, as_node="compact")
            changed += 1
    return changed


def backup(data_dir: Path = DATA_DIR, target: Path = BACKUP_DIR) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(0o700)  # enthält WhatsApp-Sitzung und private Daten
    out = target / f"hans-{datetime.now(TZ):%Y%m%d-%H%M}.tar.gz"
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(out, "w:gz") as tar:
        for path in sorted(data_dir.iterdir()):
            if path.name in SKIP or path.name.endswith(("-wal", "-shm")):
                continue
            if path.suffix == ".sqlite3":
                copy = Path(tmp) / path.name
                src, dst = sqlite3.connect(path, timeout=30), sqlite3.connect(copy)
                try:
                    src.backup(dst)
                finally:
                    src.close()
                    dst.close()
                tar.add(copy, arcname=path.name)
            else:
                # Gesprächsaufnahmen sind groß und lägen sonst in jedem der aufbewahrten Backups
                tar.add(path, arcname=path.name, filter=lambda ti: None if ti.name.endswith(".flac") else ti)
    out.chmod(0o600)
    for old in sorted(target.glob("hans-*.tar.gz"))[:-KEEP_BACKUPS]:
        old.unlink()
    log.info("Backup: %s (%.1f MB)", out, out.stat().st_size / 1e6)
    return out


async def run(agent) -> None:
    """Beim Start einmal aufräumen, danach jede Nacht um 3:30 aufräumen + Backup."""
    try:
        if n := await compact_threads(agent):
            log.info("%d Chats kompaktiert", n)
        await asyncio.to_thread(prune_checkpoints)
    except Exception:
        log.exception("Aufräumen beim Start fehlgeschlagen")
    while True:
        now = datetime.now(TZ)
        nxt = datetime.combine(now.date(), NIGHTLY_AT, TZ)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        for job in (prune_checkpoints, backup):
            try:
                await asyncio.to_thread(job)
            except Exception:
                log.exception("Nächtliche Wartung (%s) fehlgeschlagen", job.__name__)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "backup"
    print(backup() if cmd == "backup" else prune_checkpoints())
