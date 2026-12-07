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
from datetime import datetime
from pathlib import Path

from aiohttp import WSMsgType, web
from google import genai
from google.genai import types
from langchain_core.messages import HumanMessage, SystemMessage

from agentic_hans import llm, tools as hans_tools
from agentic_hans.config import TZ, WEEKDAYS
from agentic_hans.tools import calls
from agentic_hans.tools.calls import audio

log = logging.getLogger("hans.calls")

HANS_MD = Path(__file__).parents[2] / "hans.md"
CALL_MD = Path(__file__).with_name("call_prompt.md")
SILENCE_BEFORE_INTRO = 5.0  # s – meldet sich beim ausgehenden Anruf niemand, stellt Hans sich vor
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
    key = calls.new_session(calls.CallSession("inbound", caller, sid=params.get("CallSid")))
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
        reason = {"busy": "besetzt", "no-answer": "niemand ist rangegangen", "failed": "Verbindung fehlgeschlagen",
                  "canceled": "abgebrochen"}.get(state, "kein Gespräch zustande gekommen")
        await _finish(session, not_reached=reason)
    return web.Response(text="ok")


def _live_tools(session: calls.CallSession) -> tuple[list, dict, list]:
    """Familie am Telefon: alle Hans-Tools. Fremde (ausgehende Anrufe): nur frei/belegt + Termin eintragen –
    so kann Hans private Inhalte gar nicht erst verraten, egal wie geschickt gefragt wird."""
    skills = [s for s in hans_tools.load() if s.name != calls.NAME]
    if session.direction == "outbound":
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
    if session.direction == "outbound":
        parts.append(f"## Dein Auftrag für dieses Gespräch\nDu hast {session.number} angerufen.\n"
                     f"Auftrag: {session.task}\nDetails: {session.details or '–'}")
    else:
        parts.append("## Dieses Gespräch\nEin Familienmitglied ruft dich an. Sprich mit ihm wie im Chat.")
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


async def _bridge(ws: web.WebSocketResponse, stream_sid: str, session: calls.CallSession) -> None:
    skills, by_name, decls = _live_tools(session)
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=_system_prompt(session, skills),
        tools=[types.Tool(function_declarations=decls)],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=calls.VOICE))),
    )
    client = genai.Client(http_options=types.HttpOptions(api_version="v1beta"))
    heard = asyncio.Event()  # hat das Gegenüber schon etwas gesagt?
    done = asyncio.Event()
    hang_up_requested = False

    async def send_twilio(event: dict) -> None:
        if not ws.closed:
            await ws.send_json({"streamSid": stream_sid, **event})

    async with client.aio.live.connect(model=calls.MODEL, config=config) as live:

        async def phone_to_gemini() -> None:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                event = data.get("event")
                if event == "media":
                    pcm = audio.twilio_to_gemini(base64.b64decode(data["media"]["payload"]))
                    await live.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
                elif event == "mark" and data["mark"]["name"] == "bye":
                    break  # Abschied ist fertig abgespielt
                elif event == "stop":
                    break
            done.set()

        async def gemini_to_phone() -> None:
            nonlocal hang_up_requested
            said, spoken = "", ""
            while not done.is_set():
                async for msg in live.receive():
                    if msg.tool_call:
                        responses = []
                        for fc in msg.tool_call.function_calls:
                            if fc.name == "hang_up":
                                hang_up_requested, result = True, "Wird aufgelegt."
                            elif tool := by_name.get(fc.name):
                                log.info("Telefon-Tool %s(%s)", fc.name, fc.args)
                                try:
                                    result = str(await tool.ainvoke(fc.args or {}))
                                except Exception as e:
                                    result = f"Fehler: {e}"
                            else:
                                result = f"Unbekanntes Tool {fc.name}"
                            session.transcript.append(f"[{fc.name}] {result[:300]}")
                            responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={"result": result}))
                        await live.send_tool_response(function_responses=responses)
                    sc = msg.server_content
                    if not sc:
                        continue
                    if sc.interrupted:  # Gegenüber redet dazwischen → Ansage sofort abbrechen
                        await send_twilio({"event": "clear"})
                    if sc.model_turn:
                        for part in sc.model_turn.parts or []:
                            if part.inline_data and part.inline_data.data:
                                payload = base64.b64encode(audio.gemini_to_twilio(part.inline_data.data)).decode()
                                await send_twilio({"event": "media", "media": {"payload": payload}})
                    if sc.input_transcription and sc.input_transcription.text:
                        heard.set()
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
            if session.direction == "inbound":
                await live.send_realtime_input(text="(Anruf angenommen – begrüße kurz.)")
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(heard.wait(), SILENCE_BEFORE_INTRO)
                return
            await live.send_realtime_input(text="(Das Gegenüber hat abgenommen, sagt aber nichts – stell dich vor.)")

        tasks = [asyncio.create_task(c()) for c in (phone_to_gemini, gemini_to_phone, kick_off)]
        await done.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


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
    log.info("Anruf beendet (%s), Mitschrift: %s", not_reached or f"{minutes:.1f} min", path.name)
    if session.direction != "outbound":
        return

    if not_reached:
        summary = f"📞 {session.number} nicht erreicht ({not_reached}). Auftrag war: {session.task}"
    else:
        summary = f"📞 Anruf bei {session.number} beendet. Auftrag: {session.task}"
        if model := llm.chat_model([]):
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
