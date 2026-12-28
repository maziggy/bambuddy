# Abnahme und Rollout der Mehrdrucker-Beta

## Vorbereitung

Für jeden Durchlauf Build-Commit, Datenbanktyp, Testprofil, Druckermodell, Firmware, lokale API-/Hostversion, Slicer-Version und Geräteprofil notieren. Für Hardwarefälle eine isolierte Installation, eigene Testdateien und die Berechtigung für genau die geplanten Geräteschritte einplanen. Den normalen Weg zur Bedienung am Gerät vorab prüfen. Logs, Screenshots und Testdaten für Freigaben anonymisieren. Projektregeln für Testverzeichnisse und Prüfbefehle stehen in `AGENTS.md` und `CONTRIBUTING.md`.

Vorhandene Protokollbelege und Gerätebeobachtungen bestimmen die Prüffälle der Adapter. Eigene Softwaretests prüfen die PrintOps-spezifischen Verträge und Datenbankpfade. Hardwarebeobachtung ergänzt konkrete offene Freigabefälle. [Adapterschicht und Prüffälle](research.md#d1--gemeinsame-adapterschicht). Die unten aufgeführten Szenarien sind Sollprüfungen für den Implementierungsstand. Soweit ein Szenario reale Geräte, echte Netzabbrüche oder eine physische Geräteabnahme nennt, ist dieser Teil für diese Beta nicht durchgeführt; maßgeblich sind die Softwarenachweise.

## Abnahmematrix

| ID | Test | Erwartung | Abdeckung |
| --- | --- | --- | --- |
| AT-01 | Neue und migrierte Installation mit Beta aus. Einlesen eines vorhandenen Bambu-Druckers und Öffnen der bisherigen UI. | Alte API- und UI-Abläufe funktionieren. Neue Druckeroperationen des Beta-Providers bleiben aus. | FR-001, FR-004, FR-017, FR-021 · SC-001, SC-007 |
| AT-02 | Verbindungsprobe mit gültigem bzw. ungültigem Zugang, nicht bereitstehendem Gerät, unbekanntem Typ und gesperrtem Netzwerkziel. Danach Ziel/Profil eines eingerichteten Geräts ändern. | Lesende Probe, differenzierte Fehler, keine Weitergabe von Geheimnissen und Neufreigabe nach geänderter Identität. | FR-002, FR-005, FR-022 · SC-001, SC-005 |
| AT-03 | Benutzer ohne oder mit falschem/entzogenem Credential, fremdem Scope, fremdem Gerät oder fremder Datei testet Setup, Status, Queue, Steuerung und Ersatzwege. Mit deaktivierter App-Authentifizierung prüfen, dass Beta-Einrichtung und Gerätebefehle gesperrt bleiben. | Projektkonforme 401/403/404. Der Gerätestub registriert null unzulässige Befehle. | FR-005, FR-009, FR-012 · SC-005, SC-009 |
| AT-04 | Simulierter Bambu-Zustand und acht HTTP-Simulatoren, verzögerte Antworten, Ausfall und Wiederverbindung. Für den Vergleich mit fehlender Moonraker-Referenz übernimmt ein neunter HTTP-Simulator deren Rolle; die Messungen im Projekt nutzen teils acht, teils neun Quellen. Messung bei gleichem Build, gleicher Last und gleicher Dauer mit und ohne aktivierte Beta. Die Variante mit zwei realen Geräten ist eine Sollprüfung für einen späteren Lauf und nicht Teil dieser Beta. | Frische Statusupdates innerhalb zweier Pollintervalle, stale/offline nach den dokumentierten Grenzen, p95-Statusgrenze eingehalten und Bambu-Auftragsfortschritt sichtbar. | FR-003, FR-006, FR-021 · SC-004, SC-006 |
| AT-05 | G-code aus passendem Profil, falsches Modell, unbekannte Düse, expliziter Widerspruch, umbenannte oder zu große Datei, unsicherer Name und ein Bambu-3MF. Datei nach bestätigtem Hash ändern. | Nur die zulässige Kombination wird eingereiht. Geänderte Fassung muss neu bestätigt werden. Die bestehende 3MF-Verarbeitung bleibt aktiv. | FR-007, FR-008, FR-009, FR-022 · SC-005, SC-009 |
| AT-06 | Queue mit freigemeldetem und blockiertem Druckbett, fehlendem Materialnachweis, belegtem Gerät, manueller Startanforderung und konkurrierenden Scheduler-Ticks ausführen. Abbruch vor und nach Ende des Uploads auslösen. | Genau ein Claim je Gerät. Kein Start bei fehlender Vorbedingung. Nach Startfenster Abgleich vor weiterer Aktion. | FR-009, FR-010, FR-011 · SC-003, SC-005 |
| AT-07 | Vollständigen PrintOps-Ablauf aus Bibliothek und Queue sowie Wiederholung und geschützte Geräteaktionen mit den passenden vorhandenen Protokollfällen prüfen. Einen Parallel- oder Live-Lauf für offene Integrationsfälle gezielt zuordnen. | Gültige Druckdatei erreicht das richtige Gerät und erscheint pro Lauf genau einmal in Historie und Archiv. Echte Druckzustände und erlaubte Bedienelemente stimmen überein. | FR-010, FR-011, FR-012, FR-014, FR-015, FR-018, FR-021 · SC-002, SC-008 |
| AT-08 | Antwort beim Start verlieren und Anwendung neu starten. Einen kurzen Lauf zwischen zwei Polls, alte Historie, gleichnamigen Fremddruck, fehlende und doppelte Ereignisse sowie Ausfall während der Archivierung einspeisen. Mindestens einen echten Netzwerkabbruch mit kleinem Testdruck nachvollziehen. | Keine Wiederholung eines mehrdeutigen Starts. Nur exakte positive Evidenz ordnet Lauf und Ende zu. Ungeklärte Jobs sperren neue Starts. | FR-011, FR-013, FR-014, FR-015 · SC-003, SC-008 |
| AT-09 | Produktionslauf mit Materialbeschränkung und Qualitätsprüfung. Zweimal denselben Endbeleg liefern, danach einmal sachlich bestätigen. Abbruch und unbekannten Istverbrauch ebenfalls prüfen. | Eine passende Wirkung pro Lauf auf Historie, Material und Produktion nach bestehender Policy. Kein gutgeschriebenes Ergebnis vor Qualitätsfreigabe. | FR-009, FR-014, FR-015 · SC-002, SC-003 |
| AT-10 | Beta während eines gestarteten und eines ungeklärten Versuchs deaktivieren. Altdaten auf SQLite und PostgreSQL migrieren, Prozess erneut starten, Full-Backup wiederherstellen und Vor-Beta-Rückkehr üben. | Keine neuen Gerätestarts. Lauf und Sperre bleiben abgleichbar. Erhalt von Daten und gewollt gesperrte Beta-Schreibfreigabe nach Restore. | FR-016, FR-017, FR-021 · SC-007 |
| AT-11 | PrusaLink-Probe, USB fehlt oder wechselt, Job-ID ändert sich oder verschwindet. Endzustand und Dateiformate auf der Referenz-Firmware prüfen. | Nur belegte Fähigkeiten aktiv. Kein Steuerungsbefehl an einen anderen Job. Bei fehlender Endevidenz bleibt Dispatch gesperrt oder ein Einzellauf ausdrücklich zur Prüfung. | FR-019 · SC-001, SC-003, SC-005, SC-008 |
| AT-12 | OctoPrint-Probe mit begrenzten Rechten, verbundenem Server und getrenntem Drucker, getrennten Pushereignissen und identischen Basisnamen aus verschiedenen Pfaden. | Getrennter Drucker bleibt gesperrt. Positiv belegtes Ende wird einmal übernommen, fehlendes Ende bleibt offen. | FR-020 · SC-001, SC-003, SC-005, SC-008 |
| AT-13 | Drucker hinzufügen und bearbeiten, Queue und Historie auf Desktop und Mobil prüfen. Sprachkataloge, Release-Information, Diagnosedaten, Wiki und Supportmatrix abgleichen. Den regulären Release auch mit deaktivierten Beta-Updates erkennen und prüfen, dass alle drei Geräteschalter in einer frischen Installation aus sind. | Korrekte Fähigkeits- und Sperrzustände, keine Secrets, konsistente Texte und genau benannter Supportumfang. | FR-004, FR-005, FR-018, FR-022 · SC-009 |

### Automatisierte Ausführung während der Umsetzung

- Gezielte Tests zu Provider, Queue-Claims, Run-Identität, Datei-/Archivtypen und Produktionsqualität zuerst ausführen. Neue Vertragstests laufen gegen eine lokale HTTP-Simulation. Mindestens ein Testszenario durchläuft die vorhandenen HTTP-Einstiege mit echtem Test-DB-Backend.
- SQLite und das für PrintOps vorgesehene PostgreSQL anhand beider Alt- und Beta-Datenbestände testen. Bei Migration und Restore die Postgres-spezifischen Wege real ausführen.
- Für den App-Änderungsumfang ist `codex-test-tmp run -- ./test_all.sh` der reguläre Projektlauf. Ergänzend gelten die lokal dokumentierten Ruff-, UI-/TypeScript-, Build-, i18n- und Sicherheitsprüfungen. Vorher-/Nachher-Screenshots bei UI-PRs.
- Für die Abnahme den finalen Commit, genaue Befehle, Pass-/Fail-Zahlen und nicht ausgeführte Fälle festhalten. Release-Gates verwenden denselben nachgewiesenen Build.

## Lesende Abnahme in WP2

Der [WP2-Prüfablauf](wp2-acceptance.md) beschreibt die PrintOps-spezifische Latenzmessung und die Ergänzung an realen Geräten. Diese Ergänzung findet für die Beta nicht statt; belegt sind die Simulator- und Integrationsläufe. WP3 und WP4 prüfen Dateiübertragung, Gerätebefehle und Jobhistorie anhand passender Protokollfälle.

## Gezielter Hardwareablauf für offene Freigabefälle

Dieser Ablauf ist eine Vorlage für einen späteren Lauf an realen Geräten. Für diese Beta wird er nicht ausgeführt, weil kein Referenzgerät verfügbar ist; maßgeblich sind die Softwarenachweise der [Abnahmematrix](#abnahmematrix).

Die konkrete Reihenfolge je Referenzgerät, das Laufprotokoll und den Rolloutstand enthält die [Geräteabnahme und Rollout](rollout.md).

1. Vorhandene Verbindungs-, Firmware- und Druckbelege zuordnen. Eine native Probe oder einen Referenzdruck gezielt ergänzen, falls der offene Fall diese Beobachtung erfordert.
2. Für einen offenen PrintOps-Dispatch-Fall die passende Datei über PrintOps einreichen und Upload, Start, Endstatus, Archiv und Qualitätsablauf nachweisen. Nur bestätigte Fähigkeiten aktivieren.
3. Vorhandene Tests für Wiederholung und Geräteaktionen auf die neue PrintOps-Anbindung abbilden. Am Gerät die konkreten Fragen ergänzen, die im Simulator oder Upstream-Beleg offen bleiben.
4. Die für die Freigabe relevante gemischte Queue oder Laststrecke prüfen. Kompatibilitätsmatrix mit Quellen, geprüfter Version und Ergebnis aktualisieren.

## Freigabe und Rückkehr

- Die Funktionen sind ab dem nächsten regulären Release verfügbar. Administratoren aktivieren die Beta gezielt je Anbindung. Fehlerberichte erfassen Version, Anbieter, Gerät, Zustand und anonymisierte Versuch-ID. Eine offene fehlende Beweiskette bleibt als Hardware- oder API-Blocker in der Matrix sichtbar.
- Instanz-, Provider- und Gerätefreigabe in Beispielen auseinanderhalten. Die Auslieferung erfolgt im regulären Updatekanal. Für die Abnahme einen verifizierten, unveränderlichen Image-Digest verwenden. Changelog, Wiki und gegebenenfalls Website beschreiben den nachgewiesenen Ablauf, Supportgrenzen, Fehlerbehebung und Rückkehr.
- Provider bei einem blockierenden Vorfall deaktivieren und aktive oder ungeklärte Versuche weiter überwachen. Die direkte Druckerbedienung bleibt verfügbar. Vor einem Versions-Rollback einen Snapshot sichern und die Versions- und Restore-Grenzen prüfen. Ein Restore eines früheren Snapshots erfordert Abgleich späterer Aufträge und Buchungen.
- Eine spätere Freigabe der Druckeranbindungen außerhalb der Beta setzt pro beworbener Kombination vollständige Matrix, behobene releaseblockierende Fehler und eine dokumentierte Beta-Auswertung voraus.
