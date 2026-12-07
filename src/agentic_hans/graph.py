"""Hans als LangGraph.

    START → preprocess → agent ⇄ tools
                           ↓
                          END

preprocess  macht aus der WhatsApp-Nachricht eine HumanMessage
            (Sprachnachricht → Transkript, Bild/PDF → Medienblock)
agent       ruft das LLM auf; will es ein Tool, geht es zu „tools“, sonst ist die Antwort fertig
tools       führt die Tool-Aufrufe aus (z. B. Kalender) und gibt die Ergebnisse an „agent“ zurück

Das Gedächtnis liefert der Checkpointer: Pro thread_id (= WhatsApp-Chat) wird der
State nach jedem Schritt gespeichert und beim nächsten Aufruf wieder geladen.

System-Prompt = hans.md + instructions.md jedes verfügbaren Tools (tools/<name>/) + Datum.

Graph als Diagramm ausgeben:  uv run python -m agentic_hans.graph
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, trim_messages
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from agentic_hans import llm, stt, tools as hans_tools
from agentic_hans.config import TZ, WEEKDAYS

log = logging.getLogger("hans.graph")

MAX_HISTORY_MESSAGES = 30
MIME_TYPES = {"audio": "audio/ogg", "image": "image/jpeg", "pdf": "application/pdf"}
HANS_MD = Path(__file__).with_name("hans.md")


class HansState(MessagesState):
    """messages (aus MessagesState) ist das Gedächtnis; der Rest ist die aktuelle Eingabe."""

    text: str | None
    media_path: str | None
    media_type: Literal["audio", "image", "pdf"] | None
    media_mime: str | None
    sender_name: str | None  # Familienmitglied, das gerade schreibt


def base_prompt(skills: list[hans_tools.Skill]) -> str:
    parts = [HANS_MD.read_text().strip()]
    parts += [s.instructions for s in skills if s.instructions]
    if not skills:
        parts.append("Aktuell stehen dir keine Tools zur Verfügung.")
    return "\n\n".join(parts)


def _with_date(prompt: str, sender: str | None = None) -> str:
    now = datetime.now(TZ)
    who = f"\n\nDu schreibst gerade mit {sender}. „Ich“, „mich“, „mein“ meint {sender}." if sender else ""
    return f"{prompt}{who}\n\nJetzt ist {WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y %H:%M} Uhr (Europe/Berlin)."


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


def build(checkpointer=None):
    skills = hans_tools.load()
    tools = [t for s in skills for t in s.tools]
    prompt = base_prompt(skills)
    model = llm.chat_model(tools)

    async def agent(state: HansState) -> dict:
        # nur die letzten Nachrichten mitschicken – hält Kosten und Kontext klein
        history = trim_messages(
            state["messages"], max_tokens=MAX_HISTORY_MESSAGES, token_counter=len,
            strategy="last", start_on="human",
        )
        if model is None:
            return {"messages": [AIMessage("😵 Kein Sprachmodell konfiguriert – HANS_MODEL/API-Key prüfen.")]}
        try:
            reply = await model.ainvoke([SystemMessage(_with_date(prompt, state.get("sender_name"))), *history])
        except Exception as e:
            log.error("Alle Modelle fehlgeschlagen: %s: %s", type(e).__name__, str(e)[:200])
            return {"messages": [AIMessage("😵 Gerade ist kein Sprachmodell erreichbar (Guthaben/Überlastung?).")]}

        log.info("Antwort von %s", reply.response_metadata.get("model_name", "?"))
        for call in reply.tool_calls:
            log.info("Tool %s(%s)", call["name"], call["args"])
        return {"messages": [reply]}

    g = StateGraph(HansState)
    g.add_node("preprocess", preprocess)
    g.add_node("agent", agent)
    g.add_edge(START, "preprocess")
    g.add_edge("preprocess", "agent")
    if tools:
        g.add_node("tools", ToolNode(tools))
        g.add_conditional_edges("agent", tools_condition)  # Tool-Aufruf? → "tools", sonst → END
        g.add_edge("tools", "agent")
    else:
        g.add_edge("agent", END)
    return g.compile(checkpointer=checkpointer)


if __name__ == "__main__":
    print(build().get_graph().draw_mermaid())
