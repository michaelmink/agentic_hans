"""Hans' Fähigkeiten – ein Unterordner pro Tool.

Jeder Unterordner ist ein Paket mit
  __init__.py       NAME, available() und TOOLS (Funktionen mit Google-Docstring)
  instructions.md   Verhaltensregeln für diesen Bereich, landen im System-Prompt

Neue Ordner werden automatisch gefunden. Ist ein Tool nicht nutzbar
(available() == False, z. B. fehlender Login), fehlen auch seine Anweisungen im Prompt.
"""

import logging
import pkgutil
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path

from langchain_core.tools import BaseTool, tool

log = logging.getLogger("hans.tools")


@dataclass
class Skill:
    name: str
    tools: list[BaseTool]
    instructions: str


def load() -> list[Skill]:
    skills = []
    for info in pkgutil.iter_modules(__path__):
        if not info.ispkg:
            continue
        mod = import_module(f"{__name__}.{info.name}")
        if not mod.available():
            log.info("Tool %s nicht verfügbar – übersprungen", info.name)
            continue
        instructions = Path(mod.__file__).with_name("instructions.md")
        skills.append(Skill(
            name=mod.NAME,
            tools=[tool(f, parse_docstring=True) for f in mod.TOOLS],
            instructions=instructions.read_text().strip() if instructions.exists() else "",
        ))
    log.info("Aktive Tools: %s", ", ".join(s.name for s in skills) or "keine")
    return skills
