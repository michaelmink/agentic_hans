# agentic_hans
**HANS** – Hilfsbereiter Autonomer Netzwerk-Sklave. Persönlicher Familienassistent mit eigener
WhatsApp-Nummer: versteht Text, Sprachnachrichten, Fotos und PDFs, kennt die Familienkalender,
führt ein Notizbuch und telefoniert im Auftrag.

## Was Hans kann

| Skill | Tools | Beispiel |
|---|---|---|
| 📅 **Kalender** | `list_events` · `create_event` · `update_event` · `delete_event` | „Was steht morgen an?“, „Trag Freitag 15 Uhr Friseur ein“ |
| ⏰ **Erinnerungen** | `set_reminder` · `list_reminders` · `delete_reminder` | „Erinner mich und Anna eine Stunde vor dem Zahnarzt“ |
| 📝 **Notizen & Rezepte** | `add_note` · `search_notes` · `update_note` · `delete_note` | „Die Mützen sind im Keller“, „Wie ging die Lachspizza?“ |
| 🛒 **Einkaufsliste** | `get_shopping_list` · `add_to_shopping_list` · `update_shopping_item` | „Setz Milch und Eier auf die Liste“, „Bei der Milch noch laktosefrei dazu“ |
| 💬 **Nachrichten** | `send_message` | „Schreib Anna, dass ich später komme“ |
| 📞 **Telefon** | `call_phone` · `get_call_result` | „Ruf beim Zahnarzt an und mach einen Kontrolltermin“, „Ruf mich an“ |
| 💶 **Kosten** | `get_costs` | „Was hast du diesen Monat gekostet?“ |
| 🎙️ **Sprache & Medien** | – (Vorverarbeitung) | Sprachnachricht rein → Sprachnachricht raus; Briefe/Fotos lesen |

**Grenzen, die im Code gelten (nicht nur im Prompt):** antwortet nur `HANS_ALLOWLIST`, schreibt nur in
den eigenen Kalender, Nachrichten/Erinnerungen nur an `HANS_FAMILY_PHONES`, Einkaufsliste nur lesen,
ergänzen und Angaben ändern (kein Abhaken/Löschen), am Telefon mit Fremden keine Tools und keine Namen der Familie
(nur bei Terminaufträgen „frei/belegt“ und ein einziger Eintrag), keine Not-/Sonderrufnummern, Sende- und Anruflimits.

## Architektur

### Überblick

```mermaid
flowchart LR
    FAM(["👪 Familie"])
    OUT(["☎️ Praxis · Restaurant<br/>oder Familienmitglied"])

    subgraph HANS ["🤖 Hans"]
        GW["💬 <b>WhatsApp-Gateway</b><br/>Text · Sprachnachrichten<br/>Fotos · PDFs<br/><i>Gemini: Sprache ⇄ Text</i>"]
        AG["🧠 <b>Agent</b><br/>versteht, entscheidet,<br/>ruft Fähigkeiten auf<br/><i>Claude Sonnet 5.6</i>"]
        SK["🧰 <b>Fähigkeiten</b><br/>Kalender · Erinnerungen<br/>Notizen · Einkaufsliste<br/>Nachrichten · Kosten"]
        TEL["📞 <b>Telefon-Brücke</b><br/>führt das Gespräch<br/>in Echtzeit<br/><i>Gemini Live 1</i>"]
    end

    CAL[("Google Kalender")]
    BR[("Bring!")]
    TW["Twilio<br/>Telefonnetz"]

    FAM <-->|WhatsApp| GW
    GW <--> AG
    AG <--> SK
    AG -->|„ruf an …“| TEL
    TEL -.->|Bericht| GW
    SK --> CAL
    SK --> BR
    TEL <--> TW
    TW <-->|Anruf| OUT

    classDef person fill:#fff4d6,stroke:#d9a400,color:#3d2f00
    classDef hans fill:#e3efff,stroke:#3b7dd8,color:#0d2a52
    classDef service fill:#e6f6ea,stroke:#2da44e,color:#0f3d1d
    class FAM,OUT person
    class GW,AG,SK,TEL hans
    class CAL,BR,TW service
```

Hans hat zwei Wege nach außen: den Chat und das Telefon. Kursiv steht in jedem Kasten, welches Modell dort arbeitet.
Gelb sind Menschen, blau ist Hans, grün sind fremde Dienste.

### Eine Nachricht im Chat

```mermaid
flowchart LR
    IN(["📱 Nachricht"]) --> PP["<b>preprocess</b><br/>Sprachnachricht → Text<br/>Foto/PDF → Anhang"]
    PP --> AG["<b>agent</b><br/>Claude liest Prompt und<br/>die letzten 30 Nachrichten"]
    AG <-->|Aufruf / Ergebnis| TN["<b>tools</b><br/>Kalender, Notizen,<br/>Einkaufsliste, Telefon …"]
    AG --> CP["<b>compact</b><br/>Fotos/PDFs raus,<br/>200 Nachrichten behalten"]
    CP --> RE(["💬 Antwort"])

    classDef step fill:#e3efff,stroke:#3b7dd8,color:#0d2a52
    classDef edge fill:#fff4d6,stroke:#d9a400,color:#3d2f00
    class PP,AG,TN,CP step
    class IN,RE edge
```

- **preprocess** – Sprachnachricht → Text, Foto/PDF → Medienblock
- **agent** – System-Prompt aus `hans.md` + `instructions.md` aller aktiven Tools, letzte 30 Nachrichten
- **tools** – führt Tool-Aufrufe aus, Ergebnis zurück an den agent
- **compact** – ersetzt Fotos/PDFs im Gedächtnis durch Platzhalter, behält die letzten 200 Nachrichten

Das Gedächtnis gilt pro Chat (LangGraph-Checkpointer). Den vollständigen Graphen gibt
`uv run python -m agentic_hans.graph` als Mermaid aus.

### Ein Anruf

```mermaid
sequenceDiagram
    autonumber
    actor M as Familie
    participant H as Hans im Chat<br/>(Claude)
    participant B as Telefon-Brücke
    participant G as Gemini Live
    participant T as Twilio
    actor P as Praxis

    M->>H: „Mach einen Zahnarzttermin“
    H->>M: klärt Details, lässt den Anruf bestätigen
    H->>T: Anruf starten (call_phone)
    par während es klingelt
        T->>P: klingelt
    and
        B->>G: Vorstellung vorbereiten
    end
    P->>B: nimmt ab – „Praxis Huber, guten Tag“
    B->>P: Vorstellung, sobald die Praxis ausgeredet hat
    loop Gespräch
        P->>G: spricht
        G->>P: antwortet
        G->>B: Kalender prüfen, Termin eintragen
    end
    G->>B: hang_up nach der Verabschiedung
    B->>H: Mitschrift
    H->>M: 📞 Bericht im Chat
```

- **Wer was macht:** Claude klärt vorher den Auftrag und schreibt nachher den Bericht. Im Gespräch selbst hört,
  entscheidet und spricht Gemini Live allein – mit dem Auftrag als Text und `call_prompt.md` als Verhaltensregeln.
- **Vorstellung:** wird beim Klingeln vorbereitet und beginnt 0,6 s nach dem Gruß des Gegenübers (sagt es nichts:
  nach 1,5 s). Redet das Gegenüber in den ersten 2 s noch weiter, bricht Hans ab, lässt ausreden und beginnt einmal
  von vorn. Bei späteren Unterbrechungen geht Gemini auf das Gesagte ein.
- **Mit Fremden:** Hans kennt nur den Auftrag, nicht die Namen der Familie, und hat keine Tools. Nur wenn der Auftrag
  eine Terminvereinbarung ist (`book_appointment`), darf er „frei/belegt“ prüfen und genau einen Termin eintragen.
  Aufträge des Gegenübers nimmt er nicht an, Absagen richtet er aus.
- **Mit der Familie:** dieselben Tools wie im Chat, dazu die früheren Telefonate mit genau dieser Person nachlesen.
- **Verstummt Hans ohne Anlass** (Gemini bricht bei stiller Leitung ab oder liefert nicht weiter) und bleibt es
  2,5 s still, bekommt er den Anstoß, seinen Satz zu wiederholen.
- **Danach:** Mitschrift (Deutsch), Tonaufnahme und Ablaufprotokoll in `data/calls/`, Zusammenfassung im Chat.
  Bricht die Verbindung zum Sprachmodell ab, legt Hans auf und vermerkt das im Bericht.
- **Ablaufprotokoll:** `.log` neben der Mitschrift, mit Zeitpunkten: wann Hans beginnt, Antwortpause, Unterbrechungen
  (und ob das Gegenüber dabei hörbar war), Lieferlücken, Tool-Aufrufe, Anstöße.
- **Tonaufnahme:** jedes Gespräch als FLAC in Stereo (links das Gegenüber, rechts Hans), gleicher Dateiname wie die
  Mitschrift – zum Nachprüfen, was wirklich gesagt wurde. Abschalten mit `HANS_CALLS_RECORD=false`. Hans weist am
  Telefon nicht darauf hin; für Gespräche mit Dritten ist deren Einwilligung nötig (§ 201 StGB). Aufnahmen sind
  nicht im nächtlichen Backup.
- **Stellschrauben:** Modell (`HANS_CALLS_MODEL`), Stimme (`HANS_TTS_VOICE`), Verhalten (`call_prompt.md`),
  Pausen und Unterbrechungen (Konstanten oben in `tools/calls/server.py`).

### Modelle

| Modell | Wofür | Konfiguration |
|---|---|---|
| Claude Sonnet 5.6 | Denken, Tool-Auswahl, Antworten, Anrufberichte (fester Prompt per Prompt-Caching) | `HANS_MODEL` (Fallbacks kommagetrennt) |
| Claude Haiku 5.5 | erster Fallback | `HANS_MODEL` |
| Gemini 3.5 Flash-Lite | letzter Fallback (anderer Anbieter), semantische Suche | `HANS_MODEL`, `HANS_SEARCH_MODEL` |
| Gemini Transcribe 1 | Sprachnachricht → Text, mit den Namen aus `HANS_FAMILY` als Wortliste | `HANS_TRANSCRIBE` |
| Gemini 3.8 Flash TTS | Sprachantworten (OGG/Opus) | `HANS_TTS`, `HANS_TTS_VOICE` |
| Gemini Live 1 | Telefongespräche (Audio ⇄ Audio) | `HANS_CALLS_MODEL`, `HANS_TTS_VOICE` |

## Aufbau

```
src/agentic_hans/
  hans.md          übergeordneter Prompt: Persönlichkeit, WhatsApp-Format ({owner}/{family} kommen aus HANS_FAMILY)
  whatsapp.py      Gateway (neonize): Filter, Medien, Antworten, Sprachnachrichten
  graph.py         preprocess → agent ⇄ tools → compact
  llm.py · stt.py · tts.py · semantic.py   Modelle
  usage.py         zählt Tokens → data/usage.jsonl (für get_costs)
  maintenance.py   Gedächtnis aufräumen, nächtliches Backup
  tools/<skill>/   __init__.py (NAME, available(), TOOLS) + instructions.md
  tools/calls/     Telefon: server.py (Brücke Twilio ⇄ Gemini Live), audio.py (μ-law ⇄ PCM),
                   tunnel.py (Cloudflare), call_prompt.md (Verhalten am Telefon)
deploy/hans.service  systemd-Benutzerdienst
data/              (nicht im Repo) WhatsApp-Sitzung, Gedächtnis, Notizen, Erinnerungen, Mitschriften
```

**Neuer Skill:** Ordner `tools/<name>/` mit `__init__.py` (`NAME`, `available()`, `TOOLS` – Funktionen mit
Google-Docstring) und `instructions.md`. Wird automatisch gefunden; ist `available()` falsch, fehlen Tools
und Anweisungen im Prompt.

## Einrichtung

1. `uv sync`, `.env.example` → `.env` kopieren und ausfüllen (API-Keys, Allowlist, Familie). Namen und Rollen der Familie
   stehen nur dort (`HANS_FAMILY`), nicht im Code.
2. **Google-Kalender:** In der Cloud Console ein **Dienstkonto** anlegen, JSON-Schlüssel erzeugen und als eine
   Zeile in `GOOGLE_SERVICE_ACCOUNT_JSON` eintragen. Jeden Kalender mit der E-Mail des Dienstkontos teilen
   („Alle Termindetails sehen“, den Hans-Kalender mit „Änderungen an Terminen vornehmen“) und seine ID in
   `HANS_CALENDAR_ALIASES` eintragen. Kein Login, nichts läuft ab.
   (Alternativ OAuth: `uv run python -m agentic_hans.tools.calendar auth` – im Status *Testing* nur 7 Tage gültig.)
3. **Telefon (optional):** Twilio-Konto, eigene Nummer als *Verified Caller ID* (nur ausgehend) oder
   Twilio-Nummer; `TWILIO_*` in die `.env`; `cloudflared` nach `~/.local/bin/` (im Docker-Image schon drin).
   Prüfen: `uv run python -m agentic_hans.tools.calls check`
   - **Fester Tunnel (empfohlen, stabil):** braucht eine Domain, deren DNS bei Cloudflare liegt.
     Cloudflare-Dashboard → *Zero Trust → Networks → Tunnels → Create a tunnel* (Typ *Cloudflared*), Name `hans`,
     das angezeigte **Token** kopieren (nur das Token, die Installationsbefehle überspringen). Unter
     *Public Hostname* `hans.<domain>` → Service `HTTP`, `localhost:8780` anlegen. In die `.env`:
     `CLOUDFLARE_TUNNEL_TOKEN=…` und `HANS_PUBLIC_URL=https://hans.<domain>`. Hans startet und überwacht
     cloudflared selbst; die Adresse bleibt immer gleich, der Twilio-Webhook kann fest eingetragen werden.
   - **Schnelltunnel (ohne Einrichtung):** beides leer lassen – Hans startet einen `trycloudflare.com`-Tunnel
     mit zufälliger, wechselnder Adresse (ohne Verfügbarkeitsgarantie).
4. **Einkaufsliste (optional):** `BRING_EMAIL`/`BRING_PASSWORD` des Bring!-Kontos in die `.env` (bei Google-/Apple-Login
   in der App erst ein Bring!-Passwort setzen), optional `HANS_BRING_LIST` als Standardliste. Nutzt die inoffizielle
   Bring!-API (Paket `bring-api`). Prüfen: `uv run python -m agentic_hans.tools.bring`
5. **Dienst:** `cp deploy/hans.service ~/.config/systemd/user/ && systemctl --user enable --now hans`,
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
  Tool-Aufrufe (Dauer, Fehler), Kosten, Latenz, Prompt- und Code-Version; bei Anrufen zusätzlich die Zeit bis zur
  ersten Silbe, die mittlere Antwortpause und die Zahl der Unterbrechungen, Aussetzer und Anstöße; Inhalte nur
  mit `HANS_TRACE_CONTENT=true`
- `feedback.jsonl` – Emoji-Reaktionen auf Hans' Nachrichten (👍/👎/…), im Chat **/fb** *text*, **/tagebuch** *text*

## Ideen

- Mails lesen (Briefe/Fristen → Termin), Kontakte, Fotos an Notizen
- Bestätigung riskanter Aktionen im Code statt im Prompt, Eval-Suite
- Eingehende Anrufe über eine Twilio-Nummer; damit ginge auch Twilios Region Dublin statt USA (kürzerer Audioweg)
- Telefon: Mailbox erkennen, Gespräch nach einem Verbindungsabbruch wieder aufnehmen
- Android-Emulator für Apps wie Schulmanager
