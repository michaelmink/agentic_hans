"""Verbrauch und Kosten der KI-Modelle mitzählen.

Weder Anthropic (Kosten-API nur mit Admin-Key) noch der Gemini-Key liefern Kosten per API.
Darum zählt Hans jeden Modellaufruf selbst (Tokens laut Antwort des Anbieters) und rechnet
mit der Preistabelle unten hoch. Ablage: data/usage.jsonl, eine Zeile pro Aufruf.

Gemini im Free Tier (HANS_GEMINI_PAID=false, Standard) kostet nichts; die Beträge zeigen dann,
was es im bezahlten Tarif kosten würde.
"""

import json
import logging
import os
import threading
from datetime import datetime
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from agentic_hans.config import DATA_DIR, TZ

log = logging.getLogger("hans.usage")

USAGE_FILE = DATA_DIR / "usage.jsonl"
GEMINI_PAID = os.getenv("HANS_GEMINI_PAID", "false").lower() in ("1", "true", "ja", "yes")

# USD pro 1 Mio. Tokens (Stand 22.12.2026)
# Quellen: platform.claude.com/docs/en/about-claude/pricing, ai.google.dev/gemini-api/docs/pricing
PRICES: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50},  # bis 100k Tokens Prompt
    "claude-haiku-4-5": {"in": 1.00, "out": 5.00},
    "claude-sonnet-5-6": {"in": 2.00, "in_cache_read": 0.10, "out": 10.00},
    "claude-sonnet-5-5": {"in": 2.00, "in_cache_read": 0.10, "out": 10.00},
    "claude-sonnet-5": {"in": 2.00, "out": 10.00},
    "claude-opus-5-6": {"in": 4.00, "in_cache_read": 0.20, "out": 20.00},
    "claude-opus-5-5": {"in": 4.00, "in_cache_read": 0.20, "out": 20.00},
    "gemini-3.5-flash-lite": {"in": 0.30, "in_audio": 0.30, "out": 2.50},
    "gemini-3.8-flash-tts": {"in": 0.50, "out_audio": 9.00},  # ab 01.01.2027: 1,00 / 18,00
    "gemini-3.1-flash-live-preview": {"in": 0.75, "in_audio": 3.00, "out": 4.50, "out_audio": 12.00},
    "gemini-live-1": {"in": 0.75, "in_audio": 3.00, "out": 4.50, "out_audio": 12.00},
    "gemini-transcribe-1": {"in": 1.25, "in_audio": 1.25, "out": 7.50},
}

_lock = threading.Lock()


def provider_of(model: str) -> str:
    return "Anthropic" if model.startswith("claude") else "Google" if model.startswith("gemini") else "?"


def _price(model: str) -> dict[str, float] | None:
    # Modellnamen kommen teils mit Datum/Präfix zurück (claude-haiku-4-5-20251001, models/gemini-…)
    model = model.removeprefix("models/")
    return next((p for name, p in sorted(PRICES.items(), key=lambda kv: -len(kv[0])) if model.startswith(name)), None)


def cost(model: str, tokens: dict[str, int]) -> float | None:
    price = _price(model)
    if price is None:
        return None
    total = 0.0
    # Prompt-Cache (Claude): Schreiben 1,25×, Lesen standardmäßig 0,1× des Eingabepreises
    defaults = {"in_cache_write": price["in"] * 1.25, "in_cache_read": price["in"] * 0.1} if "in" in price else {}
    for kind, n in tokens.items():
        rate = price.get(kind, defaults.get(kind, price.get(kind.split("_")[0], 0.0)))
        total += n * rate / 1_000_000
    return total


def record(purpose: str, model: str, tokens: dict[str, int]) -> None:
    """tokens: in, in_cache_read, in_cache_write, out, in_audio, out_audio (fehlende Arten = 0)."""
    tokens = {k: int(v) for k, v in tokens.items() if v}
    if not tokens:
        return
    entry = {
        "ts": datetime.now(TZ).isoformat(timespec="seconds"),
        "purpose": purpose,
        "provider": provider_of(model),
        "model": model.removeprefix("models/"),
        "tokens": tokens,
        "usd": cost(model, tokens),
    }
    from agentic_hans import trace

    trace.note_model(entry["model"], entry["usd"])
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _lock, USAGE_FILE.open("a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        log.warning("Verbrauch nicht gespeichert: %s", e)


def record_gemini(purpose: str, model: str, usage: Any) -> None:
    """usage_metadata aus dem google-genai-SDK (generate_content oder Live) erfassen."""
    if usage is None:
        return
    tokens: dict[str, int] = {}
    for details, prefix in ((usage.prompt_tokens_details, "in"),
                            (getattr(usage, "response_tokens_details", None)
                             or getattr(usage, "candidates_tokens_details", None), "out")):
        for d in details or []:
            key = f"{prefix}_audio" if d.modality and d.modality.name == "AUDIO" else prefix
            tokens[key] = tokens.get(key, 0) + (d.token_count or 0)
    if not tokens:  # ohne Aufschlüsselung nur die Summen
        tokens = {"in": usage.prompt_token_count or 0,
                  "out": getattr(usage, "candidates_token_count", None) or getattr(usage, "response_token_count", 0) or 0}
    tokens["out"] = tokens.get("out", 0) + (getattr(usage, "thoughts_token_count", None) or 0)
    record(purpose, model, tokens)


def record_interaction(purpose: str, model: str, usage: Any) -> None:
    """usage aus der Interactions-Schnittstelle des google-genai-SDK erfassen (z. B. gemini-transcribe-1)."""
    if usage is None:
        return
    tokens = {"out": usage.total_output_tokens or 0}
    for m in usage.input_tokens_by_modality or []:
        key = "in_audio" if str(m.modality).lower().endswith("audio") else "in"
        tokens[key] = tokens.get(key, 0) + (m.tokens or 0)
    record(purpose, model, tokens)


class Tracker(BaseCallbackHandler):
    """LangChain-Callback: erfasst den Verbrauch jedes Chat-Modell-Aufrufs."""

    def __init__(self, purpose: str):
        self.purpose = purpose

    def on_llm_end(self, response, **kwargs) -> None:
        for gens in response.generations:
            for gen in gens:
                msg = getattr(gen, "message", None)
                usage = getattr(msg, "usage_metadata", None)
                if not usage:
                    continue
                model = (msg.response_metadata or {}).get("model_name") or (msg.response_metadata or {}).get("model", "?")
                # input_tokens enthält bei Claude auch die Cache-Tokens – getrennt bepreisen
                details = usage.get("input_token_details") or {}
                read = details.get("cache_read") or 0
                # langchain-anthropic meldet Cache-Schreibvorgänge je nach TTL unter ephemeral_5m/1h_input_tokens
                write = (details.get("cache_creation") or 0) + sum(
                    v or 0 for k, v in details.items() if k.startswith("ephemeral_"))
                record(self.purpose, model, {"in": usage.get("input_tokens", 0) - read - write,
                                             "in_cache_read": read, "in_cache_write": write,
                                             "out": usage.get("output_tokens", 0)})


def entries(since: datetime | None = None) -> list[dict]:
    if not USAGE_FILE.exists():
        return []
    rows = []
    for line in USAGE_FILE.read_text().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if since is None or datetime.fromisoformat(row["ts"]) >= since:
            rows.append(row)
    return rows
