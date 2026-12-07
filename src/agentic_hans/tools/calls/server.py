"""Webserver für Twilio: Webhooks + Medienstrom-Brücke zu Gemini Live.

POST /calls/incoming   Twilio: jemand ruft Hans' Nummer an → nur HANS_ALLOWLIST wird verbunden
POST /calls/status     Twilio: Anruf beendet (für „nicht erreicht“-Berichte)
GET  /calls/stream     WebSocket: Twilio-Audio ⇄ Gemini Live
GET  /calls/health     Erreichbarkeitsprüfung für den Tunnel
"""

import asyncio
import base64
import contextlib
import json
import logging
import os
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from google import genai
from google.genai import types
from langchain_core.messages import HumanMessage, SystemMessage

from agentic_hans import llm, tools as hans_tools, trace, usage
from agentic_hans.config import TZ, WEEKDAYS, family_member
from agentic_hans.tools import calls
from agentic_hans.tools.calls import audio

log = logging.getLogger("hans.calls")

HANS_MD = Path(__file__).parents[2] / "hans.md"
CALL_MD = Path(__file__).with_name("call_prompt.md")
# Ausgehender Anruf: Während es klingelt, verbindet sich Hans schon mit Gemini und lässt die Vorstellung
# vorab als Audio erzeugen. Nach dem Abnehmen misst er die Lautstärke selbst und spielt sie ab, sobald das
# Gegenüber kurz Luft holt (bzw. gar nichts sagt) – ohne erst auf Gemini zu warten.
INTRO_AFTER_SILENCE = 1.0  # s ohne Ton nach dem Abnehmen
INTRO_AFTER_HELLO = 0.4  # s Pause nach dem Gruß des Gegenübers
WARMUP_TTL = 120  # s – so lange wartet die vorbereitete Verbindung aufs Abnehmen
BARGE_IN_WINDOW, BARGE_IN_FRAMES = 30, 18  # ≥ 360 ms Sprache in 600 ms während der Vorstellung = dazwischenreden
VOICE_RMS = 700  # Lautstärke (int16-RMS), ab der ein 20-ms-Paket als Ton zählt
VOICE_MIN_FRAMES = 6  # erst ab 120 ms Ton ist es Sprache – nicht das Knacken beim Abnehmen
HANG_UP = types.FunctionDeclaration(
    name="hang_up",
    description="Legt auf. Erst aufrufen, nachdem du dich verabschiedet hast.",
    parameters_json_schema={"type": "object", "properties": {}},
)


def _allowed_caller(number: str) -> bool:
    allow = {n.strip().lstrip("+").removeprefix("00") for n in os.getenv("HANS_ALLOWLIST", "").split(",") if n.strip()}
    return number.lstrip("+") in allow


def _valid_signature(request: web.Request, params: dict) -> bool:
    from twilio.request_validator import RequestValidator

    validator = RequestValidator(calls._env()[1])
    return validator.validate(calls.public_url(request.path), params, request.headers.get("X-Twilio-Signature", ""))


async def incoming(request: web.Request) -> web.Response:
    params = dict(await request.post())
    if not _valid_signature(request, params):
        log.warning("Ungültige Twilio-Signatur von %s", request.remote)
        return web.Response(status=403)
    caller = params.get("From", "")
    if not _allowed_caller(caller):
        log.warning("Anruf von unbekannter Nummer %s abgelehnt", caller)
        return web.Response(content_type="text/xml", text=(
            '<?xml version="1.0" encoding="UTF-8"?><Response>'
            '<Say language="de-DE">Diese Nummer ist nicht erreichbar.</Say><Hangup/></Response>'
        ))
    log.info("Eingehender Anruf von %s", caller)
    key = calls.new_session(calls.CallSession("inbound", caller, sid=params.get("CallSid"),
                                              family=family_member(caller)))
    return web.Response(content_type="text/xml", text=calls.stream_twiml(key))


async def status(request: web.Request) -> web.Response:
    params = dict(await request.post())
    if not _valid_signature(request, params):
        return web.Response(status=403)
    sid, state = params.get("CallSid"), params.get("CallStatus")
    # noch in pending = der Medienstrom kam nie zustande → nicht erreicht
    key = next((k for k, s in calls.pending.items() if s.sid == sid), None)
    if key and state in ("busy", "no-answer", "failed", "canceled", "completed"):
        session = calls.pending.pop(key)
        if session.warmup:
            session.warmup.discard()
        reason = {"busy": "besetzt", "no-answer": "niemand ist rangegangen", "failed": "Verbindung fehlgeschlagen",
                  "canceled": "abgebrochen"}.get(state, "kein Gespräch zustande gekommen")
        await _finish(session, not_reached=reason)
    return web.Response(text="ok")


def _live_tools(session: calls.CallSession) -> tuple[list, dict, list]:
    """Familie am Telefon: alle Hans-Tools. Fremde (ausgehende Anrufe): nur frei/belegt + Termin eintragen –
    so kann Hans private Inhalte gar nicht erst verraten, egal wie geschickt gefragt wird."""
    skills = [s for s in hans_tools.load() if s.name != calls.NAME]
    if session.direction == "outbound" and not session.family:
        from langchain_core.tools import tool

        from agentic_hans.tools import calendar

        skills = [s for s in skills if s.name == calendar.NAME]
        by_name = {t.name: t for t in (tool(calendar.check_availability, parse_docstring=True),
                                       tool(calendar.create_event, parse_docstring=True))} if skills else {}
        skills = []  # Kalender-Anweisungen beziehen sich auf list_events & Co.
    else:
        by_name = {t.name: t for s in skills for t in s.tools}
    decls = [
        types.FunctionDeclaration(name=t.name, description=t.description,
                                  parameters_json_schema=t.tool_call_schema.model_json_schema())
        for t in by_name.values()
    ]
    return skills, by_name, decls + [HANG_UP]


def _system_prompt(session: calls.CallSession, skills) -> str:
    now = datetime.now(TZ)
    parts = [HANS_MD.read_text().strip(), *(s.instructions for s in skills if s.instructions),
             CALL_MD.read_text().strip().replace("{on_behalf_of}", calls.ON_BEHALF_OF)]
    if session.direction == "outbound" and session.family:
        parts.append(f"## Dieses Gespräch\nDu hast {session.family} angerufen (Familie, kein Fremder – "
                     f"„Wenn dich ein Familienmitglied anruft“ gilt sinngemäß, du darfst alles wie im Chat).\n"
                     f"Anlass: {session.task}\nDetails: {session.details or '–'}\n"
                     f"Begrüße {session.family} locker mit Namen und komm direkt zum Anlass.")
    elif session.direction == "outbound":
        parts.append(f"## Dein Auftrag für dieses Gespräch\nDu hast {session.number} angerufen.\n"
                     f"Auftrag: {session.task}\nDetails: {session.details or '–'}")
    else:
        who = session.family or "Ein Familienmitglied"
        parts.append(f"## Dieses Gespräch\n{who} ruft dich an. Sprich wie im Chat.")
    parts.append(f"Jetzt ist {WEEKDAYS[now.weekday()]}, {now:%d.%m.%Y %H:%M} Uhr (Europe/Berlin).")
    return "\n\n".join(parts)


async def stream(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    session, stream_sid = None, None
    async for msg in ws:
        data = json.loads(msg.data)
        if data.get("event") == "start":
            session = calls.pending.pop(data["start"].get("customParameters", {}).get("key", ""), None)
            stream_sid = data["start"]["streamSid"]
            break
    if session is None:
        log.warning("Medienstrom ohne gültigen Schlüssel abgewiesen")
        await ws.close()
        return ws
    session.sid = session.sid or data["start"].get("callSid")
    log.info("Gespräch verbunden (%s, %s)", session.direction, session.number)
    try:
        await asyncio.wait_for(_bridge(ws, stream_sid, session), timeout=calls.MAX_MINUTES * 60)
    except TimeoutError:
        log.warning("Maximale Gesprächsdauer erreicht – lege auf")
    except Exception:
        log.exception("Fehler im Gespräch")
    finally:
        await ws.close()
        asyncio.create_task(_finish(session))
    return ws


@dataclass
class _Live:
    cm: Any  # Kontextmanager der Gemini-Live-Verbindung
    live: Any
    by_name: dict
    prepared: bool = False  # Vorstellung wurde schon beim Klingeln angestoßen
    intro: bytearray = field(default_factory=bytearray)  # Vorstellung (μ-law 8 kHz), wächst während der Erzeugung
    intro_text: str = ""
    intro_done: asyncio.Event = field(default_factory=asyncio.Event)


async def _open(session: calls.CallSession) -> _Live:
    skills, by_name, decls = _live_tools(session)
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=_system_prompt(session, skills),
        tools=[types.Tool(function_declarations=decls)],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        # Satzende schneller erkennen, damit die Antwortpausen kürzer werden
        realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=types.AutomaticActivityDetection(
            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH, silence_duration_ms=500,
        )),
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=calls.VOICE))),
    )
    client = genai.Client(http_options=types.HttpOptions(api_version="v1beta"))
    cm = client.aio.live.connect(model=calls.MODEL, config=config)
    return _Live(cm, await cm.__aenter__(), by_name)


async def _close(lv: _Live) -> None:
    with contextlib.suppress(Exception):
        await lv.cm.__aexit__(None, None, None)


async def _run_tools(lv: _Live, msg, session: calls.CallSession) -> bool:
    """Tool-Aufrufe von Gemini ausführen; True, wenn Hans auflegen will."""
    hang_up, responses = False, []
    for fc in msg.tool_call.function_calls:
        if fc.name == "hang_up":
            hang_up, result = True, "Wird aufgelegt."
        elif tool := lv.by_name.get(fc.name):
            log.info("Telefon-Tool %s(%s)", fc.name, fc.args)
            try:
                result = str(await tool.ainvoke(fc.args or {}))
            except Exception as e:
                result = f"Fehler: {e}"
        else:
            result = f"Unbekanntes Tool {fc.name}"
        session.transcript.append(f"[{fc.name}] {result[:300]}")
        responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={"result": result}))
    await lv.live.send_tool_response(function_responses=responses)
    return hang_up


INTRO_HINT = ("(Es klingelt gerade. Sprich jetzt deine kurze Vorstellung mit dem Anlass, als hätte das Gegenüber "
              "eben abgenommen und sich gemeldet. Sie wird abgespielt, sobald abgenommen wurde. Danach hörst du zu.)")


async def _collect_intro(lv: _Live, session: calls.CallSession) -> None:
    """Gemini erzeugt die Vorstellung etwa in Echtzeit – sammeln, während es klingelt bzw. schon abgespielt wird."""
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        while not lv.intro_done.is_set():
            async for msg in lv.live.receive():
                if msg.usage_metadata:
                    usage.record_gemini("Telefon", calls.MODEL, msg.usage_metadata)
                if msg.tool_call:
                    await _run_tools(lv, msg, session)
                sc = msg.server_content
                if not sc:
                    continue
                for part in (sc.model_turn.parts or []) if sc.model_turn else []:
                    if part.inline_data and part.inline_data.data:
                        lv.intro += audio.gemini_to_twilio(part.inline_data.data)
                if sc.output_transcription and sc.output_transcription.text:
                    lv.intro_text += sc.output_transcription.text
                if sc.turn_complete or sc.interrupted:
                    lv.intro_done.set()
                    break
        log.info("Vorstellung erzeugt in %.1f s (%.1f s Audio)", loop.time() - t0, len(lv.intro) / 8000)
    finally:
        lv.intro_done.set()


class Warmup:
    """Für ausgehende Anrufe: verbindet sich schon beim Wählen mit Gemini und lässt die Vorstellung erzeugen.
    Schließt die Verbindung selbst, wenn niemand abnimmt."""

    def __init__(self, session: calls.CallSession):
        self.lv: _Live | None = None
        self._ready = asyncio.Event()
        self._claimed = asyncio.Event()
        self._task = asyncio.create_task(self._run(session))

    async def _run(self, session: calls.CallSession) -> None:
        claimed = False
        try:
            self.lv = await _open(session)
            await self.lv.live.send_realtime_input(text=INTRO_HINT)
            self.lv.prepared = True
            self._ready.set()
            await _collect_intro(self.lv, session)
            await asyncio.wait_for(self._claimed.wait(), WARMUP_TTL)
            claimed = True
        except TimeoutError:
            log.info("Vorbereitete Verbindung verfällt (nicht abgenommen)")
        except asyncio.CancelledError:
            claimed = self._claimed.is_set()
        except Exception as e:
            claimed = False
            log.warning("Vorbereitung fehlgeschlagen: %s: %s", type(e).__name__, str(e)[:200])
        finally:
            self._ready.set()
            if self.lv and not claimed:
                await _close(self.lv)
                if not self._claimed.is_set():
                    self.lv = None

    async def claim(self, timeout: float) -> _Live | None:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            self.discard()
            return None
        if self.lv and self.lv.prepared:
            self._claimed.set()
            return self.lv
        return None

    def discard(self) -> None:
        if not self._claimed.is_set():
            self._task.cancel()


async def _bridge(ws: web.WebSocketResponse, stream_sid: str, session: calls.CallSession) -> None:
    loop = asyncio.get_running_loop()
    t_start = loop.time()
    lv = await session.warmup.claim(timeout=2.5) if session.warmup else None
    if lv is None:
        lv = await _open(session)
    live = lv.live
    voice = {"frames": 0, "last": -1.0}  # eigene Lautstärkemessung auf der Leitung
    recent = deque(maxlen=BARGE_IN_WINDOW)  # stimmhaft ja/nein der letzten 20-ms-Pakete
    held = deque(maxlen=75)  # letzte 1,5 s Telefon-Audio, solange Gemini noch nichts davon bekommt
    hans_speaking = asyncio.Event()  # Hans hat begonnen (Ton oder Tool-Aufruf)
    # mit vorbereiteter Vorstellung bekommt Gemini das Telefon-Audio erst ab der Vorstellung –
    # sonst antwortet es parallel selbst auf das „Hallo?“
    forward = asyncio.Event()
    if not lv.prepared:
        forward.set()
    intro_playing = False
    done = asyncio.Event()
    hang_up_requested = False

    async def send_twilio(event: dict) -> None:
        if not ws.closed:
            await ws.send_json({"streamSid": stream_sid, **event})

    async def phone_to_gemini() -> None:
        nonlocal intro_playing
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                break
            data = json.loads(msg.data)
            event = data.get("event")
            if event == "media":
                raw = base64.b64decode(data["media"]["payload"])
                voiced = audio.rms(raw) > VOICE_RMS
                recent.append(voiced)
                if voiced:
                    voice["frames"] += 1
                    voice["last"] = loop.time()
                pcm = audio.twilio_to_gemini(raw)
                if intro_playing and sum(recent) >= BARGE_IN_FRAMES:
                    log.info("Gegenüber redet in die Vorstellung – breche ab")
                    intro_playing = False
                    await send_twilio({"event": "clear"})
                    # Gemini soll die Worte hören, mit denen das Gegenüber dazwischengeredet hat – das bricht
                    # auch die noch laufende Erzeugung der Vorstellung ab (server_content.interrupted)
                    while held:
                        await live.send_realtime_input(audio=types.Blob(data=held.popleft(), mime_type="audio/pcm;rate=16000"))
                    forward.set()
                if forward.is_set():
                    await live.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
                elif intro_playing:
                    held.append(pcm)
            elif event == "mark" and data["mark"]["name"] == "intro":
                intro_playing = False
            elif event == "mark" and data["mark"]["name"] == "bye":
                break  # Abschied ist fertig abgespielt
            elif event == "stop":
                break
        done.set()

    async def gemini_to_phone() -> None:
        nonlocal hang_up_requested
        said, spoken = "", ""
        await lv.intro_done.wait() if lv.prepared else None  # bis dahin liest _collect_intro die Antworten
        while not done.is_set():
            async for msg in live.receive():
                if msg.usage_metadata:
                    usage.record_gemini("Telefon", calls.MODEL, msg.usage_metadata)
                if msg.tool_call:
                    hans_speaking.set()
                    hang_up_requested = await _run_tools(lv, msg, session) or hang_up_requested
                sc = msg.server_content
                if not sc:
                    continue
                if sc.interrupted:  # Gegenüber redet dazwischen → Ansage sofort abbrechen
                    await send_twilio({"event": "clear"})
                if sc.model_turn:
                    for part in sc.model_turn.parts or []:
                        if part.inline_data and part.inline_data.data:
                            if not hans_speaking.is_set():
                                hans_speaking.set()
                                session.first_audio_s = session.first_audio_s or round(loop.time() - t_start, 2)
                                log.info("Hans spricht nach %.1f s", loop.time() - t_start)
                            payload = base64.b64encode(audio.gemini_to_twilio(part.inline_data.data)).decode()
                            await send_twilio({"event": "media", "media": {"payload": payload}})
                if sc.input_transcription and sc.input_transcription.text:
                    if said:
                        session.transcript.append(f"Hans: {said.strip()}")
                        said = ""
                    spoken += sc.input_transcription.text
                if sc.output_transcription and sc.output_transcription.text:
                    if spoken:
                        session.transcript.append(f"Gegenüber: {spoken.strip()}")
                        spoken = ""
                    said += sc.output_transcription.text
                if sc.turn_complete:
                    for who, text in (("Gegenüber", spoken), ("Hans", said)):
                        if text.strip():
                            session.transcript.append(f"{who}: {text.strip()}")
                    said, spoken = "", ""
                    if hang_up_requested:
                        # Twilio meldet die Marke zurück, sobald alles davor abgespielt ist
                        await send_twilio({"event": "mark", "mark": {"name": "bye"}})

    async def kick_off() -> None:
        nonlocal intro_playing
        if session.direction == "inbound":
            await live.send_realtime_input(text="(Anruf angenommen – begrüße kurz.)")
            return
        while not hans_speaking.is_set():
            now = loop.time()
            heard = voice["frames"] >= VOICE_MIN_FRAMES
            if now - voice["last"] < 0.25:  # da spricht gerade jemand
                pass
            elif heard and now - voice["last"] > INTRO_AFTER_HELLO:
                break
            elif not heard and now - t_start > INTRO_AFTER_SILENCE:
                break
            await asyncio.sleep(0.02)
        else:
            return
        if lv.prepared:
            hans_speaking.set()
            intro_playing = True
            session.first_audio_s = round(loop.time() - t_start, 2)
            log.info("Hans spricht nach %.1f s (vorbereitete Vorstellung, %.1f s schon fertig)",
                     loop.time() - t_start, len(lv.intro) / 8000)
            sent = 0
            # abspielen, was schon da ist, und den Rest nachschieben, sobald Gemini ihn liefert
            while intro_playing and not (lv.intro_done.is_set() and sent >= len(lv.intro)):
                if sent < len(lv.intro):
                    chunk, sent = bytes(lv.intro[sent:]), len(lv.intro)
                    for i in range(0, len(chunk), 160):
                        await send_twilio({"event": "media",
                                           "media": {"payload": base64.b64encode(chunk[i:i + 160]).decode()}})
                else:
                    await asyncio.sleep(0.02)
            await send_twilio({"event": "mark", "mark": {"name": "intro"}})
            if voice["frames"] >= VOICE_MIN_FRAMES:
                session.transcript.append("Gegenüber: (meldet sich)")
            session.transcript.append(f"Hans: {lv.intro_text.strip()}")
            forward.set()
        else:
            heard = voice["frames"] >= VOICE_MIN_FRAMES
            await live.send_realtime_input(text="(Das Gegenüber hat sich gemeldet – stell dich jetzt vor.)" if heard
                                           else "(Das Gegenüber hat abgenommen, sagt aber nichts – stell dich vor.)")
            log.info("Anstoß zur Vorstellung nach %.1f s", loop.time() - t_start)

    try:
        tasks = [asyncio.create_task(c()) for c in (phone_to_gemini, gemini_to_phone, kick_off)]
        await done.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await _close(lv)


async def _finish(session: calls.CallSession, not_reached: str | None = None) -> None:
    calls.CALLS_DIR.mkdir(parents=True, exist_ok=True)
    minutes = (datetime.now(TZ) - session.started).total_seconds() / 60
    header = (f"# Anruf {session.started:%d.%m.%Y %H:%M} – {session.direction} – {session.number}\n"
              f"Auftrag: {session.task or '–'}\nDetails: {session.details or '–'}\n")
    if not_reached:
        header += f"Ergebnis: nicht erreicht ({not_reached})\n"
        transcript = "(kein Gespräch)"
    else:
        header += f"Dauer: {minutes:.1f} min\n"
        transcript = "\n".join(session.transcript) or "(kein Gespräch)"
    path = calls.transcript_path(session)
    path.write_text(f"{header}\n## Mitschrift\n{transcript}\n")
    turn = trace.Turn("call", session.family if session.direction == "inbound" else None, session.chat_id,
                      ts=session.started.isoformat(timespec="seconds"), prompt_version=trace.PROMPT_VERSION,
                      input=session.task if trace.CONTENT else None)
    turn.tools = [{"name": line[1:line.index("]")]} for line in session.transcript if line.startswith("[")]
    turn._t0 -= minutes * 60  # latency_s = Gesprächsdauer
    trace.finish(turn, transcript if trace.CONTENT else None, direction=session.direction,
                 counterpart="family" if session.family else "external", not_reached=not_reached,
                 duration_min=round(minutes, 2), first_audio_s=session.first_audio_s,
                 prepared_intro=bool(session.warmup))
    log.info("Anruf beendet (%s), Mitschrift: %s", not_reached or f"{minutes:.1f} min", path.name)
    if session.direction != "outbound":
        return

    if not_reached:
        summary = f"📞 {session.number} nicht erreicht ({not_reached}). Auftrag war: {session.task}"
    else:
        summary = f"📞 Anruf bei {session.number} beendet. Auftrag: {session.task}"
        if model := llm.chat_model([], purpose="Anrufbericht"):
            try:
                reply = await model.ainvoke([
                    SystemMessage("Du bist Hans. Fasse ein Telefonat, das du im Auftrag geführt hast, für den "
                                  "Auftraggeber kurz auf Deutsch zusammen. Zuerst das Ergebnis (z. B. Termin mit "
                                  "Wochentag, Datum, Uhrzeit; ob im Hans-Kalender eingetragen), dann offene Punkte "
                                  "oder was er noch tun muss. Nur was in der Mitschrift steht – nichts ergänzen oder "
                                  "vermuten. WhatsApp-Format: *fett*, Listen mit •, keine Überschriften. Beginne mit 📞."),
                    HumanMessage(f"{header}\nMitschrift:\n{transcript}"),
                ])
                summary = reply.text or summary
            except Exception as e:
                log.warning("Zusammenfassung fehlgeschlagen: %s", e)
        with path.open("a") as f:
            f.write(f"\n## Zusammenfassung\n{summary}\n")
    await _report(session, summary)


async def _report(session: calls.CallSession, text: str) -> None:
    if calls.report and session.chat_id:
        try:
            await calls.report(session.chat_id, text, session.sid)
        except Exception:
            log.exception("Bericht konnte nicht gesendet werden")
    else:
        log.info("Bericht (kein Chat): %s", text)


async def start() -> web.AppRunner:
    app = web.Application()
    app.router.add_post("/calls/incoming", incoming)
    app.router.add_post("/calls/status", status)
    app.router.add_get("/calls/stream", stream)
    app.router.add_get("/calls/health", lambda _: web.Response(text="hans"))
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    # nur lokal; von außen erreichbar über den Tunnel (HANS_PUBLIC_URL)
    await web.TCPSite(runner, "127.0.0.1", calls.PORT).start()
    if os.getenv("HANS_PUBLIC_URL"):
        os.environ["HANS_PUBLIC_URL_FIXED"] = "1"  # feste Adresse aus der .env, nichts selbst starten
    else:
        from agentic_hans.tools.calls import tunnel

        if not await tunnel.ensure(calls.PORT):
            log.error("Kein Tunnel – Anrufe sind nicht möglich, bis er steht")
        asyncio.create_task(tunnel.watch(calls.PORT))
    log.info("Telefon-Server auf 127.0.0.1:%d, öffentlich %s", calls.PORT, os.getenv("HANS_PUBLIC_URL", "–"))
    return runner
