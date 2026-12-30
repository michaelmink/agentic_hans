"""Kostenübersicht: Anthropic, Google (selbst mitgezählt, siehe usage.py) und Twilio (laut Twilio-API).

Testen:  uv run python -m agentic_hans.tools.costs [heute|woche|monat|gesamt]
"""

import logging
import math
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Literal

from agentic_hans import usage
from agentic_hans.config import TZ

log = logging.getLogger("hans.costs")

NAME = "Kosten"
Period = Literal["heute", "woche", "monat", "gesamt"]


def available() -> bool:
    return True


def _since(period: str) -> datetime | None:
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return {"heute": today, "woche": today - timedelta(days=today.weekday()),
            "monat": today.replace(day=1)}.get(period)


def _usd(x: float) -> str:
    return f"{x:.2f} $" if x >= 0.01 or x == 0 else f"{x * 100:.2f} US-Cent"


def _models(since: datetime | None) -> list[str]:
    rows = usage.entries(since)
    if not rows:
        return ["KI-Modelle: noch kein Verbrauch erfasst (Zählung läuft seit 07.12.2026)."]
    lines = []
    for provider in ("Anthropic", "Google"):
        mine = [r for r in rows if r["provider"] == provider]
        if not mine:
            continue
        by_purpose: dict[str, float] = defaultdict(float)
        unknown = set()
        for r in mine:
            if r["usd"] is None:
                unknown.add(r["model"])
            by_purpose[r["purpose"]] += r["usd"] or 0.0
        total = sum(by_purpose.values())
        head = f"{provider}: {_usd(total)} ({len(mine)} Aufrufe)"
        if provider == "Google" and not usage.GEMINI_PAID:
            head = f"Google: 0 $ – Free Tier (im bezahlten Tarif wären es {_usd(total)}, {len(mine)} Aufrufe)"
        lines.append(head)
        lines += [f"  • {p}: {_usd(v)}" for p, v in sorted(by_purpose.items(), key=lambda kv: -kv[1])]
        if unknown:
            lines.append(f"  (ohne Preis in der Tabelle: {', '.join(sorted(unknown))})")
    return lines


def _twilio(since: datetime | None) -> list[str]:
    from agentic_hans.tools import calls

    sid, token, _, _ = calls._env()
    if not (sid and token):
        return []
    client = calls.twilio_client()
    total, estimated, n, seconds = 0.0, 0.0, 0, 0
    rates: dict[str, float] = {}
    for c in client.calls.list(start_time_after=since, limit=200) if since else client.calls.list(limit=200):
        n += 1
        seconds += int(c.duration or 0)
        if c.price is not None:
            total += abs(float(c.price))
            continue
        # Twilio rechnet erst mit Verzögerung ab → Schätzung über die Minutenpreise (angefangene Minute zählt)
        if c.to not in rates:
            try:
                prices = client.pricing.v2.voice.numbers(c.to).fetch().outbound_call_prices
                own = next((p for p in prices if "49" in p["origination_prefixes"]), prices[0])
                rates[c.to] = float(own["current_price"])
            except Exception as e:
                log.warning("Twilio-Preis für %s nicht abrufbar: %s", c.to, e)
                rates[c.to] = 0.0
        estimated += math.ceil(int(c.duration or 0) / 60) * rates[c.to]
    balance = client.api.accounts(sid).balance.fetch()
    line = f"Twilio: {_usd(total + estimated)} ({n} Anrufe, {seconds // 60} min {seconds % 60} s)"
    if estimated:
        line += f" – davon {_usd(estimated)} geschätzt, Twilio hat noch nicht abgerechnet"
    return [line, f"  • Guthaben: {float(balance.balance):.2f} {balance.currency}"]


def get_costs(period: Period = "monat") -> str:
    """Kosten von Hans aufgeschlüsselt nach Anbieter (Anthropic, Google, Twilio) und Zweck.

    Args:
        period: Zeitraum: "heute", "woche" (seit Montag), "monat" (seit dem 1.) oder "gesamt".
    """
    since = _since(period)
    lines = [f"Zeitraum: {period}" + (f" (seit {since:%d.%m.%Y})" if since else "")]
    lines += _models(since)
    try:
        lines += _twilio(since)
    except Exception as e:
        lines.append(f"Twilio: nicht abrufbar ({str(e)[:100]})")
    lines.append("Anthropic/Google: selbst mitgezählt und mit Listenpreisen hochgerechnet; Twilio laut Twilio.")
    return "\n".join(lines)


TOOLS = [get_costs]
