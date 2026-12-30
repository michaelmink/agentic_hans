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
import statistics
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
from agentic_hans.config import TZ, VOCABULARY, WEEKDAYS, family_member, persona
from agentic_hans.tools import calls
from agentic_hans.tools.calls import audio

log = logging.getLogger("hans.calls")

CALL_MD = Path(__file__).with_name("call_prompt.md")
# Ausgehender Anruf: Während es klingelt, verbindet sich Hans schon mit Gemini und lässt die Vorstellung
# vorab als Audio erzeugen. Nach dem Abnehmen misst er die Lautstärke selbst und spielt sie ab, sobald das
# Gegenüber kurz Luft holt (bzw. gar nichts sagt) – ohne erst auf Gemini zu warten.
# s ohne Ton nach dem Abnehmen. Bei 1,0 s fing Hans genau gleichzeitig mit dem „Hallo“ des Gegenübers an.
INTRO_AFTER_SILENCE = 1.5
# s Pause nach dem Gruß des Gegenübers. Kürzer, und Hans redet in „Praxis Huber … Schmidt, guten Tag“ hinein.
INTRO_AFTER_HELLO = 0.6
# Wird Hans in den ersten Sekunden der Vorstellung unterbrochen, war das Gegenüber noch nicht fertig:
# ausreden lassen und (so oft) von vorn beginnen. Später übernimmt Gemini und geht auf den Einwurf ein.
INTRO_RESTART_WINDOW, INTRO_RESTARTS = 2.0, 1
WARMUP_TTL = 120  # s – so lange wartet die vorbereitete Verbindung aufs Abnehmen
BARGE_IN_WINDOW, BARGE_IN_FRAMES = 30, 18  # ≥ 360 ms Sprache in 600 ms während der Vorstellung = dazwischenreden
VOICE_RMS = 700  # Lautstärke (int16-RMS), ab der ein 20-ms-Paket als Ton zählt
VOICE_MIN_FRAMES = 6  # erst ab 120 ms Ton ist es Sprache – nicht das Knacken beim Abnehmen
# Wann Gemini das Gegenüber für fertig hält. Mit HIGH fiel Hans bei 0,6 s Denkpause mitten im Satz ins Wort, wurde
# gleich wieder unterbrochen und wirkte gehetzt; LOW wartet ab und antwortet nur ~0,1–0,2 s später.
END_SENSITIVITY, END_OF_SPEECH_MS = types.EndSensitivity.END_SENSITIVITY_LOW, 500
# Mitschrift: ohne Sprachangabe rät die Erkennung bei kurzen Äußerungen oft falsch („Alô“, „Hello“ statt „Hallo“);
# die Wortliste (Hans, Namen der Familie) hilft bei Eigennamen
TRANSCRIPTION = types.AudioTranscriptionConfig(language_codes=["de-DE"], custom_vocabulary=VOCABULARY)
MAX_BOOKINGS = 1  # so viele Termine darf Hans in einem Gespräch mit Fremden eintragen
# Verstummt Hans mitten im Beitrag, ohne dass das Gegenüber etwas gesagt hat (Gemini meldet eine Unterbrechung bei
# stiller Leitung oder liefert nicht weiter), und bleibt es danach so lange still, bekommt er einen Anstoß – sonst
# schweigen beide, bis das Gegenüber „bist du noch da?“ fragt. Nach echten Unterbrechungen hat das Gegenüber das Wort.
STALL_AFTER = 2.5
DELIVERY_GAP = 1.5  # s ohne Ton mitten im Beitrag, ohne dass Gemini ihn abgeschlossen hat = Lieferung abgerissen
STALL_HINT = ("(Du bist mitten im Satz verstummt, und seitdem sagt dein Gegenüber nichts. Sag deinen letzten Satz "
              "noch einmal kurz und vollständig.)")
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


def _stranger(session: calls.CallSession) -> bool:
    """Gegenüber gehört nicht zur Familie (eingehend kommt nur die Allowlist durch)."""
    return session.direction == "outbound" and not session.family


def _live_tools(session: calls.CallSession) -> tuple[list, dict, list]:
    """Familie am Telefon: alle Hans-Tools außer call_phone, dazu frühere Telefonate mit genau dieser Person
    nachlesen. Fremde (ausgehende Anrufe): gar keine Tools – außer der Auftrag ist eine Terminvereinbarung,
    dann frei/belegt + Termin eintragen (höchstens MAX_BOOKINGS, siehe _run_tools). So kann Hans private Inhalte
    nicht verraten und sich keine Einträge unterschieben lassen, egal wie geschickt gefragt wird."""
    from langchain_core.tools import tool

    skills = [s for s in hans_tools.load() if s.name != calls.NAME]
    if _stranger(session):
        from agentic_hans.tools import calendar

        booking = session.may_book and any(s.name == calendar.NAME for s in skills)
        by_name = {t.name: t for t in (tool(calendar.check_availability, parse_docstring=True),
                                       tool(calendar.create_event, parse_docstring=True))} if booking else {}
        skills = []  # Kalender-Anweisungen beziehen sich auf list_events & Co.
    else:
        by_name = {t.name: t for s in skills for t in s.tools}


        def get_call_result(call_id: str | None = None) -> str:
            """Liest deine früheren Telefonate mit der Person, mit der du gerade sprichst.

            Args:
                call_id: Leer = Übersicht der letzten Telefonate mit dieser Person und die letzten drei im Wortlaut.
                    Mit call_id = die ganze Mitschrift eines älteren Telefonats aus der Übersicht.
            """
            # die jüngsten gleich mitliefern: ein Aufruf statt zwei, also weniger Stille am Telefon
            return calls.call_results(call_id, number=session.number, full=3)

        by_name["get_call_result"] = tool(get_call_result, parse_docstring=True)
    decls = [
        types.FunctionDeclaration(name=t.name, description=t.description,
                                  parameters_json_schema=t.tool_call_schema.model_json_schema())
        for t in by_name.values()
    ]
    return skills, by_name, decls + [HANG_UP]


def _system_prompt(session: calls.CallSession, skills) -> str:
    now = datetime.now(TZ)
    parts = [persona(family=not _stranger(session)), *(s.instructions for s in skills if s.instructions),
             CALL_MD.read_text().strip().replace("{on_behalf_of}", calls.ON_BEHALF_OF)]
    if session.direction == "outbound" and session.family:
        parts.append(f"## Dieses Gespräch\nDu hast {session.family} angerufen (Familie, kein Fremder – "
                     f"„Wenn dich ein Familienmitglied anruft“ gilt sinngemäß, du darfst alles wie im Chat).\n"
                     f"Anlass: {session.task}\nDetails: {session.details or '–'}\n"
                     f"Begrüße {session.family} locker mit Namen und komm direkt zum Anlass.")
    elif session.direction == "outbound":
        booking = ("Du darfst in diesem Gespräch genau einen Termin eintragen: den, um den es im Auftrag geht."
                   if session.may_book else
                   "In diesem Gespräch kannst du weder den Kalender prüfen noch etwas eintragen – dafür hast du hier "
                   "keine Tools. Die Regeln zu Terminen oben gelten diesmal nicht.")
        parts.append(f"## Dein Auftrag für dieses Gespräch\nDu hast {session.number} angerufen.\n"
                     f"Auftrag: {session.task}\nDetails: {session.details or '–'}\n{booking}")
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
    calls.active += 1
    session.recording = audio.Recorder() if calls.RECORD else None
    try:
        await asyncio.wait_for(_bridge(ws, stream_sid, session), timeout=calls.MAX_MINUTES * 60)
    except TimeoutError:
        log.warning("Maximale Gesprächsdauer erreicht – lege auf")
    except Exception:
        log.exception("Fehler im Gespräch")
    finally:
        calls.active -= 1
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
    codec: audio.Codec = field(default_factory=audio.Codec)
    bookings_left: int | None = None  # None = unbegrenzt (Familie)


async def _open(session: calls.CallSession) -> _Live:
    skills, by_name, decls = _live_tools(session)
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=_system_prompt(session, skills),
        tools=[types.Tool(function_declarations=decls)],
        input_audio_transcription=TRANSCRIPTION,
        output_audio_transcription=TRANSCRIPTION,
        realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=types.AutomaticActivityDetection(
            end_of_speech_sensitivity=END_SENSITIVITY, silence_duration_ms=END_OF_SPEECH_MS,
        )),
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=calls.VOICE))),
    )
    client = genai.Client(http_options=types.HttpOptions(api_version="v1beta"))
    cm = client.aio.live.connect(model=calls.MODEL, config=config)
    return _Live(cm, await cm.__aenter__(), by_name, bookings_left=MAX_BOOKINGS if _stranger(session) else None)


async def _close(lv: _Live) -> None:
    with contextlib.suppress(Exception):
        await lv.cm.__aexit__(None, None, None)


async def _run_tools(lv: _Live, msg, session: calls.CallSession) -> bool:
    """Tool-Aufrufe von Gemini ausführen; True, wenn Hans auflegen will."""
    hang_up, responses = False, []
    for fc in msg.tool_call.function_calls:
        if fc.name == "hang_up":
            hang_up, result = True, "Wird aufgelegt."
        elif fc.name == "create_event" and lv.bookings_left == 0:
            result = ("Nicht eingetragen: In diesem Gespräch darfst du nur einen Termin eintragen, und der steht "
                      "schon. Sag dem Gegenüber, dass du den Wunsch weitergibst.")
        elif tool := lv.by_name.get(fc.name):
            log.info("Telefon-Tool %s(%s)", fc.name, fc.args)
            try:
                result = str(await tool.ainvoke(fc.args or {}))
                if fc.name == "create_event" and lv.bookings_left and result.startswith("Angelegt"):
                    lv.bookings_left -= 1
            except Exception as e:
                result = f"Fehler: {e}"
        else:
            result = f"Das Tool {fc.name} gibt es in diesem Gespräch nicht – sag ehrlich, dass du das hier nicht kannst."
        # einzeilig: nachgelesene alte Mitschriften brächten sonst eigene „Hans:“-Zeilen in diese Mitschrift
        session.transcript.append(f"[{fc.name}] {' | '.join(result[:300].split(chr(10)))}")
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
                        lv.intro += lv.codec.to_phone(part.inline_data.data)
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
    # mit vorbereiteter Vorstellung bekommt Gemini das Telefon-Audio erst, wenn sie zu Ende abgespielt ist oder
    # das Gegenüber sie abgebrochen hat – sonst antwortet es parallel selbst auf das „Hallo?“ oder ein „Ja?“
    forward = asyncio.Event()
    if not lv.prepared:
        forward.set()
    intro_playing, intro_started, intro_mark, intro_restarts, intro_cut = False, 0.0, "", 0, False
    intro_over = asyncio.Event()  # Vorstellung zu Ende abgespielt oder abgebrochen
    hang_up_requested = False
    play_until = 0.0  # bis dahin spielt Twilio, was Hans schon geschickt hat
    cut_at: float | None = None  # Hans ist mitten im Beitrag verstummt und hat seither nicht wieder gesprochen
    answering, in_tool = False, False  # Hans' Beitrag läuft gerade; ein Tool wird gerade ausgeführt

    rec = session.recording

    def note(text: str, count: str | None = None) -> None:
        """Technischen Ablauf mit Zeitpunkt mitschreiben (landet als .log neben der Mitschrift)."""
        session.events.append(f"{loop.time() - t_start:7.1f} s  {text}")
        if count:
            session.stats[count] = session.stats.get(count, 0) + 1

    async def send_twilio(event: dict) -> None:
        if not ws.closed:
            await ws.send_json({"streamSid": stream_sid, **event})

    async def play(ulaw: bytes) -> None:
        nonlocal play_until
        play_until = max(loop.time(), play_until) + len(ulaw) / 8000
        if rec:
            rec.hans(ulaw)
        await send_twilio({"event": "media", "media": {"payload": base64.b64encode(ulaw).decode()}})

    async def stop_playing() -> float:
        """Wiedergabe abbrechen; gibt zurück, wie viele Sekunden Ton dadurch ungehört bleiben."""
        nonlocal play_until
        dropped, play_until = max(0.0, play_until - loop.time()), loop.time()
        if rec:
            rec.clear()
        await send_twilio({"event": "clear"})
        return dropped

    async def to_gemini(pcm: bytes) -> None:
        await live.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))

    async def phone_to_gemini() -> None:
        nonlocal intro_playing, intro_cut, answering, cut_at
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                break
            data = json.loads(msg.data)
            event = data.get("event")
            if event == "media":
                raw = base64.b64decode(data["media"]["payload"])
                if rec:
                    rec.phone(raw)
                voiced = audio.rms(raw) > VOICE_RMS
                recent.append(voiced)
                if voiced:
                    voice["frames"] += 1
                    voice["last"] = loop.time()
                pcm = lv.codec.to_gemini(raw)
                if intro_playing and sum(recent) >= BARGE_IN_FRAMES:
                    intro_playing, intro_cut = False, True
                    await stop_playing()
                    played = loop.time() - intro_started
                    note(f"Vorstellung nach {played:.1f} s vom Gegenüber unterbrochen")
                    if played < INTRO_RESTART_WINDOW and intro_restarts < INTRO_RESTARTS:
                        # das Gegenüber war mit seinem Gruß noch nicht fertig: ausreden lassen, dann von vorn.
                        # Gemini erfährt davon nichts – für es ist die Vorstellung einmal ganz gesagt.
                        log.info("Gegenüber war noch nicht fertig (%.1f s) – Vorstellung beginnt gleich von vorn", played)
                        held.clear()
                    else:
                        log.info("Gegenüber redet in die Vorstellung (nach %.1f s) – Gemini übernimmt", played)
                        # Gemini soll die Worte hören, mit denen das Gegenüber dazwischengeredet hat – das bricht
                        # auch die noch laufende Erzeugung der Vorstellung ab (server_content.interrupted)
                        while held:
                            await to_gemini(held.popleft())
                        forward.set()
                    intro_over.set()
                if forward.is_set():
                    await to_gemini(pcm)
                elif intro_playing:
                    held.append(pcm)
                now = loop.time()
                if answering and not in_tool and now - play_until > DELIVERY_GAP:
                    answering, cut_at = False, play_until
                    note("Lieferung abgerissen: kein Ton mehr, aber Gemini hat den Beitrag nicht abgeschlossen", "stalls")
                    log.warning("Gemini liefert mitten im Beitrag nicht weiter")
                if (cut_at is not None and not in_tool and not hang_up_requested
                        and now - max(cut_at, voice["last"]) >= STALL_AFTER):
                    cut_at = None
                    note("Stille nach dem Abbruch – Hans bekommt einen Anstoß", "nudges")
                    log.info("Stille nach Abbruch – Hans soll seinen Satz wiederholen")
                    await live.send_realtime_input(text=STALL_HINT)
            elif event == "mark" and intro_playing and data["mark"]["name"] == intro_mark:
                # zu Ende abgespielt. Hat das Gegenüber in den letzten Silben schon angesetzt, soll Gemini
                # den Satzanfang mithören.
                intro_playing = False
                for pcm in list(held)[-BARGE_IN_WINDOW:]:
                    await to_gemini(pcm)
                held.clear()
                forward.set()
                intro_over.set()
            elif event == "mark" and data["mark"]["name"] == "bye":
                break  # Abschied ist fertig abgespielt
            elif event == "stop":
                break

    async def gemini_to_phone() -> None:
        nonlocal hang_up_requested, answering, cut_at, in_tool, play_until
        said, spoken = "", ""
        turn_ended = t_start  # Ende von Hans' letztem Beitrag
        if lv.prepared:
            await lv.intro_done.wait()  # bis dahin liest _collect_intro die Antworten
        while True:
            async for msg in live.receive():
                if msg.usage_metadata:
                    usage.record_gemini("Telefon", calls.MODEL, msg.usage_metadata)
                if msg.tool_call:
                    hans_speaking.set()
                    in_tool, t_tool = True, loop.time()
                    try:
                        hang_up_requested = await _run_tools(lv, msg, session) or hang_up_requested
                    finally:
                        in_tool = False
                    note(f"Tool {', '.join(fc.name for fc in msg.tool_call.function_calls)} ({loop.time() - t_tool:.1f} s)")
                    cut_at, play_until = None, max(play_until, loop.time())  # danach spricht Gemini von selbst weiter
                sc = msg.server_content
                if not sc:
                    continue
                if sc.interrupted:  # Gegenüber redet dazwischen → Ansage sofort abbrechen
                    heard = loop.time() - voice["last"] < 0.6
                    dropped = await stop_playing()
                    note(f"unterbrochen – Gegenüber hörbar: {'ja' if heard else 'NEIN'}, {dropped:.1f} s Ton verworfen",
                         "interrupted" if heard else "interrupted_silent")
                    if not heard:
                        cut_at = loop.time()
                        log.warning("Gemini meldet eine Unterbrechung, aber auf der Leitung war es still")
                        if said:  # sonst klebt der abgebrochene Satz in der Mitschrift am nächsten
                            session.transcript.append(f"Hans: {said.strip()} (verstummt)")
                            said = ""
                if sc.model_turn:
                    for part in sc.model_turn.parts or []:
                        if part.inline_data and part.inline_data.data:
                            if not hans_speaking.is_set():
                                hans_speaking.set()
                                session.first_audio_s = session.first_audio_s or round(loop.time() - t_start, 2)
                                log.info("Hans spricht nach %.1f s", loop.time() - t_start)
                            if not answering:
                                answering, cut_at = True, None
                                if voice["last"] > turn_ended:  # Antwortpause, wie das Gegenüber sie erlebt
                                    session.reply_latency.append(round(loop.time() - voice["last"], 2))
                                    log.info("Antwort %.1f s nach dem letzten Wort des Gegenübers",
                                             session.reply_latency[-1])
                                    note(f"Hans beginnt ({session.reply_latency[-1]:.1f} s nach dem Gegenüber)")
                                else:
                                    note("Hans beginnt")
                            elif loop.time() - play_until > 0.2:
                                note(f"Lieferlücke: {loop.time() - play_until:.1f} s ohne Ton mitten im Beitrag", "gaps")
                            await play(lv.codec.to_phone(part.inline_data.data))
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
                if sc.turn_complete or sc.interrupted:
                    answering, turn_ended = False, loop.time()
                if sc.turn_complete:
                    note("Beitrag abgeschlossen")
                    for who, text in (("Gegenüber", spoken), ("Hans", said)):
                        if text.strip():
                            session.transcript.append(f"{who}: {text.strip()}")
                    said, spoken = "", ""
                    if hang_up_requested:
                        # Twilio meldet die Marke zurück, sobald alles davor abgespielt ist
                        await send_twilio({"event": "mark", "mark": {"name": "bye"}})

    async def wait_for_pause(first: bool) -> bool:
        """Wartet, bis das Gegenüber Luft holt (oder nach dem Abnehmen gar nichts sagt).
        False, wenn Hans beim ersten Warten inzwischen von sich aus spricht."""
        while not (first and hans_speaking.is_set()):
            now = loop.time()
            heard = voice["frames"] >= VOICE_MIN_FRAMES
            if now - voice["last"] < 0.25:  # da spricht gerade jemand
                pass
            elif heard and now - voice["last"] > INTRO_AFTER_HELLO:
                return True
            elif not heard and now - t_start > INTRO_AFTER_SILENCE:
                return True
            await asyncio.sleep(0.02)
        return False

    async def kick_off() -> None:
        nonlocal intro_playing, intro_started, intro_mark, intro_restarts, intro_cut
        if session.direction == "inbound":
            await live.send_realtime_input(text="(Anruf angenommen – begrüße kurz.)")
            return
        if not await wait_for_pause(first=True):
            return
        greeted = voice["frames"] >= VOICE_MIN_FRAMES
        if not lv.prepared or (lv.intro_done.is_set() and not lv.intro):  # nichts vorbereitet (oder misslungen)
            forward.set()
            await live.send_realtime_input(text="(Das Gegenüber hat sich gemeldet – stell dich jetzt vor.)" if greeted
                                           else "(Das Gegenüber hat abgenommen, sagt aber nichts – stell dich vor.)")
            log.info("Anstoß zur Vorstellung nach %.1f s", loop.time() - t_start)
            return
        hans_speaking.set()
        session.first_audio_s = round(loop.time() - t_start, 2)
        log.info("Hans spricht nach %.1f s (vorbereitete Vorstellung, %.1f s schon fertig)",
                 loop.time() - t_start, len(lv.intro) / 8000)
        while True:
            recent.clear()
            held.clear()
            intro_over.clear()
            intro_mark, intro_started, intro_playing, intro_cut = f"intro{intro_restarts}", loop.time(), True, False
            note("Vorstellung beginnt" + (" von vorn" if intro_restarts else ""))
            sent = 0
            # abspielen, was schon da ist, und den Rest nachschieben, sobald Gemini ihn liefert
            while intro_playing and not (lv.intro_done.is_set() and sent >= len(lv.intro)):
                if sent < len(lv.intro):
                    chunk, sent = bytes(lv.intro[sent:]), len(lv.intro)
                    for i in range(0, len(chunk), 160):
                        await play(chunk[i:i + 160])
                else:
                    await asyncio.sleep(0.02)
            if intro_playing:
                # Twilio meldet die Marke zurück, sobald alles davor abgespielt ist – erst dann hört Gemini zu
                await send_twilio({"event": "mark", "mark": {"name": intro_mark}})
            try:
                await asyncio.wait_for(intro_over.wait(), len(lv.intro) / 8000 + 5)
            except TimeoutError:
                log.warning("Keine Rückmeldung von Twilio zur Vorstellung – höre trotzdem zu")
                intro_playing = False
                forward.set()
            if forward.is_set():
                break
            intro_restarts += 1
            await wait_for_pause(first=False)
        if greeted:
            session.transcript.append("Gegenüber: (meldet sich)")
        session.transcript.append(f"Hans: {lv.intro_text.strip()}" + (" (unterbrochen)" if intro_cut else ""))

    phone, gemini, kick = (asyncio.create_task(c()) for c in (phone_to_gemini, gemini_to_phone, kick_off))
    waiting = {phone, gemini, kick}
    try:
        # Das Gespräch endet mit der Telefonseite – oder wenn eine Seite scheitert (z. B. Verbindung zu Gemini
        # weg): dann auflegen, statt die Leitung stumm offen zu halten.
        while phone in waiting and gemini in waiting:
            finished, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if error := next((t.exception() for t in finished if t.exception()), None):
                log.error("Gespräch abgebrochen: %s: %s", type(error).__name__, str(error)[:200])
                session.transcript.append(f"(Gespräch abgebrochen – technischer Fehler: {type(error).__name__})")
                break
    finally:
        for t in (phone, gemini, kick):
            t.cancel()
        await asyncio.gather(phone, gemini, kick, return_exceptions=True)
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
    recording, session.recording = session.recording, None
    if recording and not not_reached:
        try:
            if await asyncio.to_thread(recording.save, path.with_suffix(".flac")):
                log.info("Aufnahme: %s", path.with_suffix(".flac").name)
        except Exception as e:
            log.warning("Aufnahme nicht gespeichert: %s: %s", type(e).__name__, e)
    if session.events:
        path.with_suffix(".log").write_text("\n".join(session.events) + "\n")
    turn = trace.Turn("call", session.family if session.direction == "inbound" else None, session.chat_id,
                      ts=session.started.isoformat(timespec="seconds"), prompt_version=trace.PROMPT_VERSION,
                      input=session.task if trace.CONTENT else None)
    turn.tools = [{"name": line[1:line.index("]")]} for line in session.transcript if line.startswith("[")]
    turn._t0 -= minutes * 60  # latency_s = Gesprächsdauer
    trace.finish(turn, transcript if trace.CONTENT else None, direction=session.direction,
                 counterpart="family" if session.family else "external", not_reached=not_reached,
                 duration_min=round(minutes, 2), first_audio_s=session.first_audio_s,
                 reply_latency_s=round(statistics.median(session.reply_latency), 2) if session.reply_latency else None,
                 prepared_intro=bool(session.warmup), events=session.stats or None)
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
    from agentic_hans.tools.calls import tunnel

    if os.getenv("HANS_PUBLIC_URL"):
        os.environ["HANS_PUBLIC_URL_FIXED"] = "1"  # feste Adresse aus der .env
    if tunnel.managed():
        if not await tunnel.ensure(calls.PORT):
            log.error("Kein Tunnel – Anrufe sind nicht möglich, bis er steht")
        asyncio.create_task(tunnel.watch(calls.PORT))
    log.info("Telefon-Server auf 127.0.0.1:%d, öffentlich %s", calls.PORT, os.getenv("HANS_PUBLIC_URL", "–"))
    return runner
