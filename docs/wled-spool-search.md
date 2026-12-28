# WLED-Spulensuche (Filament-Suche → LEDs am Lagerort)

Diese Erweiterung verbindet die **Filament-Suche** (Spool Inventory) mit WLED:
Während du im Filament-Reiter nach Spulen suchst, leuchten die gefundenen
Spulen auf den WLED-Streifen an ihrem Lagerort auf direkt über
vorhandene WLED-Controller.

Die Druckerstatus-Presets der bestehenden WLED-Integration bleiben erhalten:
Die Spulensuche steuert nur die WLED-Segmente der konfigurierten Regale an.

## 1. WLED vorbereiten

Für jedes Regal brauchst du einen **WLED-Controller** oder ein **festes
WLED-Segment** auf einem gemeinsam genutzten Controller:

- **Eigener Controller pro Regal:** Standard-Segment `0` verwenden, die LEDs
  des Regals beginnen bei LED 0.
- **Gemeinsamer Controller:** In WLED pro Regal ein eigenes Segment anlegen
  (z. B. Segment 0 = Regal 1, Segment 1 = Regal 2). Die Segment-ID trägst du in
  Bambuddy ein. Andere Segmente (z. B. für Druckerstatus) werden nicht
  verändert.
- Das Segment muss genau so viele LEDs umfassen wie das Regal:
  `Reihen × Spalten × Pixel pro Spule` (höchstens 300 LEDs pro Regal).
- Verkabelung/LED-Zuordnung: **zeilenweise im Zickzack ab oben links** – Reihe 1
  von links nach rechts, Reihe 2 von rechts nach links, Reihe 3 wieder von
  links nach rechts usw. Eine Spule belegt `Pixel pro Spule` aufeinander
  folgende LEDs.
- Segment-Funktionen wie Gruppierung, Abstand, Umkehren (Reverse) oder
  Spiegelung werden von WLED auf die Indizes angerechnet; die Zuordnung in
  Bambuddy geht von der einfachen 1:1-Belegung aus.

Beispiel mit dem Standardraster (4 Reihen × 5 Spalten × 2 Pixel = 40 LEDs):

```text
Reihe 1:  Spule(1,1) Spule(1,2) Spule(1,3) Spule(1,4) Spule(1,5)   → LEDs 0–9
Reihe 2:  Spule(2,5) Spule(2,4) Spule(2,3) Spule(2,2) Spule(2,1)   → LEDs 10–19
Reihe 3:  Spule(3,1) Spule(3,2) Spule(3,3) Spule(3,4) Spule(3,5)   → LEDs 20–29
Reihe 4:  Spule(4,5) Spule(4,4) Spule(4,3) Spule(4,2) Spule(4,1)   → LEDs 30–39
```

`Billy-01 Row 2 Col 5` liegt damit auf LED 10 und 11 (0-basiert),
`Billy-01 Row 4 Col 1` auf LED 38 und 39.

> **Hinweis:** WLED muss netzwerkseitig von Bambuddy erreichbar sein
> (IP-Adresse oder auflösbarer Hostname, `http://` oder `https://`, keine
> Zugangsdaten in der URL und keine `.local`-Adresse in Docker-Umgebungen).

## 2. Bambuddy konfigurieren

1. **Einstellungen → WLED → Spulensuche-Hervorhebung** öffnen.
2. **Spulensuche-Hervorhebung aktivieren** anhaken.
3. **Lagerort-Format** prüfen (Standard: `{shelf} Row {row} Col {col}`).
   Die Platzhalter `{shelf}`, `{row}` und `{col}` müssen jeweils genau einmal
   vorkommen; Reihenfolge, Trennzeichen und fester Text sind frei. Beispiele:
   - `{shelf} Row {row} Col {col}` → `Billy-01 Row 4 Col 1`
   - `{shelf}/{row}/{col}` → `Billy-01/4/1`
   - `Regal {shelf} Reihe {row} Spalte {col}` → `Regal Billy-01 Reihe 4 Spalte 1`
   - `{row}-{col}@{shelf}` → `4-1@Billy-01`
   Groß-/Kleinschreibung und zusätzliche Leerzeichen im Lagerort sind egal.
4. **Helligkeit**, **Hervorhebungsfarbe**, **Pulsieren** und optional
   **Spulenfarbe verwenden** einstellen. Ist „Spulenfarbe verwenden“ aktiv,
   leuchtet jede Spule in ihrer eigenen Filamentfarbe (`rgba` aus Bambuddy),
   sonst in der Hervorhebungsfarbe.
5. Bis zu **4 Regale** anlegen: Name (muss dem Regal-Präfix im Lagerort
   entsprechen, z. B. `Billy-01`), WLED-URL, WLED-Segment, Reihen, Spalten,
   Pixel pro Spule. Mit **Verbindung testen** prüft man die URL; WLED meldet
   Name, Version und LED-Anzahl zurück.
6. **Speichern**.

Die Spulen brauchen einen passenden **Lagerort** im Freitextfeld
`storage_location` (Spule bearbeiten → Lagerort), z. B.
`Billy-01 Row 2 Col 5`. Fehlt der Lagerort, passt das Format nicht oder liegt
Reihe/Spalte außerhalb des Regalrasters, wird die Spule nicht markiert.

## 3. Verhalten bei der Suche

- Sobald im **Filament**-Reiter etwas in das Suchfeld eingegeben wird, schickt
  die Seite die Trefferliste (inkl. aktiv gesetzter Filter-Chips) an Bambuddy.
- Passende Spulen leuchten auf dem LED-Streifen ihres Regals in der
  konfigurierten Farbe bzw. Spulenfarbe. Mit Pulsieren blendet die Helligkeit
  periodisch zwischen 28 % und 100 % (Periode 1,6 s) – wie bei BuddySearch.
- Wird die Suche geleert, liefert sie keine Treffer oder wird die Seite
  verlassen, werden die Regal-Segmente wieder freigegeben
  (`frz: false`); der zuvor in WLED eingestellte Effekt bzw. das
  Druckerstatus-Preset läuft weiter.
- War der WLED-Controller aus, schaltet Bambuddy ihn für die Hervorhebung ein
  (`on: true`). Nach dem Ende der Suche bleibt er eingeschaltet.
- Nur Regale mit mindestens einem Treffer werden angefasst; andere Segmente
  auf demselben Controller bleiben unverändert.
- Eine leere Suche (ohne Suchtext) markiert nichts, auch wenn Filter gesetzt
  sind.

## 4. REST-API

Alle Endpunkte liegen unter `/api/v1/inventory/wled-search`.

| Methode | Pfad | Berechtigung | Beschreibung |
| --- | --- | --- | --- |
| GET | `/config` | `printers:update` | Gespeicherte Konfiguration lesen |
| PUT | `/config` | `printers:update` | Konfiguration speichern und sofort anwenden |
| POST | `/highlight` | `inventory:read` | Treffer markieren; leer = löschen |
| POST | `/clear` | `inventory:read` | Markierung löschen und Segmente freigeben |
| POST | `/test-connection` | `printers:update` | WLED `/json/info` testen |

`POST /highlight` akzeptiert entweder die von der Filament-Seite gesendeten
Spulendaten (funktioniert auch im Spoolman-Modus):

```json
{
  "spools": [
    {"id": 12, "storage_location": "Billy-01 Row 2 Col 5", "rgba": "FF0000FF"}
  ]
}
```

oder – z. B. für andere Tools – interne Spulen-IDs, die Bambuddy selbst
nachschlägt:

```json
{"spool_ids": [12, 13]}
```

Leere Listen (`{"spools": []}` bzw. `{"spool_ids": []}`) löschen die
Markierung. Antwort:

```json
{
  "active": true,
  "matched_spools": 1,
  "located_spools": 1,
  "shelves": [{"name": "Billy-01", "count": 1}]
}
```

## 5. Grenzen und Hinweise

- Maximal **4 Regale**, **12 × 12** Raster, **1–8** Pixel pro Spule und
  **300 LEDs** pro Regal.
- WLED-Segment-IDs: `0–31`.
- WLED erhält pro Anfrage höchstens 256 Farben; größere Segmente werden
  automatisch in mehrere aufeinanderfolgende Anfragen aufgeteilt.
- Bei nicht erreichbarem WLED wiederholt Bambuddy die Anfrage mit
  exponentiell wachsendem Abstand (2 s, 4 s, 8 s … höchstens 30 s, ohne die
  Filament-Seite zu blockieren) und protokolliert einmal eine Warnung. Ein
  späteres `clear` wird ebenfalls nachgeholt, sobald WLED wieder antwortet.
- Ein gemeinsames WLED-Segment für Druckerstatus **und** Spulenregal sollte
  vermieden werden: Solange eine Suche aktiv ist, wird dieses Segment von der
  Spulenmarkierung überschrieben.
- Die Konfiguration liegt als Eintrag `wled_spool_search_config` in der
  Bambuddy-`settings`-Tabelle und wird beim Zurücksetzen der Einstellungen
  mitgelöscht.

## 6. Umsetzung / Dateien

- `backend/app/schemas/wled_spool_search.py` – Konfigurations- und API-Schemas,
  Validierung, Lagerort-Vorlage
- `backend/app/services/wled_spool_search.py` – Lagerort-Parser, Raster- und
  Farbberechnung, Puls-/Frame-Erzeugung, WLED-Ansteuerung (`WLEDSpoolSearchManager`)
- `backend/app/api/routes/wled_spool_search.py` – REST-Endpunkte
- `frontend/src/components/WLEDSpoolSearchSettings.tsx` +
  `frontend/src/utils/wledSpoolSearch.ts` – Einstellungsbereich im WLED-Tab
- `frontend/src/pages/InventoryPage.tsx` – Hervorhebung während der
  Filament-Suche (entprellt, inkl. Aufräumen beim Verlassen der Seite)
- Tests:
  - `backend/tests/unit/services/test_wled_spool_search.py`
  - `backend/tests/integration/test_wled_spool_search_api.py`
  - `frontend/src/__tests__/components/WLEDSpoolSearchSettings.test.tsx`
  - `frontend/src/__tests__/pages/InventoryPageWledHighlight.test.tsx`
