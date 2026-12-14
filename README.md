# agentic_hans
**HANS** – Hilfsbereiter Autonomer Netzwerk-Sklave. Persönlicher Familienassistent mit eigener
WhatsApp-Nummer: versteht Text, Sprachnachrichten, Fotos und PDFs, kennt die Familienkalender,
führt ein Notizbuch und telefoniert im Auftrag.

## Was Hans kann

| Skill | Tools | Beispiel |
|---|---|---|
| 📅 **Kalender** | `list_events` · `create_event` · `update_event` · `delete_event` | „Was steht morgen an?“, „Trag Freitag 15 Uhr Friseur ein“ |
| ⏰ **Erinnerungen** | `set_reminder` · `list_reminders` · `delete_reminder` | „Erinner mich und Janine eine Stunde vor dem Zahnarzt“ |
| 📝 **Notizen & Rezepte** | `add_note` · `search_notes` · `update_note` · `delete_note` | „Die Mützen sind im Keller“, „Wie ging die Lachspizza?“ |
| 💬 **Nachrichten** | `send_message` | „Schreib Janine, dass ich später komme“ |
| 📞 **Telefon** | `call_phone` · `get_call_result` | „Ruf beim Zahnarzt an und mach einen Termin für Joris“, „Ruf mich an“ |
| 💶 **Kosten** | `get_costs` | „Was hast du diesen Monat gekostet?“ |
| 🎙️ **Sprache & Medien** | – (Vorverarbeitung) | Sprachnachricht rein → Sprachnachricht raus; Briefe/Fotos lesen |

**Grenzen, die im Code gelten (nicht nur im Prompt):** antwortet nur `HANS_ALLOWLIST`, schreibt nur in
den eigenen Kalender, Nachrichten/Erinnerungen nur an `HANS_FAMILY_PHONES`, am Telefon mit Fremden nur
„frei/belegt“ statt Kalenderinhalten, keine Not-/Sonderrufnummern, Sende- und Anruflimits.

## Architektur

```mermaid
flowchart LR
    U(["📱 Familie"]) <-->|WhatsApp| GW["whatsapp.py<br/>Gateway"]

    subgraph G ["LangGraph (graph.py) · Gedächtnis pro Chat"]
        direction LR
        PP["preprocess"] --> AG["agent"]
        AG <-->|Tool-Aufrufe| TN["tools"]
        AG --> CP["compact"]
    end

    GW --> PP
    CP --> GW

    STT["Gemini 3.5 Flash-Lite<br/>Transkription"] -.-> PP
    LLM["Claude Haiku 5.5<br/>↳ Fallback Gemini Flash-Lite"] -.-> AG
    TN --- T["Kalender · Erinnerungen · Notizen<br/>Nachrichten · Telefon · Kosten"]
    SEM["Gemini 3.5 Flash-Lite<br/>semantische Suche"] -.-> T
    TTS["Gemini 3.8 Flash TTS<br/>Sprachantwort"] -.-> GW

    T --> CAL[("Google Calendar")]
    T --> TEL["Twilio ⇄ Gemini 3.1 Flash Live<br/>(Cloudflare-Tunnel)"]
    TEL <-->|Anruf| P(["☎️ Praxis / Familie"])
```

- **preprocess** – Sprachnachricht → Text, Foto/PDF → Medienblock
- **agent** – System-Prompt aus `hans.md` + `instructions.md` aller aktiven Tools, letzte 30 Nachrichten
- **tools** – führt Tool-Aufrufe aus, Ergebnis zurück an den agent
- **compact** – ersetzt Fotos/PDFs im Gedächtnis durch Platzhalter, behält die letzten 200 Nachrichten

| Modell | Wofür | Konfiguration |
|---|---|---|
| Claude Haiku 5.5 | Denken, Tool-Auswahl, Antworten, Anrufberichte | `HANS_MODEL` (Fallbacks kommagetrennt) |
| Gemini 3.5 Flash-Lite | Fallback, Transkription, semantische Suche | `HANS_MODEL`, `HANS_TRANSCRIBE`, `HANS_SEARCH_MODEL` |
| Gemini 3.8 Flash TTS | Sprachantworten (OGG/Opus) | `HANS_TTS`, `HANS_TTS_VOICE` |
| Gemini 3.1 Flash Live | Telefongespräche (Audio ⇄ Audio) | `HANS_CALLS_MODEL` |

Den vollständigen Graphen gibt `uv run python -m agentic_hans.graph` als Mermaid aus.

## Aufbau

```
src/agentic_hans/
  hans.md          übergeordneter Prompt: Persönlichkeit, Familie, WhatsApp-Format
  whatsapp.py      Gateway (neonize): Filter, Medien, Antworten, Sprachnachrichten
  graph.py         preprocess → agent ⇄ tools → compact
  llm.py · stt.py · tts.py · semantic.py   Modelle
  usage.py         zählt Tokens → data/usage.jsonl (für get_costs)
  maintenance.py   Gedächtnis aufräumen, nächtliches Backup
  tools/<skill>/   __init__.py (NAME, available(), TOOLS) + instructions.md
deploy/hans.service  systemd-Benutzerdienst
data/              (nicht im Repo) WhatsApp-Sitzung, Gedächtnis, Notizen, Erinnerungen, Mitschriften
```

**Neuer Skill:** Ordner `tools/<name>/` mit `__init__.py` (`NAME`, `available()`, `TOOLS` – Funktionen mit
Google-Docstring) und `instructions.md`. Wird automatisch gefunden; ist `available()` falsch, fehlen Tools
und Anweisungen im Prompt.

## Einrichtung

1. `uv sync`, `.env.example` → `.env` kopieren und ausfüllen (API-Keys, Allowlist, Familie).
2. **Google-Kalender:** In der Cloud Console ein **Dienstkonto** anlegen, JSON-Schlüssel erzeugen und als eine
   Zeile in `GOOGLE_SERVICE_ACCOUNT_JSON` eintragen. Jeden Kalender mit der E-Mail des Dienstkontos teilen
   („Alle Termindetails sehen“, den Hans-Kalender mit „Änderungen an Terminen vornehmen“) und seine ID in
   `HANS_CALENDAR_ALIASES` eintragen. Kein Login, nichts läuft ab.
   (Alternativ OAuth: `uv run python -m agentic_hans.tools.calendar auth` – im Status *Testing* nur 7 Tage gültig.)
3. **Telefon (optional):** Twilio-Konto, eigene Nummer als *Verified Caller ID* (nur ausgehend) oder
   Twilio-Nummer; `TWILIO_*` in die `.env`; `cloudflared` nach `~/.local/bin/`. Ohne `HANS_PUBLIC_URL`
   startet Hans selbst einen Schnelltunnel. Prüfen: `uv run python -m agentic_hans.tools.calls check`
4. **Dienst:** `cp deploy/hans.service ~/.config/systemd/user/ && systemctl --user enable --now hans`,
   `loginctl enable-linger $USER`. Beim ersten Start QR-Code im Log mit Hans' Handy scannen
   (WhatsApp → Verknüpfte Geräte).

## Docker (z. B. Raspberry Pi)

`Dockerfile` + `docker-compose.yml`: läuft als normaler Benutzer, Dateisystem schreibgeschützt außer `data/`
und `backups/`, `.env` nur lesend eingebunden, cloudflared im Image. Braucht ein **64-Bit**-OS (arm64).

```bash
GIT_SHA=$(git rev-parse --short HEAD) docker compose up -d --build
docker compose logs -f          # Logs (beim allerersten Start: QR-Code zum Koppeln)
docker compose down             # stoppen
```

**Umzug:** Auf dem alten Rechner Hans stoppen (`systemctl --user disable --now hans`), dann Repo, `.env`
und `data/` auf den neuen kopieren, dort `mkdir backups` (`data/whatsapp.sqlite3` ist die WhatsApp-Kopplung – nie zwei Hans
gleichzeitig laufen lassen) und dort `docker compose up -d --build`.

## Betrieb

| Befehl | Zweck |
|---|---|
| `systemctl --user restart hans` / `docker compose restart` | neu starten (nach Code- oder `.env`-Änderungen) |
| `journalctl --user -u hans -f` / `docker compose logs -f` | Logs live |
| `uv run python -m agentic_hans.tools.costs [heute\|woche\|monat\|gesamt]` | Kostenübersicht |
| `uv run python -m agentic_hans.maintenance backup` | Backup jetzt (sonst nachts 3:30 nach `~/hans-backups`) |
| `uv run python -m agentic_hans.tools.notes [suche]` · `…tools.reminders` | Notizen / Erinnerungen ansehen |
| `uv run python -m agentic_hans.tools.calendar list\|today\|week` | Kalenderzugriff testen |

Im Chat löscht **/neu** das Gedächtnis.

## Forschung: Agent im Alltag

Hans protokolliert jede Interaktion für eine Fallstudie (lokal in `data/research/`, nicht im Repo):

- `turns.jsonl` – pro Nachricht/Erinnerung/Anruf: Eingabeart, Modelle, Einsprung des Ausweichmodells,
  Tool-Aufrufe (Dauer, Fehler), Kosten, Latenz, Prompt- und Code-Version; Inhalte nur mit `HANS_TRACE_CONTENT=true`
- `feedback.jsonl` – Emoji-Reaktionen auf Hans' Nachrichten (👍/👎/…), im Chat **/fb** *text*, **/tagebuch** *text*

## Ideen

- Mails lesen (Briefe/Fristen → Termin), Kontakte, Fotos an Notizen
- Bestätigung riskanter Aktionen im Code statt im Prompt, Eval-Suite
- Eingehende Anrufe über eine Twilio-Nummer, fester Tunnel mit eigener Domain
- Android-Emulator für Apps wie Schulmanager
