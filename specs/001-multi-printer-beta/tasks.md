# Aufgaben der PrintOps-Mehrdrucker-Beta

[Spezifikation](spec.md) · [Plan](plan.md) · [Abnahme](quickstart.md)

| Paket | GitHub | Stand |
| --- | --- | --- |
| WP1 | [#506](https://github.com/ichwars/PrintOps/issues/506) | Gemeinsame ID, Gerätescope, Live-Freigabe und Softwareprüfungen umgesetzt |
| WP2 | [#507](https://github.com/ichwars/PrintOps/issues/507) | Softwareabnahme abgeschlossen, einschließlich Kamerazuordnung und Simulator-Latenzbudget. Physische Geräteabnahme nicht durchgeführt. |
| WP3 | [#508](https://github.com/ichwars/PrintOps/issues/508) | Simulatorpfad umgesetzt und geprüft |
| WP4 | [#509](https://github.com/ichwars/PrintOps/issues/509) | Wiederanlauf und Abschluss im Simulator geprüft |
| WP5 | [#510](https://github.com/ichwars/PrintOps/issues/510) | Softwareabnahme abgeschlossen. Regulärer Release `1.2.8.8` mit Wiki, Changelog, Release Notes und nativem Frontend-Bundle lokal vorbereitet. Veröffentlichung und Abnahme der ausgelieferten Version offen. Physische Geräteabnahme nicht durchgeführt. |
| WP6 | [#511](https://github.com/ichwars/PrintOps/issues/511) | Softwareabnahme für Lesevorschau und Roh-G-Code-Queue abgeschlossen. `.bgcode` separat. Physische Geräteabnahme nicht durchgeführt. |
| WP7 | [#512](https://github.com/ichwars/PrintOps/issues/512) | Softwareabnahme für Lesevorschau, lokale Host-Dateien und Queue abgeschlossen. Physische Geräteabnahme nicht durchgeführt. |

WP1 bis WP7 sind separat abnehmbare Einheiten. Vor Beginn eines Pakets vorhandene Issues prüfen und die verantwortliche Person, Abhängigkeiten und Abnahmekriterien festhalten. GitHub-Texte zuerst Deutsch und anschließend Englisch. Labels und Status folgen `CONTRIBUTING.md`. Planungsstand und tatsächlich aktive Umsetzung werden im Issue unterschieden.

Status und Abnahmebelege werden pro Aufgabe fortgeschrieben. [P] kennzeichnet Arbeiten, die innerhalb eines Pakets parallel möglich sind, sobald die benötigten Verträge stabil sind. Die Abnahmekürzel verweisen auf die [Prüfmatrix](quickstart.md#abnahmematrix). Wo Pfade als neu genannt sind, steht ihre endgültige Einordnung unter dem Vorbehalt der wiederverwendbaren vorhandenen Module.

Für diese Beta ist die Softwareabnahme maßgeblich. Eine physische Geräteabnahme an realer Firmware und Hardware findet nicht statt, weil kein Contributor ein Referenzgerät für Moonraker, PrusaLink oder OctoPrint besitzt. Die Softwarenachweise bestehen aus Simulatorläufen, Integrationstests und den Läufen, die die jeweilige Abnahmeseite aufführt. Das verbleibende Risiko ist in der [WP5-Softwareabnahme](wp5-software-acceptance.md#restrisiko-ohne-geräteabnahme) benannt; die Schutzmaßnahmen bleiben der Beta-Schalter je Provider, die administrative Profilfreigabe je Gerät, die Live-Deaktivierung und die Startprüfung vor Upload und Startfenster. Diese Startprüfung deckt Pause, Fortsetzen und Abbruch nicht ab.

## WP1 · Projektgrundlage und gemeinsamer Vertrag

- [x] T001 [US5] Zugehörige PrintOps-Issues und Hardware-/Testdatenbedarf klären. Dateien, Quell-Commit, Wiederverwendung und Lizenzhinweise lokal festhalten. Externe Projektnamen und Referenzen brauchen vor jeder Veröffentlichung auf GitHub die ausdrückliche Zustimmung. Projektstand in `CONTRIBUTING.md` und `docs/hardware-acceptance.md` abgleichen. FR-018, FR-021 · AT-01, AT-13.
- [x] T002 [US1] Typisierter Lesevertrag in `printer_providers/` und Provider-Typ im gemeinsamen Druckermodell. Bambu-MQTT und die nativen Routen verwenden den Bambu-Mapper. Kompatibilität per API- und Bambu-Tests geprüft. FR-002, FR-003, FR-021 · AT-01, AT-04.
- [x] T003 [US5] Provider- und Gerätefreigabe in bestehende Settings-/Drucker-Modelle und Schemas integrieren. Sichere Secrets, unveränderlichen Typ, Re-Probe nach geänderten Daten und Standardwerte für Altbestand definieren. Idempotente Startmigration in `backend/app/core/database.py` und passendem Migrationsmodul ergänzen. FR-001, FR-002, FR-005, FR-017 · AT-01, AT-02, AT-10.
- [x] T004 [P] [US1] Gemeinsamen begrenzten Geräte-HTTP-Transport, Zielvalidierung, Timeouts und bereinigte Fehler in `backend/app/services/printer_providers/` prüfen und einbauen. Redirects, persistente Schlüssel, Adresswechsel und Kamera-Ursprung getrennt testen. FR-005, FR-006, FR-022 · AT-02, AT-03, AT-04, AT-13.
- [x] T005 [P] [US5] Auth, Altbestand, wiederholte Migration und Vollbackup mit SQLite und PostgreSQL geprüft. Bambu-Routen, Gerätezuweisungen und API-Key-Scopes in den Regressionstests abgedeckt. FR-005, FR-017, FR-021 · AT-01, AT-03, AT-10.

Abnahme WP1: Altbestand und Bambu weiter nutzbar. Neue Schnittstellen mit Beta aus nicht aktionsfähig. Provider-Vertrag und Sicherungsweg dokumentiert.

## WP2 · Moonraker lesend und Gerätebeobachtung

- [x] T006 [US1] Moonraker-Probe, API-/Klippy-Readiness, Status, Objekterkennung und Temperatur-/Fortschrittsnormalisierung in `backend/app/services/printer_providers/` übernehmen und anpassen. Gemeinsame Rechte in `printers.py` und `printer_previews.py` anwenden. Geräteprobe und Beobachtung reagieren auf die Live-Freigabe. FR-001, FR-002, FR-003, FR-005 · AT-02, AT-03, AT-04.
- [x] T007 [US1] Status-Cache, begrenzte und gestaffelte Hintergrundabfragen und generationstreues Abschalten. Status-Einzel- und Sammelabruf prüfen den API-Schlüssel einmal. Die Druckerübersicht kombiniert die autorisierten Bambu- und Moonraker-Zustände in einer Antwort. Der gemeinsame Abruf hält das 20-%-Budget in der [Zielstandsmessung](rollout.md#softwareabnahme-auf-main) mit je 120 Stichproben ein. Eine physische Messung am Referenzpaar wurde für diese Beta nicht durchgeführt. [Messprotokoll](wp2-acceptance.md#einmalige-schlüsselprüfung-und-gemeinsamer-statusabruf). FR-003, FR-006, FR-021 · AT-04.
- [x] T008 [P] [US1] Manuelle Aufnahme, Testverbindung, Statusanzeige, Gerätezuweisung und Live-Freigabe in der UI. Die Administration ordnet der gemeinsamen Drucker-ID eine lokale Snapshot- oder MJPEG-Quelle zu. Benutzer sehen bei passendem Scope ein Einzelbild auf Nachfrage. Bambu-Kamerapfade und Vorschauquelle sind nach Provider getrennt. Alle Locales sind geprüft. [Kameraprüfung](wp2-acceptance.md#kamera). FR-002, FR-004, FR-005 · AT-01, AT-02, AT-03, AT-13.
- [x] T009 [US1] Vorhandene Protokollbelege und Beobachtungen für die beobachteten Fälle auswerten. PrintOps-spezifische Zuordnungslücken im WP3/WP4-Übergang markieren. Ein Lauf an realer Hardware liegt für diese Beta nicht vor; belegt sind die Simulatorläufe unter AT-04 in der [WP2-Messung](wp2-acceptance.md). FR-003, FR-011, FR-013, FR-018 · AT-04, AT-08.

Abnahme WP2: Der Softwarelauf zeigt frischen, veralteten und wiederhergestellten Moonraker-Status neben Bambu. Die [Adapterschicht](research.md#d1--gemeinsame-adapterschicht) dokumentiert die gemeinsamen Integrationsfälle. Die [WP2-Messung](wp2-acceptance.md) erfasst die PrintOps-Last. Eine physische Geräteabnahme wird für diese Beta nicht durchgeführt; Netz- und Firmwaredaten am realen Gerät liegen deshalb nicht vor.

## WP3 · Dateikompatibilität und sicherer Queue-Start

- [x] T010 [P] [US2] Rohes `.gcode` gezielt im Beta-Bibliothekspfad in `library.py` und `utils/library_files.py` zulassen. Struktur, Limits, Hash, Profil- und Materialmetadaten prüfen. Bestehende Archiv- und Kalkulationsaufrufer regressiv testen. FR-007, FR-008, FR-021, FR-022 · AT-05.
- [x] T011 [P] [US2] Providerneutrale Rohdatei im Archiv über `library_dispatch_archive.py`, `archive.py` und `queue_source_metadata.py` unterstützen. Ursprungsdatei, Hash, Besitzer und sichere Ablage für Verlauf und Wiederholung verwenden. FR-007, FR-008, FR-014, FR-015, FR-022 · AT-05, AT-07, AT-09.
- [x] T012 [US2] Explizite Gerätebindung, Profil-/Hash-Beleg und Material-/Plattenprüfung in `print_queue.py`, `queue_validation.py` und der letzten Dispatch-Prüfung anwenden. UI in `frontend/src/components/PrintModal/` und `QueuePage.tsx` ergänzen. Bearbeiten, Batch, Reprint und alternative Eingänge auf Umgehung prüfen. FR-004, FR-005, FR-008, FR-009, FR-021 · AT-03, AT-05, AT-06, AT-13.
- [x] T013 [US3] Persistente Versuchsdaten, atomare Ansprüche gemäß [Datenmodell](data-model.md#dispatch-versuch-gerätejob-und-drucklauf) in `print_scheduler.py`, `queue_dispatch_state.py` und dem gewählten Migrationspfad umsetzen. Sperre je Gerät, abbruchfeste letzte Prüfung, Upload-/Startfenster und Neustarttests ergänzen. FR-010, FR-011, FR-013, FR-017 · AT-06, AT-08, AT-10.
- [x] T014 [US2] Moonraker-Dateiupload ohne Autostart, expliziten Start, Pause, Fortsetzen und Abbruch anhand der Protokollfälle umsetzen. An Adaptervertrag und `printers_controls.py` anbinden. Erwartete Dateifassung und aktuelle Jobidentität unmittelbar vor Befehlen validieren. Gerät und UI unterscheiden Annahme, laufenden Druck und Fehler. FR-005, FR-006, FR-010, FR-011, FR-012, FR-022 · AT-03, AT-06, AT-07, AT-08.

Umsetzung und Prüfnachweise stehen in [WP3 · Rohdatei und gerätegebundener Auftrag](wp3-raw-gcode.md).

Abnahme WP3: Kompatibler G-Code erreicht im Simulator wirksam nur den gewählten Drucker. Unzulässiger Auftrag löst null Startbefehle aus. Schreibende Gerätebeta bleibt bis WP4 und WP5 geschlossen.

## WP4 · Lifecycle, Historie und Wiederanlauf

- [x] T015 [US3] Positiven Start- und Endeabgleich in `print_start_identity.py`, `print_reconciliation.py`, `print_completion_identity.py` und dem Moonraker-Adapter umsetzen. Statuswechsel und Jobhistorie mit den belegten Protokollfällen prüfen. Die PrintOps-Versuch-ID, Pfad und Zeitbezug gegen kurze Läufe, alte Historie, Dubletten und externe Starts prüfen. FR-003, FR-011, FR-013, FR-014, FR-015 · AT-07, AT-08, AT-09.
- [x] T016 [US3] Unklare Zustände, Benutzermeldung, manuelle protokollierte Klärung und gesperrte weitere Starts in `print_scheduler.py`, `print_queue.py` und Queue-UI ergänzen. Belegbaren Nichtstart vor einer bewussten neuen Freigabe prüfen. FR-004, FR-011, FR-013, FR-016 · AT-06, AT-08, AT-10, AT-13.
- [x] T017 [US2] Bestätigte Fälle entlang `print_log_run.py`, `print_completion_archive.py`, `print_usage_lifecycle.py` und `print_confirmation.py` deduplizieren. Historie, Material und Qualitätsbestätigung bei Fehlversuch, Wiederholung und fehlender Masse getrennt testen. FR-009, FR-014, FR-015, FR-021 · AT-07, AT-08, AT-09.
- [x] T018 [P] [US3] Protokollantworten und Jobzustände mit passenden Fixtures prüfen. Die PrintOps-Integration um Prüfungen für doppelten Claim, Wiederanlauf und die exakte Zuordnung gleichnamiger oder wiederholter Endereignisse ergänzen. Gezielte Bambu-Regressionsprüfungen parallel ausführen. FR-010, FR-011, FR-013, FR-014, FR-021 · AT-06, AT-07, AT-08, AT-09.

Ablauf und Prüfnachweise stehen in [WP4 · Wiederanlauf und Abschluss](wp4-provider-reconciliation.md).

Abnahme WP4: Ein beobachteter Lauf bleibt über Ausfall und Neustart korrekt zugeordnet. Ein unsicherer Lauf sperrt Folgearbeit. Druckhistorie und Geschäftsvorgänge werden höchstens einmal fortgeschrieben.

## WP5 · Moonraker-Beta betreiben und abnehmen

- [x] T019 [US5] Deaktivierung und kontrollierten Auslauf in `backend/app/api/routes/settings.py`, `printer_manager.py` und `print_scheduler.py` testen. Probe, Upload, Start und Restore-Freigabe sperren. Bereits begonnene und unklare Versuche korrekt weiterführen. FR-001, FR-005, FR-013, FR-016, FR-017 · AT-01, AT-03, AT-10.
- [ ] T020 [P] [US5] Geräte-/Supportmatrix, Einrichtungs-, Abnahme- und Rückkehrhinweise in `docs/hardware-acceptance.md` oder verlinkter Fachseite dokumentieren. Wiki und Changelog sind lokal abgeglichen. Veröffentlichung mit dem konkreten Release steht aus. Sichere Diagnose und Schreibfreigabe sichtbar machen. FR-004, FR-018, FR-022 · AT-02, AT-13.
- [x] T021 [US5] Vollständige Hauptbranch-CI, Sicherheitsprüfungen, UI-Nachweise und Sprachparität für den Zielstand zusammenführen. Latenzbudget und Parallelbetrieb gezielt prüfen und vorhandene Restore- und Rückkehrproben mit ihrem jeweiligen Stand dokumentieren. Physische Geräteabnahme nicht durchgeführt. [Abnahmeprotokoll](rollout.md#softwareabnahme-auf-main). FR-003, FR-006, FR-014, FR-016, FR-017, FR-018, FR-021 · AT-04, AT-07, AT-08, AT-09, AT-10, AT-13.
- [ ] T022 [US5] Nächsten regulären Release nach bestehendem Release-Verfahren prüfen. CI-Stand, Container-Digest, Attestation, reguläre Updateerkennung, `latest`, Windows-Artefakt und Rückkehrprobe abnehmen. Für Neuinstallation und Upgrade aus dem Vor-Beta-Stand bestätigen, dass alle drei Beta-Schalter aus sind. [Abnahmeplan](release-acceptance.md). FR-001, FR-016, FR-018, FR-021 · AT-10, AT-13.

Die [Softwareabnahme am Zielstand](rollout.md#softwareabnahme-auf-main) schließt T021 ab. Die lokale Rückkehrprobe steht in der [WP5-Softwareabnahme](wp5-software-acceptance.md). Veröffentlichung der Release-Dokumentation und Abnahme des regulären Releases stehen unter T020 und T022 aus.

Abnahme WP5: Maßgeblich ist die Softwareabnahme für die nachgewiesenen Fähigkeiten. Eine physische Geräteabnahme der beschriebenen Moonraker-Kombination findet nicht statt, weil kein Referenzgerät verfügbar ist. Der Vermerk über den ungeprüften Hardwarefall bleibt sichtbar.

## WP6 · PrusaLink als eigene Beta-Welle

- [x] T023 [US4] Die lokal abgelegten Referenzbelege für API, Auth, Speicher und Job-ID verwenden. `backend/app/services/printer_providers/` um begrenzte PrusaLink-Operationen ergänzen. Nicht belegte Endzustände im Vertrag markieren. FR-002, FR-003, FR-019, FR-022 · AT-02, AT-11.
- [x] T024 [US4] Queue, Dateiformate und Bedienung anhand des PrusaLink-Vertrags anbinden. Tests zu leerer/wechselnder Job-ID, USB-Ausfall, passendem Profil und negativer Endevidenz ausführen. `.bgcode` nur mit eigenem Dateiformat- und Gerätebeleg aktivieren. FR-007, FR-008, FR-011, FR-012, FR-013, FR-019 · AT-05, AT-08, AT-11.
- [x] T025 [US4] PrusaLink-UI, Supportdokumentation und Softwareabnahme für den Roh-G-Code-Pfad einschließlich lokaler Rückkehrprobe belegen. Ohne eindeutigen Endbeleg bleibt der Versuch ungeklärt. Physische Geräteabnahme nicht durchgeführt. FR-004, FR-016, FR-018, FR-019 · AT-07, AT-10, AT-11, AT-13.

Der unabhängige App-Schalter, Geräteaufnahme und Scope gehören zur Lesevorschau. Die gemeinsame Warteschlange nutzt den gespeicherten USB-Kurznamen und die beobachtete Job-ID. Nach verschwindendem Jobdetail bleibt der Versuch ungeklärt. Lokale Softwarebelege stehen in der [WP6-Abnahme](wp6-prusalink.md); eine physische Geräteabnahme findet nicht statt, weil kein Referenzgerät verfügbar ist.

## WP7 · OctoPrint als eigene Beta-Welle

- [x] T026 [US4] Lokal abgelegte Adapter- und REST-Belege sowie Rollen für Pfad- und Jobidentität verwenden. OctoPrint-Adapter für Versionsprüfung, Druckerzustand, lokale Datei, Druckaktionen und Endbeleg in `backend/app/services/printer_providers/` planen und umsetzen. FR-002, FR-003, FR-005, FR-020, FR-022 · AT-02, AT-03, AT-12.
- [x] T027 [US4] Lokale OctoPrint-Datei und Endereignisse an den gemeinsamen Dispatch-Vertrag anbinden. Im Softwaretest gleichnamige Dateien, einen simulierten getrennten Drucker, verlorene Ereignisse und den Wiederanlauf prüfen. Physische Geräteabnahme nicht durchgeführt. FR-010, FR-011, FR-013, FR-014, FR-020 · AT-06, AT-08, AT-12.
- [x] T028 [US4] OctoPrint-UI, Supportmatrix und Softwareabnahme mit simuliertem Host sowie lokale Rückkehrprobe belegen. Unterstützte Pfade dokumentieren. Veröffentlichung und Rückkehr mit ausgeliefertem Image stehen in T020 und T022. FR-004, FR-016, FR-018, FR-020, FR-021 · AT-07, AT-10, AT-12, AT-13.

Den Softwarestand mit exakter Hostdatei, fremdem Speicher, verlorener Startantwort, Neustart und genau einer Buchung prüft `backend/tests/integration/test_octoprint_raw_dispatch.py`. Der [Parallelversuch am Zielstand](rollout.md#softwareabnahme-auf-main) ergänzt den gemeinsamen Betrieb mit getrennten Simulatoren. Die reale Host-/Firmware-Kombination einschließlich Proxy und Push bleibt ungeprüft. [WP7-Abnahme](wp7-octoprint.md)

## Gemeinsame Beta-Abnahme

- [x] T029 [US5] Exakten gespeicherten Profilstand durch ein Administrationskonto mit Gerätescope freigeben und widerrufen. Neue Starts und Fortsetzen sperren, bereits gesendete oder ungeklärte Versuche weiter abgleichen. Beim Vollrestore Profilfreigaben zurücksetzen und bereits gesendete Versuche abgleichbar halten. [Rollout-Vorbereitung](rollout.md#administrative-profilfreigabe--512). FR-004, FR-013, FR-016, FR-017 · AT-08, AT-10, AT-13.

Die [gemeinsame Softwareabnahme](rollout.md#softwareabnahme-auf-main) ist abgeschlossen. Die physische Geräteabnahme wurde für keinen der drei Adapter durchgeführt. Die Abnahme des nächsten regulären Releases und seiner Dokumentation bleibt unter [#510](https://github.com/ichwars/PrintOps/issues/510) offen.

## Abhängigkeiten

WP3 baut auf dem implementierten Provider-Vertrag und den vorhandenen Protokollbelegen auf. Die Umsetzung kann parallel zur lokalen WP2-Messung erfolgen. WP4 baut auf dem Dispatch-Vertrag aus WP3 auf. WP5 bewertet die PrintOps-Beta anhand der belegten Fähigkeiten. WP6 und WP7 verwenden den stabilen Vertrag aus WP4 und die Freigabevorlage aus WP5.
