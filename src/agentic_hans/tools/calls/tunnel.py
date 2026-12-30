"""Cloudflare-Tunnel für den Telefon-Server – Hans startet und überwacht cloudflared selbst.

Zwei Betriebsarten:
- Fester Tunnel (empfohlen): CLOUDFLARE_TUNNEL_TOKEN + HANS_PUBLIC_URL=https://hans.<domain>.
  Startet `cloudflared tunnel run` mit dem Token; die Adresse bleibt immer gleich (Twilio-Webhook
  kann fest eingetragen werden). Im Cloudflare-Dashboard: Public Hostname → http://localhost:<port>.
- Schnelltunnel (ohne Token und ohne HANS_PUBLIC_URL): `cloudflared tunnel --url …`, zufällige
  https://….trycloudflare.com-Adresse, wird als HANS_PUBLIC_URL gesetzt (nur im Prozess).
  Keine Verfügbarkeitsgarantie, neue Adresse bei jedem Neuaufbau.
Ist nur HANS_PUBLIC_URL gesetzt, kümmert sich jemand anderes um den Tunnel – Hans startet nichts.

Ein Wächter prüft regelmäßig, ob die Adresse von außen erreichbar ist, und baut den Tunnel sonst neu auf.

Binary: HANS_CLOUDFLARED, sonst `cloudflared` im PATH oder ~/.local/bin/cloudflared.
"""

import asyncio
import contextlib
import logging
import os
import re
import shutil
import socket
from pathlib import Path

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

log = logging.getLogger("hans.tunnel")

URL_PATTERN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
CHECK_EVERY = 300  # s
STARTUP_TIMEOUT = 60  # s

_proc: asyncio.subprocess.Process | None = None
_restart_lock = asyncio.Lock()


def named() -> bool:
    """Fester Tunnel per Token (statt Schnelltunnel)?"""
    return bool(os.getenv("CLOUDFLARE_TUNNEL_TOKEN"))


def managed() -> bool:
    """Startet und überwacht Hans den Tunnel selbst?"""
    return named() or not os.getenv("HANS_PUBLIC_URL_FIXED")


def binary() -> str | None:
    candidates = [os.getenv("HANS_CLOUDFLARED"), shutil.which("cloudflared"),
                  str(Path.home() / ".local/bin/cloudflared")]
    return next((c for c in candidates if c and Path(c).is_file() and os.access(c, os.X_OK)), None)


def _die_with_parent() -> None:
    """Linux: cloudflared beendet sich mit Hans, auch wenn Hans hart abgeschossen wird."""
    with contextlib.suppress(Exception):
        import ctypes
        import signal

        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


async def _drain(stream: asyncio.StreamReader) -> None:
    while await stream.readline():
        pass


async def _start(port: int) -> str:
    global _proc
    exe = binary()
    if exe is None:
        raise RuntimeError("cloudflared nicht gefunden (HANS_CLOUDFLARED setzen oder installieren)")
    if named():
        url = os.getenv("HANS_PUBLIC_URL")
        if not url:
            raise RuntimeError("CLOUDFLARE_TUNNEL_TOKEN gesetzt, aber HANS_PUBLIC_URL fehlt (https://hans.<domain>)")
        # Token über die Umgebung statt als Argument – sonst stünde es in der Prozessliste
        args, env = ["run"], os.environ | {"TUNNEL_TOKEN": os.environ["CLOUDFLARE_TUNNEL_TOKEN"]}
    else:
        url, args, env = None, ["--url", f"http://127.0.0.1:{port}"], None
    _proc = await asyncio.create_subprocess_exec(
        exe, "tunnel", "--no-autoupdate", *args, env=env,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, preexec_fn=_die_with_parent,
    )
    registered = False
    async with asyncio.timeout(STARTUP_TIMEOUT):
        while not (url and registered):
            line = (await _proc.stderr.readline()).decode(errors="replace")
            if not line:
                raise RuntimeError(f"cloudflared beendet (Code {await _proc.wait()})")
            if not url and (m := URL_PATTERN.search(line)):
                url = m.group(0)
            registered = registered or "Registered tunnel connection" in line
    asyncio.create_task(_drain(_proc.stderr))  # Puffer leeren, sonst blockiert cloudflared
    os.environ["HANS_PUBLIC_URL"] = url
    log.info("%s aktiv: %s", "Fester Tunnel" if named() else "Schnelltunnel", url)
    return url


async def _stop() -> None:
    global _proc
    if _proc and _proc.returncode is None:
        _proc.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_proc.wait(), 10)
        if _proc.returncode is None:
            _proc.kill()
    _proc = None


class _PublicDNS(AbstractResolver):
    """Löst über öffentliches DNS (Cloudflare DoH) auf. Der lokale Resolver merkt sich oft das
    NXDOMAIN von kurz vor dem Tunnelstart und kennt neue Adressen dann minutenlang nicht –
    Twilio fragt öffentliches DNS, also prüfen wir genauso."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
        async with aiohttp.ClientSession() as s, s.get(
            "https://cloudflare-dns.com/dns-query", params={"name": host, "type": "A"},
            headers={"accept": "application/dns-json"}, timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            answers = [a["data"] for a in (await r.json(content_type=None)).get("Answer", []) if a.get("type") == 1]
        if not answers:
            raise OSError(f"{host} (noch) nicht im öffentlichen DNS")
        return [{"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 0,
                 "flags": socket.AI_NUMERICHOST} for ip in answers]

    async def close(self) -> None:
        pass


async def reachable() -> bool:
    """Ist der Telefon-Server über HANS_PUBLIC_URL von außen erreichbar?"""
    url = os.getenv("HANS_PUBLIC_URL")
    if not url:
        return False
    try:
        connector = aiohttp.TCPConnector(resolver=_PublicDNS(), use_dns_cache=False)
        async with aiohttp.ClientSession(connector=connector) as s, s.get(
            f"{url.rstrip('/')}/calls/health", timeout=aiohttp.ClientTimeout(total=15)
        ) as r:
            return r.status == 200 and await r.text() == "hans"
    except Exception as e:
        log.debug("Tunnel-Prüfung: %s", e)
        return False


async def ensure(port: int) -> bool:
    """Tunnel (neu) aufbauen, falls er nicht läuft oder nicht erreichbar ist."""
    async with _restart_lock:
        if _proc and _proc.returncode is None and await reachable():
            return True
        await _stop()
        for attempt in range(3):
            try:
                await _start(port)
            except Exception as e:
                log.warning("Tunnel-Start fehlgeschlagen (%d/3): %s", attempt + 1, e)
                await _stop()
                await asyncio.sleep(5 * (attempt + 1))
                continue
            # die neue Adresse ist im DNS oft erst nach ein paar Sekunden sichtbar
            for _ in range(10):
                if await reachable():
                    return True
                await asyncio.sleep(3)
            if named() and attempt == 2:
                # Verbindung zu Cloudflare steht – meist fehlt nur der Public Hostname/DNS; weiterlaufen lassen,
                # damit der Tunnel sofort geht, sobald das stimmt (der Wächter prüft weiter)
                log.warning("Fester Tunnel verbunden, aber %s von außen nicht erreichbar – Public Hostname prüfen",
                            os.getenv("HANS_PUBLIC_URL"))
                return False
            log.warning("Tunnel gestartet, aber von außen nicht erreichbar – neuer Versuch")
            await _stop()
        if not named():
            os.environ.pop("HANS_PUBLIC_URL", None)  # zufällige Adresse ist hinfällig
        return False


async def watch(port: int) -> None:
    """Hält den Tunnel am Leben, solange Hans läuft."""
    from agentic_hans.tools import calls

    try:
        while True:
            await asyncio.sleep(CHECK_EVERY)
            if calls.active or calls.pending:
                continue  # ein Neuaufbau würde das laufende Gespräch kappen
            if _proc and _proc.returncode is None and await reachable():
                continue
            await asyncio.sleep(20)  # ein einzelner Fehlversuch (DNS-Abfrage, Zeitüberschreitung) reicht nicht
            if calls.active or calls.pending or (_proc and _proc.returncode is None and await reachable()):
                continue
            log.warning("Tunnel weg oder nicht erreichbar – baue neu auf")
            await ensure(port)
    finally:
        await _stop()
