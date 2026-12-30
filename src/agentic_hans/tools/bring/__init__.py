"""Bring!-Einkaufslisten: lesen, Artikel hinzufügen und ihre Angabe ändern – bewusst kein Abhaken/Löschen.

Nutzt die inoffizielle Bring!-API über das Paket bring-api (auch Grundlage der Home-Assistant-Integration).
Login mit E-Mail und Passwort des Bring!-Kontos (BRING_EMAIL, BRING_PASSWORD); bei Google-/Apple-Login
in der App zuerst ein Bring!-Passwort setzen. Standardliste: HANS_BRING_LIST (sonst die erste Liste).

bring-api ist asynchron (aiohttp); die Tools sind synchron und laufen in Threads. Deshalb gehören Sitzung
und Login einer eigenen Ereignisschleife in einem Hintergrund-Thread – einmal einloggen, das Token
erneuert bring-api selbst.

Testen:  uv run python -m agentic_hans.tools.bring [liste]
"""

import asyncio
import logging
import os
import threading

import aiohttp
from bring_api import Bring, BringAuthException, BringException

log = logging.getLogger("hans.bring")

NAME = "Einkaufsliste"
TIMEOUT = 30

_loop: asyncio.AbstractEventLoop | None = None
_bring: Bring | None = None
_lock = threading.Lock()


def _credentials() -> tuple[str | None, str | None]:
    return os.getenv("BRING_EMAIL"), os.getenv("BRING_PASSWORD")


def available() -> bool:
    return all(_credentials())


def _run(coro):
    """Führt eine Bring!-Koroutine in der Hintergrund-Schleife aus und wartet auf das Ergebnis."""
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="bring", daemon=True).start()
    return asyncio.run_coroutine_threadsafe(coro, _loop).result(TIMEOUT)


async def _client() -> Bring:
    global _bring
    if _bring is None:
        email, password = _credentials()
        session = aiohttp.ClientSession()
        bring = Bring(session, email, password)
        try:
            await bring.login()
        except BaseException:
            await session.close()
            raise
        _bring = bring
        log.info("Bei Bring! angemeldet")
    return _bring


async def _lists() -> dict[str, str]:
    """Listenname → UUID."""
    bring = await _client()
    return {lst.name: lst.listUuid for lst in (await bring.load_lists()).lists}


def _pick(lists: dict[str, str], list_name: str | None) -> tuple[str, str] | str:
    """(Name, UUID) der gewünschten Liste oder eine Fehlermeldung für das LLM."""
    if not lists:
        return "Im Bring!-Konto gibt es keine Einkaufsliste."
    label = (list_name or os.getenv("HANS_BRING_LIST") or "").strip()
    wanted = label.lower()
    if not wanted:
        name = next(iter(lists))
        return name, lists[name]
    for name, uuid in lists.items():
        if name.lower() == wanted:
            return name, uuid
    matches = [(n, u) for n, u in lists.items() if wanted in n.lower()]
    if len(matches) == 1:
        return matches[0]
    return f"Liste „{label}“ nicht gefunden. Vorhandene Listen: {', '.join(lists)}."


def _item(name: str, spec: str) -> str:
    return f"{name} ({spec})" if spec else name


async def _get(list_name: str | None) -> str:
    lists = await _lists()
    picked = _pick(lists, list_name)
    if isinstance(picked, str):
        return picked
    name, uuid = picked
    items = (await (await _client()).get_list(uuid)).items.purchase
    body = "\n".join(f"- {_item(i.itemId, i.specification)}" for i in items) if items else "(leer)"
    others = [n for n in lists if n != name]
    tail = f"\nWeitere Listen: {', '.join(others)}" if others else ""
    return f"Einkaufsliste „{name}“:\n{body}{tail}"


async def _add(items: list[str], list_name: str | None) -> str:
    lists = await _lists()
    picked = _pick(lists, list_name)
    if isinstance(picked, str):
        return picked
    name, uuid = picked
    bring = await _client()
    present = {i.itemId.lower(): _item(i.itemId, i.specification)
               for i in (await bring.get_list(uuid)).items.purchase}
    added, skipped, seen = [], [], set()
    for raw in items:
        item, _, spec = raw.partition(":")
        item, spec = item.strip(), spec.strip()
        if not item or item.lower() in seen:
            continue
        seen.add(item.lower())
        if item.lower() in present:
            # nicht überschreiben – sonst ginge z. B. die Mengenangabe eines anderen verloren
            skipped.append(present[item.lower()])
            continue
        await bring.save_item(uuid, item, spec)
        added.append(_item(item, spec))
    log.info("Bring! %s: hinzugefügt %s, schon drauf %s", name, added, skipped)
    parts = []
    if added:
        parts.append(f"Auf „{name}“ gesetzt: {', '.join(added)}.")
    if skipped:
        parts.append(f"Stand schon drauf (unverändert): {', '.join(skipped)}.")
    return " ".join(parts) or "Keine Artikel angegeben."


async def _update(item: str, specification: str, list_name: str | None) -> str:
    lists = await _lists()
    picked = _pick(lists, list_name)
    if isinstance(picked, str):
        return picked
    name, uuid = picked
    bring = await _client()
    purchase = (await bring.get_list(uuid)).items.purchase
    found = next((i for i in purchase if i.itemId.lower() == item.strip().lower()), None)
    if found is None:
        on_list = ", ".join(i.itemId for i in purchase) or "nichts"
        return f"„{item}“ steht nicht auf „{name}“ (drauf: {on_list}). Zum Hinzufügen add_to_shopping_list nutzen."
    spec = specification.strip()
    before = _item(found.itemId, found.specification)
    await bring.update_item(uuid, found.itemId, spec, found.uuid)
    log.info("Bring! %s: %s → %r", name, found.itemId, spec)
    return f"Auf „{name}“ geändert: {before} → {_item(found.itemId, spec)}."


def _call(coro, what: str) -> str:
    global _bring
    try:
        return _run(coro)
    except BringAuthException:
        log.exception("Bring!-Login fehlgeschlagen")
        _bring = None
        return "Anmeldung bei Bring! fehlgeschlagen (Zugangsdaten prüfen)."
    except (BringException, aiohttp.ClientError, TimeoutError) as e:
        log.exception("Bring! %s fehlgeschlagen", what)
        return f"Bring! ist gerade nicht erreichbar ({type(e).__name__}). Bitte später nochmal versuchen."


def get_shopping_list(list_name: str | None = None) -> str:
    """Zeigt, was auf einer Bring!-Einkaufsliste steht, und nennt die übrigen Listen.

    Args:
        list_name: Name der Liste, z. B. "Zuhause" oder "Drogerie". Leer = Standardliste.
    """
    return _call(_get(list_name), "Liste lesen")


def add_to_shopping_list(items: list[str], list_name: str | None = None) -> str:
    """Setzt Artikel auf eine Bring!-Einkaufsliste. Was schon draufsteht, bleibt unverändert.

    Args:
        items: Je Eintrag ein Artikel, kurz wie in Bring!, optional mit Angabe nach Doppelpunkt,
            z. B. ["Milch: 2 Liter", "Äpfel", "Brot: Vollkorn"].
        list_name: Name der Liste, z. B. "Zuhause" oder "Drogerie". Leer = Standardliste.
    """
    return _call(_add(items, list_name), "Artikel hinzufügen")


def update_shopping_item(item: str, specification: str, list_name: str | None = None) -> str:
    """Ändert die Angabe (Menge, Sorte, Marke, Hinweis) eines Artikels, der schon auf der Bring!-Liste steht.

    Die Angabe wird ersetzt. Zum Ergänzen die bisherige Angabe übernehmen und das Neue anhängen.

    Args:
        item: Artikelname genau wie auf der Liste, z. B. "Milch".
        specification: Neue vollständige Angabe, z. B. "2 Liter, laktosefrei". Leer = Angabe entfernen.
        list_name: Name der Liste, z. B. "Zuhause" oder "Drogerie". Leer = Standardliste.
    """
    return _call(_update(item, specification, list_name), "Artikel ändern")


TOOLS = [get_shopping_list, add_to_shopping_list, update_shopping_item]
