# OSMINTFrontEnd

Lokale Web-GUI (FastAPI + HTML/CSS/JS) für das **OSMINTCollector**-Backend (`MacroWatcher`, `GeoPolWatcher`, `CountryWatcher`).

## Features
- **Dashboard & Status:** System-, Proxy- und LLM-Status sowie Queue- und Datensatzzähler je Watcher.
- **Neue Videos prüfen (100 % Read-Only):** Nutzt `StatusService.check_new_videos()` über den konfigurierten Proxy, um neue relevante Videos (inkl. Analystenfilter & Country-Shared-Pool) ohne Zustandsänderung anzuzeigen.
- **Pipeline-Läufe & Spezialmodi:** Startet Gesamt- oder Teilläufe im Hintergrund (`full`, `fetch`, `extract`, `report`, `rescan`, `archive`, sowie Country-Spezialmodi `cache-only`, `channels-only`, `backfill-dates`, `regroup-issues`) inkl. optionalem `llm_provider`-Override (`gemini`, `openrouter`, `mock`), Live-Logs und Laufstats.
- **Einzelvideo-Einspeisung:** Speist einzelne oder mehrere YouTube-Links/IDs über `IngestionService.submit()` als `manual_import` ein, ohne Kanäle oder Analysten dauerhaft zu hinterlegen.
- **Video-Evaluierung (Sandbox):** Testet Videos isoliert gegen `MacroWatcher`, `GeoPolWatcher` und `CountryWatcher` (`EvaluationService`, Cache unter `data/eval/`) und bietet 4 wählbare Übernahme-Modi in Produktion.
- **Kanäle & Analysten:** Getrennte CRUD-Verwaltung je Watcher über `CatalogService` (inkl. `@Handle`-Auflösung über Proxy und Hinweis auf abweichende Kanalregeln).
- **Reports:** Direktes Öffnen der generierten HTML- und Markdown-Reports (inkl. `eval_preview.html`) im Browser.

## Übernahme-Optionen aus der Video-Evaluierung (Kurz-Matrix)

Wenn ein Video in der Sandbox evaluiert wurde, stehen je Watcher vier Übernahme-Modi zur Verfügung:

| Option | `macro` | `geopol` | `country` |
| :--- | :--- | :--- | :--- |
| **1. Nur Einzel-Ingestion (`promote`)** | Übernimmt nur die Ergebnisse dieses einen Videos in Produktion (0 extra Tokens); Katalog bleibt unverändert. | Übernimmt nur dieses eine Video; Katalog bleibt unverändert. | Übernimmt nur dieses eine Video; Katalog bleibt unverändert. |
| **2. Host-Kanal (+ optional Video)** | Legt Host-Analyst (`is_host_channel: true`, `host_channels`) **und** verknüpften Kanal (`host_analyst_id`) an → **jede neue Folge** des Kanals wird ausgewertet. | Legt Host-Analyst (`is_host_channel: true`, `host_channels`) **und** Kanal (`host_analyst_id`, `is_host_channel: true`) an → **jede neue Folge** wird ausgewertet. | Aktiviert Kanal direkt (`UC…`-ID) → da ungefiltert, wird ebenfalls **jede neue Folge** ausgewertet. |
| **3. Gast-/Interview-Kanal (+ optional Video)** | Legt nur Kanal (`host_analyst_id: null`) an → künftig werden **nur** Folgen ausgewertet, deren Titel/Beschreibung bekannte Analysten matcht (`SKIPPED_NO_MATCH` sonst). | Wie `macro` (zusätzlich `is_mixed_macro`-Flag optional). | *(Entfällt → bei `country` ohne Analysten-Filter identisch zu Option 2.)* |
| **4. Nur Analyst (+ optional Video)** | Legt Analysten (`is_host_channel: false`, Aliase) an, ohne den Kanal zu abonnieren → Gastauftritte auf **bereits überwachten Kanälen** werden ausgewertet. | Wie `macro`. | *(Nicht unterstützt — `country` hat keine Analysten-Liste.)* |

## Einrichtung (Setup)
Voraussetzung ist eine lokale Kopie des **OSMINTCollector**-Backends (inkl. dort konfigurierter `.env` für LLM-API-Keys und `PROXY_URL`). Standardmäßig sucht `OSMINTFrontEnd` das Backend im benachbarten Verzeichnis `../OSMINTCollector`.

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

Optional kann der Pfad zum Backend über die Umgebungsvariable `OSMINT_BACKEND_ROOT` (oder eine lokale `.env` auf Basis von `.env.example`) überschrieben werden.

## Start
Mit automatischem Öffnen des Browsers (`http://127.0.0.1:8000`):
```powershell
.\start_gui.ps1
```
Oder ohne automatisches Öffnen des Browsers:
```powershell
.\start_gui.ps1 -NoBrowser
```
Alternativ per Batch (`start_gui.bat --no-browser`) oder direkt über `.venv`:
```powershell
.\.venv\Scripts\python.exe run_server.py --no-browser
```

## Tests
```powershell
.\.venv\Scripts\python.exe -m pytest -q
```
