"""Forschungsprotokoll: eine Zeile pro Interaktion für die Fallstudie „Agent im Alltag“.

data/research/turns.jsonl     eine Zeile pro Nachricht, Erinnerung oder Anruf
data/research/feedback.jsonl  Emoji-Reaktionen auf Hans' Nachrichten, /fb <text> (zur letzten Antwort), /tagebuch <text>

Pro Interaktion: Art der Eingabe, Modelle (inkl. Einsprung des Ausweichmodells), Tool-Aufrufe mit Dauer und
Fehlern, Kosten, Latenz, Prompt- und Code-Version. Inhalte (Text, Tool-Argumente, Antwort) nur mit
HANS_TRACE_CONTENT=true (Standard) – sie bleiben lokal in data/, das nicht im Repo landet.
"""

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from agentic_hans.config import DATA_DIR, TZ

log = logging.getLogger("hans.trace")

DIR = DATA_DIR / "research"
TURNS = DIR / "turns.jsonl"
FEEDBACK = DIR / "feedback.jsonl"
CONTENT = os.getenv("HANS_TRACE_CONTENT", "true").lower() in ("1", "true", "ja", "yes")
PROMPT_VERSION = "?"  # von graph.build gesetzt (Hash über alle Prompt-Dateien)

_lock = threading.Lock()


def _code_version() -> str:
    if v := os.getenv("HANS_CODE_VERSION"):  # im Container gibt es kein .git
        return v
    try:
        root = Path(__file__).resolve().parents[2]
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True,
                             text=True, timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src"], cwd=root, capture_output=True,
                               text=True, timeout=5).stdout.strip()
        return (sha or "?") + ("-dirty" if dirty else "")
    except Exception:
        return "?"


CODE_VERSION = _code_version()


def prompt_version(*texts: str) -> str:
    return hashlib.sha256("\n".join(texts).encode()).hexdigest()[:8]


@dataclass
class Turn:
    kind: str  # text | audio | image | pdf | reminder | call | report
    actor: str | None  # Familienmitglied (oder None, wenn Hans von sich aus handelt)
    chat: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    ts: str = field(default_factory=lambda: datetime.now(TZ).isoformat(timespec="seconds"))
    input: str | None = None
    output: str | None = None
    voice_reply: bool = False
    models: list[str] = field(default_factory=list)
    fallback: bool = False
    tools: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    usd: float = 0.0
    latency_s: float | None = None
    extra: dict = field(default_factory=dict)
    prompt_version: str = ""
    code_version: str = CODE_VERSION
    _t0: float = field(default_factory=time.monotonic, repr=False)
    _open_tools: dict = field(default_factory=dict, repr=False)


current: ContextVar[Turn | None] = ContextVar("hans_turn", default=None)


def start(kind: str, actor: str | None, chat: str | None = None, input: str | None = None) -> Turn:
    turn = Turn(kind, actor, chat, input=input if CONTENT else None, prompt_version=PROMPT_VERSION)
    current.set(turn)
    return turn


def note_model(model: str, usd: float | None) -> None:
    if turn := current.get():
        turn.models.append(model)
        turn.usd += usd or 0.0


def error(msg: str) -> None:
    if turn := current.get():
        turn.errors.append(msg[:300])


def finish(turn: Turn, output: str | None = None, **extra: Any) -> None:
    turn.latency_s = round(time.monotonic() - turn._t0, 2)
    turn.output = output if CONTENT else (None if output is None else f"<{len(output)} Zeichen>")
    turn.usd = round(turn.usd, 6)
    turn.extra.update(extra)
    row = {k: v for k, v in asdict(turn).items() if not k.startswith("_")}
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        with _lock, TURNS.open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning("Protokoll nicht geschrieben: %s", e)
    if current.get() is turn:
        current.set(None)


def last_turn_id(chat: str) -> str | None:
    if not TURNS.exists():
        return None
    for line in reversed(TURNS.read_text().splitlines()[-200:]):
        row = json.loads(line)
        if row.get("chat") == chat and row["kind"] not in ("call",):
            return row["id"]
    return None


def feedback(kind: str, actor: str | None, chat: str, text: str = "", turn: str | None = None) -> None:
    """kind: up | down | reaction | comment | diary"""
    row = {"ts": datetime.now(TZ).isoformat(timespec="seconds"), "kind": kind, "actor": actor, "chat": chat,
           "turn": turn or (last_turn_id(chat) if kind != "diary" else None), "text": text}
    DIR.mkdir(parents=True, exist_ok=True)
    with _lock, FEEDBACK.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class Callback(BaseCallbackHandler):
    """Hängt Tool-Aufrufe (Name, Argumente, Dauer, Fehler) an die laufende Interaktion."""

    def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kwargs) -> None:
        if turn := current.get():
            args = inputs if inputs is not None else input_str
            turn._open_tools[run_id] = {
                "name": (serialized or {}).get("name") or kwargs.get("name", "?"),
                "args": (args if CONTENT else None), "_t0": time.monotonic(),
            }

    def _close(self, run_id, ok: bool, detail: str) -> None:
        if (turn := current.get()) and (t := turn._open_tools.pop(run_id, None)):
            t["duration_s"] = round(time.monotonic() - t.pop("_t0"), 2)
            t["ok"] = ok
            if not ok:
                t["error"] = detail[:300]
            turn.tools.append(t)

    def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        text = str(getattr(output, "content", output))
        # Tools melden Probleme meist als Text statt als Ausnahme
        failed = text.startswith(("Fehler", "Keine Schreibrechte", "Google-Kalender-Fehler", "Anruf nicht möglich",
                                  "Anruf konnte nicht", "Error"))
        self._close(run_id, not failed, text)

    def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        self._close(run_id, False, f"{type(error).__name__}: {error}")
