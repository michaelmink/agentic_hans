"""Hans als LangGraph.

    START → preprocess → agent ⇄ tools
                           ↓
                          END

preprocess  macht aus der WhatsApp-Nachricht eine HumanMessage
            (Sprachnachricht → Transkript, Bild/PDF → Medienblock)
agent       ruft das LLM auf; will es ein Tool, geht es zu „tools“, sonst ist die Antwort fertig
tools       führt die Tool-Aufrufe aus (z. B. Kalender) und gibt die Ergebnisse an „agent“ zurück
compact     nach der fertigen Antwort: Fotos/PDFs im Gedächtnis durch einen Platzhalter ersetzen und nur die
            letzten MAX_STORED_MESSAGES Nachrichten behalten – sonst wächst die Datenbank mit jedem Bild

Das Gedächtnis liefert der Checkpointer: Pro thread_id (= WhatsApp-Chat) wird der
State nach jedem Schritt gespeichert und beim nächsten Aufruf wieder geladen.

System-Prompt = hans.md + instructions.md jedes verfügbaren Tools (tools/<name>/) + Datum.

Graph als Diagramm ausgeben:  uv run python -m agentic_hans.graph
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage, trim_messages
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from agentic_hans import llm, stt, tools as hans_tools, trace
from agentic_hans.config import TZ, WEEKDAYS, persona

log = logging.getLogger("hans.graph")

MAX_HISTORY_MESSAGES = 30
MAX_STORED_MESSAGES = 200
MEDIA_NAMES = {"image": "Foto", "file": "Dokument"}
MIME_TYPES = {"audio": "audio/ogg", "image": "image/jpeg", "pdf": "application/pdf"}


class HansState(MessagesState):
    """messages (aus MessagesState) ist das Gedächtnis; der Rest ist die aktuelle Eingabe."""

    text: str | None
    media_path: str | None
    media_type: Literal["audio", "image", "pdf"] | None
    media_mime: str | None
    sender_name: str | None  # Familienmitglied, das gerade schreibt


def base_prompt(skills: list[hans_tools.Skill]) -> str:
    parts = [persona()]
    parts += [s.instructions for s in skills if s.instructions]
    if not skills:
        parts.append("Aktuell stehen dir keine Tools zur Verfügung.")
    return "\n\n".join(parts)


def _situation(sender: str | None = None) -> str:
    now = datetime.now(TZ)
    who = f"Du schreibst gerade mit {sender}. „Ich“, „mich“, „mein“ meint {sender}.\n\n" if sender else ""
    return f"{who}Jetzt ist {WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y %H:%M} Uhr (Europe/Berlin)."


def system_message(prompt: str, sender: str | None = None) -> SystemMessage:
    """Fester Prompt als eigener Block mit Cache-Marke (Claude: Prompt-Caching, ~90 % günstiger, schneller),
    Uhrzeit und Absender dahinter – sonst würde die minütlich neue Uhrzeit den Cache jedes Mal ungültig machen."""
    return SystemMessage([
        {"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": _situation(sender)},
    ])


async def preprocess(state: HansState) -> dict:
    text, kind, path = state.get("text"), state.get("media_type"), state.get("media_path")
    mime = state.get("media_mime") or (MIME_TYPES[kind] if kind else None)
    content: list = []

    if kind == "audio":
        # nur das Transkript landet im Gedächtnis, nicht die Audiodatei
        transcript = await stt.transcribe(Path(path), mime)
        log.info("Transkript: %s", transcript)
        text = f"(Sprachnachricht) {transcript}"
    elif kind:
        content.append(llm.media_block(Path(path).read_bytes(), mime))

    content.append({"type": "text", "text": text or "Bitte verarbeite den Anhang."})
    return {"messages": [HumanMessage(content=content)]}


def compact(state: HansState) -> dict:
    """Medien aus dem Gedächtnis entfernen (Inhalt steht in Hans' Antwort) und alte Nachrichten verwerfen."""
    updates: list = []
    msgs = state["messages"]
    for m in msgs:
        if isinstance(m, HumanMessage) and isinstance(m.content, list):
            blocks = [b for b in m.content if isinstance(b, dict) and b.get("type") in MEDIA_NAMES]
            if blocks:
                texts = [b["text"] for b in m.content if isinstance(b, dict) and b.get("type") == "text"]
                kinds = ", ".join(MEDIA_NAMES[b["type"]] for b in blocks)
                # gleiche id → add_messages ersetzt die Nachricht statt sie anzuhängen
                updates.append(HumanMessage(f"[{kinds} geschickt – Inhalt siehe meine Antwort] " + " ".join(texts),
                                            id=m.id))
    if len(msgs) > MAX_STORED_MESSAGES:
        cut = len(msgs) - MAX_STORED_MESSAGES
        # nicht mitten in einem Tool-Aufruf abschneiden: erst ab der nächsten Nachricht des Nutzers
        while cut < len(msgs) and not isinstance(msgs[cut], HumanMessage):
            cut += 1
        updates += [RemoveMessage(id=m.id) for m in msgs[:cut]]
    return {"messages": updates} if updates else {}


REASONING_BLOCKS = {"thinking", "redacted_thinking", "reasoning"}


def _without_old_reasoning(history: list) -> list:
    """Denkschritte früherer Runden weglassen. Claude signiert sie passend zum damaligen Verlauf; ist der
    vorne abgeschnitten, lehnt die API die ganze Anfrage ab. Nur die laufende Runde (ab der letzten
    Nutzer-Nachricht) behält sie – dort braucht Claude sie für Tool-Aufrufe."""
    last_human = max((i for i, m in enumerate(history) if isinstance(m, HumanMessage)), default=-1)
    out = []
    for i, m in enumerate(history):
        if i < last_human and isinstance(m, AIMessage) and isinstance(m.content, list):
            content = [b for b in m.content if not (isinstance(b, dict) and b.get("type") in REASONING_BLOCKS)]
            m = m.model_copy(update={"content": content or ""})
        out.append(m)
    return out


def _after_agent(state: HansState) -> str:
    return "tools" if tools_condition(state) == "tools" else "compact"


def build(checkpointer=None):
    skills = hans_tools.load()
    tools = [t for s in skills for t in s.tools]
    prompt = base_prompt(skills)
    trace.PROMPT_VERSION = trace.prompt_version(prompt)
    primary = llm.model_specs()[0].partition(":")[2] if llm.model_specs() else ""
    model = llm.chat_model(tools)

    async def agent(state: HansState) -> dict:
        # nur die letzten Nachrichten mitschicken – hält Kosten und Kontext klein
        msgs = state["messages"]
        # Fenster an der letzten Nutzer-Nachricht ausrichten, die laufende Runde (Tool-Aufrufe) komplett
        # dahinter: so bleibt der Anfang innerhalb einer Runde gleich, sonst passen Claudes Signaturen nicht
        last_human = max((i for i, m in enumerate(msgs) if isinstance(m, HumanMessage)), default=len(msgs) - 1)
        history = trim_messages(
            msgs[: last_human + 1], max_tokens=MAX_HISTORY_MESSAGES, token_counter=len,
            strategy="last", start_on="human",
        ) + msgs[last_human + 1:]
        if model is None:
            return {"messages": [AIMessage("😵 Kein Sprachmodell konfiguriert – HANS_MODEL/API-Key prüfen.")]}
        try:
            reply = await model.ainvoke(
                [system_message(prompt, state.get("sender_name")), *_without_old_reasoning(history)]
            )
        except Exception as e:
            log.error("Alle Modelle fehlgeschlagen: %s: %s", type(e).__name__, str(e)[:200])
            trace.error(f"Alle Modelle fehlgeschlagen: {type(e).__name__}: {e}")
            return {"messages": [AIMessage("😵 Gerade ist kein Sprachmodell erreichbar (Guthaben/Überlastung?).")]}

        model_name = reply.response_metadata.get("model_name") or ""
        log.info("Antwort von %s", model_name or "?")
        if (turn := trace.current.get()) and primary and model_name and not model_name.startswith(primary):
            turn.fallback = True
        for call in reply.tool_calls:
            log.info("Tool %s(%s)", call["name"], call["args"])
        return {"messages": [reply]}

    g = StateGraph(HansState)
    g.add_node("preprocess", preprocess)
    g.add_node("agent", agent)
    g.add_edge(START, "preprocess")
    g.add_edge("preprocess", "agent")
    g.add_node("compact", compact)
    g.add_edge("compact", END)
    if tools:
        g.add_node("tools", ToolNode(tools))
        g.add_conditional_edges("agent", _after_agent, ["tools", "compact"])  # Tool-Aufruf? → "tools"
        g.add_edge("tools", "agent")
    else:
        g.add_edge("agent", "compact")
    return g.compile(checkpointer=checkpointer)


if __name__ == "__main__":
    print(build().get_graph().draw_mermaid())
