"""Automatischer Cloudflare-Schnelltunnel, falls keine feste HANS_PUBLIC_URL gesetzt ist.

Startet `cloudflared tunnel --url http://127.0.0.1:<port>`, liest die zufällige
https://….trycloudflare.com-Adresse aus und setzt sie als HANS_PUBLIC_URL (nur im Prozess).
Ein Wächter prüft regelmäßig, ob die Adresse von außen erreichbar ist, und baut den Tunnel
sonst neu auf. Schnelltunnel haben keine Verfügbarkeitsgarantie – für den Dauerbetrieb besser
einen festen Tunnel mit eigener Domain einrichten und HANS_PUBLIC_URL in der .env setzen.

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
    _proc = await asyncio.create_subprocess_exec(
        exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, preexec_fn=_die_with_parent,
    )
    url, registered = None, False
    async with asyncio.timeout(STARTUP_TIMEOUT):
        while not (url and registered):
            line = (await _proc.stderr.readline()).decode(errors="replace")
            if not line:
                raise RuntimeError(f"cloudflared beendet (Code {await _proc.wait()})")
            if m := URL_PATTERN.search(line):
                url = m.group(0)
            registered = registered or "Registered tunnel connection" in line
    asyncio.create_task(_drain(_proc.stderr))  # Puffer leeren, sonst blockiert cloudflared
    os.environ["HANS_PUBLIC_URL"] = url
    log.info("Schnelltunnel aktiv: %s", url)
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
            log.warning("Tunnel gestartet, aber von außen nicht erreichbar – neuer Versuch")
            await _stop()
        os.environ.pop("HANS_PUBLIC_URL", None)
        return False


async def watch(port: int) -> None:
    """Hält den Tunnel am Leben, solange Hans läuft."""
    try:
        while True:
            await asyncio.sleep(CHECK_EVERY)
            if not (_proc and _proc.returncode is None and await reachable()):
                log.warning("Tunnel weg oder nicht erreichbar – baue neu auf")
                await ensure(port)
    finally:
        await _stop()
