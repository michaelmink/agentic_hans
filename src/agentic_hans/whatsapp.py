"""Hans – WhatsApp-Gateway.

Empfängt Text, Sprachnachrichten, Bilder und PDFs über neonize (WhatsApp Web,
Hans als verknüpftes Gerät), speichert Medien und übergibt sie an den
LangGraph-Agenten in graph.py. Gedächtnis pro Chat in data/memory.sqlite3,
„/neu“ im Chat löscht es. Auf Sprachnachrichten antwortet Hans per Sprachnachricht
(HANS_VOICE_REPLY, siehe tts.py).

Start:  uv run agentic-hans
Beim ersten Start erscheint ein QR-Code im Terminal → auf Hans' Handy unter
WhatsApp → Verknüpfte Geräte → Gerät hinzufügen scannen.
"""

import asyncio
import logging
import os
import random
import time
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.errors import GraphRecursionError
from neonize.aioze.client import NewAClient
from neonize.aioze.events import ConnectedEv, MessageEv, PairStatusEv
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import AudioMessage
from neonize.utils.enum import ChatPresence, ChatPresenceMedia, MediaType
from neonize.utils.jid import build_jid

from agentic_hans import graph as hans_graph, maintenance, trace, tts
from agentic_hans.config import DATA_DIR, FAMILY_PHONES, family_member
from agentic_hans.tools import calls, messages as family_messages, reminders

MEDIA_DIR = DATA_DIR / "media"
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

# Telefonnummern (ohne +) oder LIDs, kommagetrennt. Leer = Hans antwortet niemandem.
ALLOWLIST = {
    n.strip().lstrip("+").removeprefix("00")
    for n in os.getenv("HANS_ALLOWLIST", "").split(",")
    if n.strip()
}
MAX_SENDS_PER_MINUTE = int(os.getenv("HANS_MAX_SENDS_PER_MINUTE", "5"))
MIME_TYPES = hans_graph.MIME_TYPES
RESET_COMMANDS = {"/neu", "/reset"}
# Reaktionen auf Hans' Nachrichten → Feedback im Forschungsprotokoll
REACTION_FEEDBACK = {"👍": "up", "👎": "down"}
NO_REPLY = {"", "-", "–", "—"}
STICKERS = ("stickerMessage", "lottieStickerMessage")
# mirror = auf Sprachnachrichten per Sprache antworten, always = immer, off = nie
VOICE_REPLY = os.getenv("HANS_VOICE_REPLY", "mirror")
# längere Antworten (Listen, Termine) zusätzlich als Text, damit man Details nachlesen kann
VOICE_ALSO_TEXT_FROM = int(os.getenv("HANS_VOICE_ALSO_TEXT_FROM", "300"))

log = logging.getLogger("hans")
client = NewAClient(str(DATA_DIR / "whatsapp.sqlite3"))
agent = None  # wird in main() mit Checkpointer gebaut
memory: AsyncSqliteSaver | None = None
chats: dict[str, object] = {}  # chat_id → JID, damit Hans auch von sich aus schreiben kann (z. B. Anrufberichte)
recent: OrderedDict[str, tuple[str, str | None]] = OrderedDict()  # Nachrichten-ID → (Text, Turn-ID), für Reaktionen
family_chats: dict[str, str] = {}  # Name → chat_id (WhatsApp liefert teils LIDs statt Nummern)


@dataclass
class Incoming:
    chat_id: str  # = LangGraph thread_id → eigenes Gedächtnis pro Chat
    sender: str
    text: str | None
    sender_name: str | None = None  # Familienmitglied laut HANS_FAMILY_PHONES
    media_path: Path | None = None
    media_type: str | None = None  # "audio" | "image" | "pdf"
    media_mime: str | None = None
    message_id: str | None = None
    reaction: str | None = None  # Emoji, wenn die Nachricht eine Reaktion ist
    reaction_on_hans: bool = False
    reaction_turn: str | None = None  # Turn der Hans-Nachricht, auf die reagiert wurde
    ignore: bool = False


# --- Sendebremse: schützt vor Endlosschleifen und damit vor einem Bann ---
_sent: dict[str, deque[float]] = defaultdict(deque)


def allowed_to_send(chat_id: str) -> bool:
    now, q = time.monotonic(), _sent[chat_id]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= MAX_SENDS_PER_MINUTE:
        return False
    q.append(now)
    return True


# --- Eingang ---
def is_allowed(ev: MessageEv) -> bool:
    src = ev.Info.MessageSource
    # WhatsApp liefert den Absender teils als LID, teils als Telefonnummer – beides prüfen.
    return bool({src.Sender.User, src.SenderAlt.User} & ALLOWLIST)


WRAPPERS = ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "documentWithCaptionMessage")


def remember(message_id: str | None, text: str, turn_id: str | None = None) -> None:
    if not message_id:
        return
    recent[message_id] = (text, turn_id)
    while len(recent) > 500:
        recent.popitem(last=False)


def emoji_only(text: str) -> bool:
    t = text.strip()
    return 0 < len(t) <= 12 and not any(ch.isalnum() for ch in t)


def unwrap(msg):
    """Packt selbstlöschende, einmal-ansehbare und PDF-mit-Bildunterschrift-Nachrichten aus."""
    for _ in range(3):
        wrapper = next((w for w in WRAPPERS if msg.HasField(w)), None)
        if not wrapper:
            break
        msg = getattr(msg, wrapper).message
    return msg


async def parse(c: NewAClient, ev: MessageEv) -> Incoming:
    src, msg = ev.Info.MessageSource, unwrap(ev.Message)
    log.info("Typ: %s", ", ".join(f.name for f, _ in msg.ListFields()) or "leer")
    inc = Incoming(
        chat_id=src.Chat.User,
        sender=src.Sender.User,
        text=msg.conversation or msg.extendedTextMessage.text or None,
        sender_name=family_member(src.Sender.User, src.SenderAlt.User),
        message_id=ev.Info.ID,
    )
    if inc.text:
        remember(ev.Info.ID, inc.text)

    if msg.HasField("reactionMessage"):
        r = msg.reactionMessage
        if not r.text:  # Reaktion wurde entfernt
            inc.ignore = True
            return inc
        target, turn_id = recent.get(r.key.ID, (None, None))
        inc.reaction, inc.reaction_turn = r.text, turn_id
        inc.reaction_on_hans = turn_id is not None or (target is not None and not r.key.fromMe)
        whose = "deine" if inc.reaction_on_hans else "eine"
        quoted = f": „{target[:300]}“" if target else " (Inhalt nicht mehr bekannt)"
        inc.text = f"(Reaktion {r.text} auf {whose} Nachricht{quoted})"
        return inc
    if any(msg.HasField(f) for f in STICKERS):
        inc.text = "(Sticker)"
        return inc

    if msg.HasField("audioMessage"):
        media, inc.media_type, ext = msg.audioMessage, "audio", ".ogg"
    elif msg.HasField("imageMessage"):
        media, inc.media_type, ext = msg.imageMessage, "image", ".jpg"
        inc.text = msg.imageMessage.caption or inc.text
    elif msg.HasField("documentMessage") and msg.documentMessage.mimetype == "application/pdf":
        media, inc.media_type, ext = msg.documentMessage, "pdf", ".pdf"
        inc.text = msg.documentMessage.caption or inc.text
    else:
        return inc

    # "audio/ogg; codecs=opus" → "audio/ogg"
    inc.media_mime = media.mimetype.split(";")[0].strip() or MIME_TYPES[inc.media_type]
    inc.media_path = MEDIA_DIR / f"{ev.Info.ID}{ext}"
    inc.media_path.write_bytes(await c.download_any(msg))
    log.info("%s gespeichert: %s (%d KB)", inc.media_type, inc.media_path, inc.media_path.stat().st_size // 1024)
    return inc


# --- Verarbeitung: LangGraph ---
async def handle(inc: Incoming) -> str:
    if (inc.text or "").strip().lower() in RESET_COMMANDS:
        await memory.adelete_thread(inc.chat_id)
        return "🧹 Gedächtnis gelöscht – wir fangen neu an."

    state = {
        "text": inc.text,
        "media_path": str(inc.media_path) if inc.media_path else None,
        "media_type": inc.media_type,
        "media_mime": inc.media_mime,
        "sender_name": inc.sender_name,
    }
    # recursion_limit begrenzt die agent⇄tools-Runden
    config = {"configurable": {"thread_id": inc.chat_id, "sender_name": inc.sender_name}, "recursion_limit": 12,
              "callbacks": [trace.Callback()]}
    try:
        # nur den Endstand speichern, nicht jeden agent⇄tools-Zwischenschritt
        result = await agent.ainvoke(state, config, durability="exit")
    except GraphRecursionError:
        return "😵 Ich habe mich verheddert – bitte formuliere die Frage nochmal anders."
    answer = result["messages"][-1].text
    if answer is None or (not answer.strip() and not (inc.reaction or emoji_only(inc.text or ""))):
        return "🤷 Dazu fällt mir nichts ein."
    return answer


# --- Ausgang ---
async def _presence(c: NewAClient, ev: MessageEv, media: ChatPresenceMedia) -> None:
    # kurz "schreibt…"/"nimmt auf…" anzeigen, wirkt natürlicher als Sofortantworten
    await c.send_chat_presence(ev.Info.MessageSource.Chat, ChatPresence.CHAT_PRESENCE_COMPOSING, media)
    await asyncio.sleep(random.uniform(1.0, 2.5))


async def send_reply(c: NewAClient, ev: MessageEv, text: str) -> None:
    if not allowed_to_send(ev.Info.MessageSource.Chat.User):
        log.warning("Sendebremse aktiv für %s – Antwort verworfen", ev.Info.MessageSource.Chat.User)
        return
    await _presence(c, ev, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT)
    resp = await c.reply_message(text, ev)
    turn = trace.current.get()
    remember(getattr(resp, "ID", None), text, turn.id if turn else None)


async def send_reaction(c: NewAClient, ev: MessageEv, emoji: str) -> None:
    """Mit einem Emoji auf die Nachricht des Nutzers reagieren (statt Text)."""
    src = ev.Info.MessageSource
    await asyncio.sleep(random.uniform(0.5, 1.5))
    await c.send_message(src.Chat, await c.build_reaction(src.Chat, src.Sender, ev.Info.ID, emoji.strip()))


async def send_voice_reply(c: NewAClient, ev: MessageEv, text: str) -> None:
    """Antwort als Sprachnachricht; lange Antworten zusätzlich als Text, bei TTS-Fehler nur Text."""
    try:
        voice = await tts.synthesize(text)
    except Exception as e:
        log.warning("Sprachausgabe fehlgeschlagen, antworte per Text: %s: %s", type(e).__name__, str(e)[:200])
        await send_reply(c, ev, text)
        return
    if not allowed_to_send(ev.Info.MessageSource.Chat.User):
        log.warning("Sendebremse aktiv für %s – Antwort verworfen", ev.Info.MessageSource.Chat.User)
        return
    await _presence(c, ev, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_AUDIO)
    upload = await c.upload(voice.ogg, MediaType.MediaAudio)
    await c.reply_message(
        AudioMessage(
            URL=upload.url, directPath=upload.DirectPath, mediaKey=upload.MediaKey,
            fileEncSHA256=upload.FileEncSHA256, fileSHA256=upload.FileSHA256, fileLength=upload.FileLength,
            # genau dieser MIME-Typ + PTT, sonst zeigt WhatsApp eine Audiodatei statt einer Sprachnachricht
            mimetype="audio/ogg; codecs=opus", PTT=True, seconds=voice.seconds, waveform=voice.waveform,
        ),
        ev,
    )
    log.info("Sprachnachricht gesendet (%d s)", voice.seconds)
    if len(text) >= VOICE_ALSO_TEXT_FROM:
        await send_reply(c, ev, text)


def wants_voice(inc: Incoming) -> bool:
    if (inc.text or "").strip().lower() in RESET_COMMANDS:
        return False
    return VOICE_REPLY == "always" or (VOICE_REPLY == "mirror" and inc.media_type == "audio")


# --- Events ---
@client.event(ConnectedEv)
async def on_connected(_: NewAClient, __: ConnectedEv) -> None:
    log.info("✅ mit WhatsApp verbunden")
    if not ALLOWLIST:
        log.warning("HANS_ALLOWLIST ist leer – Hans antwortet niemandem, loggt aber Absender")


@client.event(PairStatusEv)
async def on_paired(_: NewAClient, ev: PairStatusEv) -> None:
    log.info("gekoppelt als %s", ev.ID.User)


@client.event(MessageEv)
async def on_message(c: NewAClient, ev: MessageEv) -> None:
    await process(c, ev)


async def process(c: NewAClient, ev: MessageEv) -> None:
    src = ev.Info.MessageSource
    if src.IsFromMe or src.Chat.Server == "broadcast":
        return

    log.info(
        "Nachricht von %s (alt: %s) in %s%s",
        src.Sender.User,
        src.SenderAlt.User or "-",
        src.Chat.User,
        " [Gruppe]" if src.IsGroup else "",
    )
    # Gruppen vorerst ignorieren, nur Direktchats mit Allowlist
    if src.IsGroup or not is_allowed(ev):
        return
    chats[src.Chat.User] = src.Chat
    if name := family_member(src.Sender.User, src.SenderAlt.User):
        family_chats[name] = src.Chat.User

    turn = None
    try:
        inc = await parse(c, ev)
        if inc.ignore:
            return
        if reply := study_command(inc):
            await send_reply(c, ev, reply)
            return
        if inc.reaction and inc.reaction_on_hans:
            trace.feedback(REACTION_FEEDBACK.get(inc.reaction, "reaction"), inc.sender_name, inc.chat_id,
                           inc.reaction, turn=inc.reaction_turn)
        emoji = emoji_only(inc.text or "") or inc.text == "(Sticker)"
        kind = "reaction" if inc.reaction else "emoji" if emoji else inc.media_type or "text"
        turn = trace.start(kind, inc.sender_name, inc.chat_id, inc.text)
        answer = (await handle(inc)).strip()
        voice = wants_voice(inc)
        if answer in NO_REPLY:
            pass  # Hans hat entschieden, nichts zu sagen (z. B. auf ein ❤️)
        elif kind in ("reaction", "emoji") and emoji_only(answer):
            if kind == "emoji":  # auf eine Reaktion kann man nicht reagieren → dann lieber still
                await send_reaction(c, ev, answer)
        elif voice:
            await send_voice_reply(c, ev, answer)
        else:
            await send_reply(c, ev, answer)
        trace.finish(turn, answer, voice_reply=voice)
    except Exception as e:
        log.exception("Fehler bei Nachricht %s", ev.Info.ID)
        if turn:
            trace.error(f"{type(e).__name__}: {e}")
            trace.finish(turn, None)
        await send_reply(c, ev, f"⚠️ Da ging was schief: {type(e).__name__}")


def study_command(inc: Incoming) -> str | None:
    """Feedback und Tagebuch für die Fallstudie – gehen nicht durchs Modell."""
    text = (inc.text or "").strip()
    if inc.media_type:
        return None
    for cmd, kind in (("/fb", "comment"), ("/tagebuch", "diary")):
        if text.lower().startswith(cmd + " ") or text.lower() == cmd:
            body = text[len(cmd):].strip()
            if not body:
                return f"Bitte so: {cmd} <dein Text>"
            trace.feedback(kind, inc.sender_name, inc.chat_id, body)
            return "📓 Notiert, danke!"
    return None


async def report(chat_id: str, text: str, call_id: str | None = None) -> None:
    """Nachricht ohne vorherige Frage senden (z. B. Anrufbericht) und ins Gedächtnis des Chats schreiben."""
    jid = chats.get(chat_id)
    if jid is None:
        log.warning("Bericht für unbekannten Chat %s verworfen: %s", chat_id, text[:100])
        return
    if allowed_to_send(chat_id):
        await client.send_message(jid, text)
    messages: list = [AIMessage(text)]
    if call_id:
        # als echter Tool-Aufruf eintragen, damit Hans weiß, woher das Ergebnis stammt
        # (eine Nachricht ohne Quelle hält er sonst für erfunden)
        tool_id = f"result_{call_id}"
        messages = [
            AIMessage("", tool_calls=[{"name": "get_call_result", "args": {"call_id": call_id}, "id": tool_id}]),
            ToolMessage(calls.get_call_result(call_id), tool_call_id=tool_id),
            *messages,
        ]
    await agent.aupdate_state({"configurable": {"thread_id": chat_id}}, {"messages": messages}, as_node="agent")


async def deliver_to_family(name: str, text: str, sender: str | None = None) -> str | None:
    """send_message-Tool: an ein Familienmitglied schreiben und im Gedächtnis seines Chats vermerken."""
    chat_id = family_chats.get(name, FAMILY_PHONES[name])
    if not allowed_to_send(chat_id):
        return "Sendebremse aktiv – gerade zu viele Nachrichten an diesen Chat."
    jid = chats.get(chat_id) or build_jid(FAMILY_PHONES[name], "s.whatsapp.net")
    await client.send_message(jid, text)
    # Damit Hans den Zusammenhang kennt, wenn der Empfänger antwortet. Der Hinweis steht als Human-Nachricht
    # davor, weil das Gedächtnis den Verlauf immer ab einer Human-Nachricht beginnen lässt.
    origin = f"im Auftrag von {sender}" if sender and sender != name else "von dir aus"
    note = HumanMessage(f"[Systemhinweis, nicht von {name}: Du hast {name} gerade {origin} diese Nachricht geschickt.]")
    await agent.aupdate_state(
        {"configurable": {"thread_id": chat_id}}, {"messages": [note, AIMessage(text)]}, as_node="agent"
    )
    return None


async def main() -> None:
    global agent, memory
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "google_genai", "openai", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    async with AsyncSqliteSaver.from_conn_string(str(DATA_DIR / "memory.sqlite3")) as memory:
        agent = hans_graph.build(memory)
        family_messages.deliver = deliver_to_family
        family_messages.loop = asyncio.get_running_loop()
        reminders.deliver = deliver_to_family
        if calls.available():
            from agentic_hans.tools.calls import server as call_server

            calls.report = report
            await call_server.start()
        asyncio.create_task(maintenance.run(agent))
        if reminders.available():
            asyncio.create_task(reminders.run())
        await client.connect()
        await client.idle()
