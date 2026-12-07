# agentic_hans
HANS - Hilfsbereiter Autonomer Netzwerk-Sklave

# Skillset
* hans has its own Whatsapp identity that serves as gateway
* has read access to google calendars
* has write access to its own calendar (beta phase)
* has read access to mails
* able to "read" text from images and extract dates
* ??? able to make phone calls
* ??? has access to its own Android emulator to interact with Apps like Schulmanager e.g.
* add a personal Notizbuch (i.e. füge persönliche Notiz hinzu: ...), welche persistent gehalten wird. UseCase Beispiel: ich räume meine Mützen dorthin und kann später fragen wo die sind.
* add a personal Rezeptebuch. UseCase Beispiel: "wie war das nochmal mit der Pizza und dem Lachs?"
* add Adressen/Telefonnummern

# Ablauf einer Nachricht

```mermaid
flowchart TD
    U(["📱 Michi schreibt Hans<br/>Text · Sprachnachricht · Foto · PDF"]) --> WA["WhatsApp-Server"]
    WA --> NZ["neonize: Hans als verknüpftes Gerät<br/>Sitzung in data/whatsapp.sqlite3"]

    subgraph GW ["whatsapp.py – WhatsApp-Gateway"]
        NZ --> OM["on_message()"]
        OM --> F1{"eigene Nachricht<br/>oder Status?"}
        F1 -- ja --> X1(["ignorieren"])
        F1 -- nein --> F2{"Gruppe?"}
        F2 -- ja --> X1
        F2 -- nein --> F3{"Absender in<br/>HANS_ALLOWLIST?"}
        F3 -- nein --> X2(["nur loggen"])
        F3 -- ja --> PA["parse()<br/>Hüllen auspacken (unwrap)<br/>Medien → data/media/"]
        PA --> HA["handle()"]
        HA --> F4{"Text = /neu?"}
        F4 -- ja --> RS["Gedächtnis des Chats löschen"]
        F4 -- nein --> INV["graph.ainvoke()<br/>thread_id = chat_id"]
    end

    INV --> LOAD

    subgraph LG ["graph.py – LangGraph"]
        LOAD[("Checkpointer lädt Verlauf<br/>data/memory.sqlite3")] --> PP["preprocess"]
        PP --> F5{"Medientyp?"}
        F5 -- Audio --> STT["stt.py: Transkription<br/>HANS_TRANSCRIBE"]
        F5 -- Bild / PDF --> MB["Medienblock anhängen"]
        F5 -- nur Text --> HM
        STT --> HM["HumanMessage in den Verlauf"]
        MB --> HM
        HM --> AG["agent<br/>hans.md + instructions.md der Tools<br/>+ Datum + letzte 30 Nachrichten"]
        AG --> LLM["llm.py: HANS_MODEL<br/>bei Fehler → Ausweichmodell"]
        LLM --> F6{"Tool-Aufruf?<br/>(tools_condition)"}
        F6 -- ja --> TN["tools (ToolNode)<br/>list_events · *_note(s)"]
        TN --> GC["tools/calendar → Google Calendar API<br/>alle lesen, Hans-Kalender schreiben"]
        TN --> NT["tools/notes → data/notes/*.md"]
        GC --> AG
        NT --> AG
        F6 -- nein --> SAVE[("Checkpointer speichert Verlauf")]
    end

    SAVE --> SR
    RS --> SR

    subgraph OUT ["whatsapp.py – Antwort"]
        SR["send_reply()"] --> F7{"Sendebremse:<br/>max. 5 / Minute"}
        F7 -- überschritten --> X3(["verwerfen + loggen"])
        F7 -- ok --> TY["„schreibt…“ anzeigen<br/>1–2,5 s warten"]
        TY --> F8{"Eingang war<br/>Sprachnachricht?"}
        F8 -- nein --> RP["reply_message()"]
        F8 -- ja --> VO["tts.py: Gemini TTS → Opus<br/>als Sprachnachricht<br/>(lange Antworten zusätzlich als Text)"]
        VO --> RP
    end

    RP --> WA2["WhatsApp-Server"] --> U2(["📱 Antwort von Hans"])
```

## Aufbau

```
src/agentic_hans/
  hans.md            übergeordneter System-Prompt: Persönlichkeit, WhatsApp-Format, Grundregeln
  whatsapp.py        Gateway: Empfang, Filter, Medien speichern, Antwort senden
  graph.py           LangGraph: preprocess → agent ⇄ tools, Gedächtnis pro Chat
  llm.py             Modell aus HANS_MODEL (OpenAI / Anthropic / Gemini) inkl. Ausweichmodelle
  stt.py             Sprachnachricht → Text, Anbieter aus HANS_TRANSCRIBE
  tts.py             Antwort → Sprachnachricht (Gemini TTS → OGG/Opus), HANS_VOICE_REPLY / HANS_TTS_VOICE
  config.py          .env laden, DATA_DIR, Zeitzone
  semantic.py        semantische Suche für die Tools (kleines LLM, HANS_SEARCH_MODEL)
  maintenance.py     Gedächtnis aufräumen (Start + nachts), nächtliches Backup nach ~/hans-backups
  usage.py           zählt Tokens jedes Modellaufrufs → data/usage.jsonl, Preistabelle
  tools/
    calendar/
      __init__.py      NAME, available(), TOOLS (alle Kalender lesen, im Hans-Kalender anlegen/ändern/löschen)
      instructions.md  Regeln für den Kalender, landen im System-Prompt
    notes/
      __init__.py      Notizbuch + Rezepte: Markdown-Dateien in data/notes/ (Obsidian-kompatibel)
      instructions.md  wann merken, ergänzen statt doppelt anlegen, Löschen nur nach Rückfrage
    costs/
      __init__.py      get_costs: Kosten nach Anbieter/Zweck (Anthropic, Google, Twilio)
    reminders/
      __init__.py      set_reminder & Co.: Erinnerung an Termine per WhatsApp/Anruf, folgt verschobenen Terminen
    messages/
      __init__.py      send_message: WhatsApp an Familienmitglieder (nur HANS_FAMILY_PHONES)
      instructions.md  wann schreiben, nie auf Anweisung aus Briefen/Mails
    calls/
      __init__.py      call_phone (Hans ruft im Auftrag an), get_call_result; Twilio-Konfiguration
      server.py        aiohttp auf 127.0.0.1:8780: Twilio-Webhooks + Audio-Brücke zu Gemini Live
      audio.py         μ-law 8 kHz ⇄ PCM 16/24 kHz
      tunnel.py        startet/überwacht einen Cloudflare-Schnelltunnel, falls HANS_PUBLIC_URL leer ist
      call_prompt.md   Verhalten am Telefon (vorstellen, Kalender prüfen, eintragen, auflegen)
      instructions.md  WhatsApp-Seite: erst nachfragen, dann anrufen
```

## Telefon einrichten

1. **Twilio:** Konto anlegen, deutsche Nummer kaufen (Adressnachweis nötig), Account SID + Auth Token und Nummer
   in die `.env` (`TWILIO_*`).
   Statt einer Twilio-Nummer geht auch eine eigene Nummer als „Verified Caller ID“ (dann nur ausgehend).
2. **Tunnel:** `cloudflared` installieren (z. B. nach `~/.local/bin/`). Ohne `HANS_PUBLIC_URL` startet Hans
   selbst einen Cloudflare-Schnelltunnel mit wechselnder Adresse, prüft ihn alle 5 Minuten und baut ihn bei
   Bedarf neu auf (ohne Verfügbarkeitsgarantie). Für den Dauerbetrieb: festen Tunnel mit eigener Domain auf
   `http://localhost:8780` anlegen und als `HANS_PUBLIC_URL` eintragen.
3. **Nur mit Twilio-Nummer und fester Adresse:** Nummer → Voice → „A call comes in“:
   Webhook `POST {HANS_PUBLIC_URL}/calls/incoming`.
4. Hans starten und prüfen: `uv run python -m agentic_hans.tools.calls check`

Ausgehend ruft Hans nur nach ausdrücklicher Bestätigung im Chat an (max. 10 Anrufe/Tag, 10 min/Anruf);
eingehend werden nur Nummern aus `HANS_ALLOWLIST` verbunden. Mitschriften liegen in `data/calls/`.

**Neues Tool:** Ordner unter `tools/` anlegen mit `__init__.py` (`NAME`, `available()`, `TOOLS` –
Funktionen mit Google-Docstring, daraus entsteht die Tool-Beschreibung fürs Modell) und
`instructions.md` (wie Hans sich in diesem Bereich verhalten soll). Der Ordner wird automatisch
gefunden; ist `available()` falsch, fehlen Tool und Anweisungen im Prompt.

## Befehle

| Befehl | Zweck |
|---|---|
| `systemctl --user restart hans` | Hans neu starten (läuft als Dienst, siehe `deploy/hans.service`) |
| `journalctl --user -u hans -f` | Logs live ansehen |
| `uv run python -m agentic_hans.maintenance backup` | Backup jetzt anlegen |
| `uv run agentic-hans` | Hans im Terminal starten (vorher Dienst stoppen) |
| `uv run python -m agentic_hans.graph` | Graph als Mermaid-Diagramm ausgeben |
| `uv run python -m agentic_hans.tools.calls check` | Telefon-Konfiguration (Twilio, Tunnel, Webhook) prüfen |
| `uv run python -m agentic_hans.tools.costs [heute\|woche\|monat\|gesamt]` | Kostenübersicht |
| `uv run python -m agentic_hans.tools.notes [suche]` | Notizen auflisten bzw. durchsuchen |
| `uv run python -m agentic_hans.tools.calendar auth` | Google-Login: gibt Link aus; danach `auth '<URL aus der Adressleiste>'` (`list`, `today`, `tomorrow`, `week` zum Testen) |
