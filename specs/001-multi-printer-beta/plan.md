# Umsetzungsplan der PrintOps-Mehrdrucker-Beta

**Planstand** 12. Dezember 2026 · **Codebasis** [PrintOps-Main eaf10ea2](https://github.com/ichwars/PrintOps/commit/eaf10ea2cd940ab98003ba9ddc374eba2297d1af)

PrintOps erhält eine gemeinsame Druckerschnittstelle für Status, Dateiübertragung und Druckaufträge. Die vorhandene Warteschlange bleibt der Einstieg für Bedienung, Planung, Zuordnung und Abschluss. Moonraker liefert den ersten vollständigen Beta-Ablauf. PrusaLink und OctoPrint bauen darauf auf und werden auf Softwareebene freigegeben: Simulator- und Testnachweise, wirksam bleiben der Beta-Schalter je Provider und die administrative Profilfreigabe je Gerät.

[Spezifikation](spec.md) · [Arbeitspakete](tasks.md) · [Technische Entscheidungen](research.md) · [Datenmodell](data-model.md) · [Schnittstellen](contracts/printer-integration.md) · [Abnahme und Betrieb](quickstart.md) · [Vollständigkeitsprüfung](checklists/requirements.md)

## Umsetzung der Lesevorschau

Die Lesevorschau nutzt die gemeinsame ID aus `printers`. Die Startmigration belässt Bambu-IDs im Bestand und verknüpft bestehende Moonraker-Verbindungen mit neuen gemeinsamen IDs. Der Provider-Typ beschränkt Bambu-ORM-Abfragen auf Bambu-Geräte. Moonraker hat einen eigenen Statusdienst mit typisiertem Lesevertrag und an das geprüfte Ziel gebundenem Transport. Die Druckerübersicht verwendet die bestehenden Gerätezuweisungen und das Drucker-Leserecht.

Administratoren schalten die Vorschau in **Einstellungen → Geräteverwaltung → Geräte** live für die Instanz frei. Deaktivieren beendet laufende Abfragen und Proben. Der Standard bei Upgrade und Vollwiederherstellung ist aus. Der [WP2-Prüfablauf](wp2-acceptance.md) enthält den vorbereiteten P2S-Paralleltest, das Messverfahren und die Prüfung der getrennten Kamerazuordnung. Die [Adapterschicht](research.md#d1--gemeinsame-adapterschicht) hält die gemeinsamen Schnittstellen und Prüffälle fest. Die AT-04-Messung ist mit simulierten Quellen dokumentiert; eine Gerätemessung an realen Referenzgeräten findet für diese Beta nicht statt. [Betriebsdokumentation](../../docs/moonraker-beta.md)

## Technischer Kontext

| Bereich | Bestand und geplante Änderung |
| --- | --- |
| Anwendung | Python/FastAPI, SQLAlchemy, SQLite und PostgreSQL, React/TypeScript/Vite. Bestehende Laufzeit- und Lockdateien bleiben der Maßstab. |
| Verbindung | `printer_manager.py` verwaltet heute Bambu-MQTT-Clients. Der Provider-Typ schützt Bambu-Abfragen. WP2 nutzt den eigenen Moonraker-Monitor und den typisierten Lesevertrag. WP3 ergänzt den gemeinsamen Einstieg für Druckaktionen. |
| Datei | Bibliothek und bestehendes Archiv behalten ihre öffentlichen Einstiegspunkte. Nur der vorgesehene Beta-Import lässt begrenzten rohen G-Code zu. `ArchiveService` ergänzt einen formatabhängigen Pfad. |
| Warteschlange | Claims, Vorbedingungen, Rechte, Zuordnung und Bestätigung bleiben im PrintOps-Scheduler. Der Transport übernimmt Upload, Start und Druckerbeobachtung. Die neue Bindung hält eindeutige Start- und Abschlussbelege. |
| Oberfläche | Add/Edit, Druckerkarte, Bibliothek, Auswahl und Queue nutzen vorhandene Komponenten. Fachliche Fähigkeiten und Beta-Zustand kommen vom Server. Alle vorhandenen Locales werden angepasst. |
| Gerätedaten | Migrations- und Sicherungsmechanismus für beide Datenbanken, vorhandene Objekt- und API-Key-Rechte, dokumentierte Schutzregeln für externe Pfade und Geräteziele. |
| Betrieb | Lokales LAN oder administrativ freigegebenes IoT-Netz, manuelle Geräteaufnahme, Beta standardmäßig aus. Testen aus der tatsächlich vorgesehenen Netzwerkstrecke. |

## Schritte und Aufwand

| Welle | Arbeitspakete | Aufwand | Ergebnis |
| --- | --- | --- | --- |
| 1a · Grundlage und Beobachtung | WP1, WP2 | 4–5 Arbeitstage | Bambu-Bestandsmigration. Einlesbarer Moonraker-Drucker hinter expliziter Beta-Freigabe. |
| 1b · Auftrag und Lebenszyklus | WP3, WP4 | 6–7 Arbeitstage | Kompatibler G-Code durchläuft die Warteschlange. Starts und Abschlüsse sind eindeutig verfolgbar, auch nach Störungen. |
| 1c · Abnahme und Rollout | WP5 | 2–3 Arbeitstage | Moonraker-Beta für die nachgewiesene Kombination, vorbehaltlich der Freigabekriterien. |
| 2 · PrusaLink | WP6 | zusätzlich 5–10 Arbeitstage | Geprüfte lokale Prusa-Konfiguration. Fehlt belastbare Identität, ist die technische Leseintegration einzeln abnehmbar. |
| 3 · OctoPrint | WP7 | zusätzlich 5–10 Arbeitstage | Geprüfter lokaler Host, Drucker und Firmware, inklusive belegbarem Abschluss. |

**Gesamtansatz 22–35 Arbeitstage** für drei vollständige Wellen. Dies ist Entwicklungs- und Abnahmeaufwand bei verfügbarer Hardware und nutzbaren API-Belegen. Wartezeit auf Geräte oder Tester kommt hinzu. Wird in WP2/WP6/WP7 eine fehlende Endevidenz festgestellt, bleibt der schreibende Teil der betroffenen Kombination gesperrt. Der Aufwand für einen zusätzlichen Hostmechanismus oder weitere Firmwarefamilien wird nach dessen Nachweis neu geschätzt.

WP1 und WP2 dürfen als interne Lesevorschau abgenommen werden. Schreibende Beta-Freigabe setzt WP3, WP4 und WP5 voraus. WP6 und WP7 verwenden dieselben Vertrags- und Rolloutprüfungen. Nach Stabilisierung des gemeinsamen Vertrags können die beiden Adapter unabhängig entwickelt werden, ohne ihre Freigaben zusammenzulegen.

## Architektur und Ablauf

1. **Gerät einstellen.** Administrator aktiviert die Schnittstelle, konfiguriert das Gerät und testet dessen schreibfreien Zugang. Registrierung, Netzwerkvalidierung, Nachweis des Zielprofils und Fähigkeiten sind separat nachvollziehbar. Der Server liefert einen begrenzten Status und entscheidet über den zulässigen Funktionsumfang.
2. **Datei vorbereiten.** Für Beta-G-Code werden Inhalt und Grenzen geprüft sowie Format, Hash, Profil und Materialmetadaten erfasst. Eine manuelle Eignungsbestätigung gilt nur für dieselbe Dateifassung und dasselbe Zielprofil. Bibliotheksdatei oder Archivquelle werden über bestehende Eigentums- und Leserechte aufgelöst.
3. **Auftrag beanspruchen.** Der vorhandene Scheduler prüft Rolle, Scope, Auswahl, Material, Termin, Belegung und Plattenfreigabe. Er reserviert Auftrag und Gerät atomar. Eine kurze Transaktion speichert die Identität des Versuchs. Langsame Geräte-I/O findet außerhalb gehaltener DB-Schreibtransaktionen statt. Die Gerätebindung bleibt zwischen Transaktionen wirksam.
4. **Datei übertragen und starten.** Upload verwendet einen eindeutigen Versuchspfad und deaktivierten Autostart. Nach Abschluss werden Datei, Freigaben, Verbindungszustand und Geräteleerlauf erneut geprüft. PrintOps speichert dauerhaft, dass ein physischer Start beauftragt werden kann, bevor die Anfrage ausgeht. Nach diesem Punkt zählt ein Prozessabbruch als unklarer Start, bis das Gegenteil belegt ist.
5. **Status abgleichen.** Ein HTTP-Erfolg bestätigt den Empfang. Frisch beobachteter aktiver Druck mit sauberer Identität bestätigt den Lauf. Providerhistorie oder ein eindeutig zugeordnetes Endereignis schließt ihn ab. Nach Informationsverlust hält der Scheduler weitere Starts auf demselben Gerät an. Wiederanlauf übernimmt beobachtbare Jobs anhand der dauerhaften Bindung.
6. **Ergebnis verbuchen.** Der normalisierte Abschluss durchläuft bestehenden Drucklauf, Archiv, Material- und Qualitätslogik. PrintOps ergänzt keine erwartete Ist-Menge. Wiederholung verwendet eine aufgelöste, vorhandene Quelldatei und erzeugt einen neuen Lauf mit neuen Prüfungen.

Die Druckerübersicht kann mit aktiver Beta die Bambu- und Moonraker-Zustände gemeinsam laden. Der Leseweg verwendet den Bambu-Statusaufbau und den zuletzt gespeicherten Moonraker-Zustand. Die autorisierte Anfrage filtert beide Provider nach Gerätebereich und prüft die Live-Freigabe. Die vorhandenen Einzel- und Sammelrouten bleiben für vorhandene Aufrufer verfügbar.

### Leistungs- und Lastgrenzen

Initiale Arbeitswerte für Welle 1: 5 Sekunden Pollintervall, stale spätestens nach 15 Sekunden ohne gültiges Update, offline nach 30 Sekunden, Backoff bis 60 Sekunden mit Jitter. API-Verbindungen haben begrenzte Connect-/Lesefristen und Übertragungen ein eigenes endliches Budget. Die Startbestätigung wird zunächst bis zu 60 Sekunden aktiv abgefragt. Ein längeres gerätespezifisches Startfenster hält den Versuch weiterhin zur Klärung und erlaubt keinen automatischen Neustart. WP2 und WP5 prüfen die Arbeitswerte unter definierten Referenzbedingungen und dokumentieren jede Änderung.

## Geplante Codepfade

| Bereich | Relevante Pfade |
| --- | --- |
| Einrichtung | `backend/app/models/printer.py`, `backend/app/schemas/printer.py`, `backend/app/core/database.py`, `backend/app/api/routes/printers.py`, `backend/app/api/routes/printer_previews.py`, `backend/app/api/routes/settings.py` |
| Provider | `backend/app/services/printer_manager.py`, neues Paket `backend/app/services/printer_providers/`, `backend/app/api/routes/printers_controls.py`, `backend/app/services/camera_source.py` für bestehende Kamerawege |
| Datei | `backend/app/api/routes/library.py`, `backend/app/utils/library_files.py`, `backend/app/services/queue_source_metadata.py`, `backend/app/services/library_dispatch_archive.py`, `backend/app/services/archive.py` |
| Lebenszyklus | `backend/app/api/routes/print_queue.py`, `backend/app/api/queue_validation.py`, `backend/app/services/print_scheduler.py`, `backend/app/services/queue_dispatch_state.py`, `backend/app/services/print_start_identity.py`, `backend/app/services/print_reconciliation.py`, `backend/app/services/print_completion_identity.py`, `backend/app/services/print_confirmation.py` |
| Oberfläche | `frontend/src/pages/printers/`, `frontend/src/pages/QueuePage.tsx`, `frontend/src/components/PrintModal/`, `frontend/src/api/client/`, `frontend/src/i18n/locales/` |

## Projektgrundsätze vor und nach dem Entwurf

| Grundsatz | Abdeckung im Entwurf |
| --- | --- |
| Bambu und fachliche Abläufe erhalten | Additiver Provider, Upgrade- und gleichzeitiger Betriebsnachweis, unveränderte Bambu-Protokollsemantik und Archivformate. |
| Rechte, Geheimnisse und externe Pfade | Vorhandene Rollen und Objektgrenzen, eingeschaltete Authentifizierung für Beta-Einrichtung und Gerätebefehle, validierte Zielverbindung, explizite Rechte bei hinzugefügten Operationen, begrenzte sichere Dateien und negative Prüfungen. |
| Sichere Fehler- und Wiederanläufe | Dauerhafte Gerätezuordnung, keine Wiederholung bei unklarem Start, eindeutige terminale Evidenz und idempotente Verbuchung. |
| Test und Supportumfang | Vertragsprüfungen, reale PostgreSQL-Migration, Bambu-Regressionslauf, i18n und Softwareabnahme je freigegebener Kombination. Eine Geräteabnahme ist für diese Beta nicht Teil des Umfangs. |
| Beiträge und Provenienz | Eigenes Issue pro abnehmbarem Arbeitspaket vor Codebeginn, Herkunft, Quellstand und Änderungshinweise lokal erfassen. Externe Projektnamen und Referenzen nur nach ausdrücklicher Zustimmung auf GitHub veröffentlichen. |

## Operative Freigabe und Rücknahme

- **G0 · Vor Implementierung.** Aufgaben den Projekt-Issues zuordnen und die belegten Protokoll- und Gerätefälle erfassen. Der gemeinsame Vertrag und die vorhandenen Protokollbelege ermöglichen WP3. Gerätespezifische Lücken unter Angabe von Modell, Firmware, API und Slicer erst für die Freigabe der betroffenen Funktion prüfen.
- **G1 · Interne Beta.** Mocks, SQLite und PostgreSQL bestehen, Bambu und gesetzte Kontrollen funktionieren parallel. Diagnose zeigt Status und Sperrgrund. Version und CI-Artefakt sind festgehalten.
- **G2 · Schreibende Gerätebeta.** Abnahmematrix auf Softwareebene ausführen; eine Geräteabnahme ist für diese Beta nicht vorgesehen. Für Kombinationen mit unvollständiger Evidenz bleibt mindestens die betroffene schreibende Fähigkeit gesperrt. Bei doppelt gesendetem Start, Fehlzuordnung, unerwartetem Scope oder Datenverlust Schreibfreigabe stoppen und den Vorfall klären.
- **G3 · Regulärer Release.** Die drei Anbindungen werden als standardmäßig ausgeschaltete Beta-Funktionen im regulären Updatekanal ausgeliefert. Wiki, Changelog und Supportgrenzen müssen zum veröffentlichten Stand passen. Stabilen Tag, unveränderlichen Digest, Updateerkennung und Rückkehr anhand der ausgelieferten Artefakte prüfen. Die Gerätefreigabe erfolgt pro Anbindung und Profil.
- **Rücknahme.** Provider sperren, neue Arbeit blockieren, bereits aktive und unklare Versuche über die vorhandene Zuordnung beobachten und erledigen. Direkte Bedienung am Drucker bleibt als dokumentierte Ausweichmöglichkeit verfügbar. Bei Rückkehr zu einer früheren App-Version zunächst einen fachlich konsistenten Zustand herstellen, aktuelle Daten sichern und den geprüften Restoreweg verwenden. Ein Restore eines Vor-Beta-Backups kann spätere Buchungen verlieren. Entscheidung und Abgleich dieser Daten werden im Rückkehrprotokoll erfasst.

## Offene Eingaben für die Umsetzung

Die Personen und die real verfügbare Hardware für die drei Wellen sind für diese Beta nicht benannt, weil kein Contributor ein Referenzgerät besitzt. Für eine spätere Geräteprüfung eignet sich als Moonraker-Referenz ein Single-Tool-Drucker mit unverändert erreichbarer API. PrusaLink prüft dann eine nachgewiesene moderne Lokal-API, etwa an einem MK4S oder CORE One. OctoPrint prüft eine einzelne dokumentierte Host-/Firmware-Kombination. Metadaten und Jobbelege stammen bis dahin aus den vorhandenen Adaptern, Fixtures und Praxisberichten. Das jeweilige Arbeitspaket ergänzt gezielt die Fälle, die seine PrintOps-Integration verändert oder für die Freigabe noch braucht.
