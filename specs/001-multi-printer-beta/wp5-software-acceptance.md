# WP5 · Softwareabnahme

## Restrisiko ohne Geräteabnahme

Eine physische Geräteabnahme findet für diese Beta nicht statt, weil kein Contributor ein Referenzgerät für Moonraker, PrusaLink oder OctoPrint besitzt. Maßgeblich ist die Softwareabnahme mit Simulatorläufen, Integrationstests und den Läufen dieser Seite. Ungeprüft bleibt damit das Verhalten an echter Firmware und Hardware der drei lokalen Anbindungen: Start- und Endebelege, Zeitverhalten und Zeitfenster, USB- und Jobdetail-Antworten, Kamerapfade sowie jede Abweichung des realen Geräts von den verwendeten Protokollbelegen. Dazu kommen drei Punkte, die nur ein realer Aufbau zeigt:

- **HTTPS-Vertrauensgrenze der Geräte-API.** Für die Geräte-API prüft PrintOps Zertifikate ausschließlich gegen den Zertifikatsspeicher des mitgelieferten Pakets `certifi`; Betriebssystem- und Umgebungsvariablen-Speicher bleiben dort unberücksichtigt, selbstsignierte Zertifikate und eigene Zertifizierungsstellen werden abgelehnt. Kamera-Snapshots und MJPEG laufen über `aiohttp` ohne eigene SSL-Konfiguration und nutzen damit den Standard-Zertifikatsspeicher; ein Zertifikat, das nur dort liegt, wird für die Kamera akzeptiert und für die Geräte-API weiterhin abgelehnt. Ob ein konkreter Drucker oder Host auf dem Geräte-API-Pfad so erreichbar ist, ist ungeprüft. Siehe [PrusaLink-Beta](../../docs/prusalink-beta.md#lesevorschau-einrichten).
- **Rollen, Rechte und Push am echten Host.** Ob Hostrollen, Proxy und Ereignis-Push so zusammenspielen wie in den simulierten Antworten, zeigt erst der reale Host. Diese Lücke ist in der [WP7-Abnahme](wp7-octoprint.md) benannt.
- **Echte Netzausfälle über Minuten.** Die Abschalt- und Wiederverbindungsfolgen sind im Simulator im Sekundenbereich belegt: rund 14,1 s, 6,9 s und 11,2 s bis zur erneuten frischen Anzeige sowie `stale` nach 15 und `offline` nach 30 Sekunden. Längere Ausfälle, Wechsel der Netztopologie und Verbindungsabbrüche während eines Befehls sind nicht geprüft.

Die Beta ist deshalb kein Nachweis, dass diese Anbindungen an einem konkreten Gerät drucken.

Als Schutzmaßnahmen bleiben wirksam: der Beta-Schalter je Provider, der ab Werk aus ist, die administrative Profilfreigabe je Gerät, die Live-Deaktivierung und die fail-closed-Startprüfung vor Upload und Startfenster. Ohne Freigabe des gespeicherten Profilstands sendet PrintOps keinen Start. Eine Deaktivierung beendet Statusabfragen, Verbindungsproben und Kamerazugriffe; sie verhindert den Start, weil dieselbe Prüfung unmittelbar vor Upload und Startfenster erneut läuft. Begonnene und ungeklärte Versuche werden weiter abgeglichen. Pause und Abbruch prüfen nur die Gerätebindung und bleiben bewusst auch nach einem Widerruf möglich, damit ein laufender Auftrag bedienbar bleibt; das Fortsetzen verlangt die gültige Profilfreigabe. Für diese drei Steuerbefehle gibt es keine Startprüfung.

## Schreibfreigabe je Gerät

Die geprüften Auftrags- und Bedienwege sind für einzelne Roh-G-Code-Dateien und einen konkret gebundenen Single-Tool-Profilstand vorgesehen. Die Schreibfreigabe ist pro Profil leer, bis die Kombination für den vorgesehenen Einsatz freigegeben wird. Die Lesevorschau und das Vormerken von Bibliotheksdateien verwenden die bestehende Live-Freigabe in den App-Einstellungen.

Deaktivieren unterbindet neue Aufträge am Gerät. Softwarefälle haben den Widerruf vor dem Start, während der Übertragung und den weiterhin gesicherten unklaren Versuch belegt. Beobachtungen bereits begonnener Versuche können im laufenden System weiter aufgelöst werden. Ein Vollrestore erhält Profile, Versuche und Verlauf, schaltet die Vorschau aus und widerruft Schreibfreigaben. Ein zuvor nicht gesendeter Versuch öffnet dadurch kein Startfenster. Bereits gesendete Versuche bleiben bei passender Geräte- und Profilzuordnung abgleichbar und administrativ klärbar. Das bestätigt der fokussierte Vollrestore-Test auf `64068d806`.

## Gezielte Prüfungen vom 13. Dezember 2026

- SQLite-Regressionslauf mit Gerätescope, Rohdatei, Wait-Zuständen, Bestandswarteschlange, Drucklog, Archiv und Vollbackup. 105 bestanden, vier übersprungen. Zusätzliche Route- und Adapter-Fälle decken die standardmäßig gesperrte Freigabe und den Widerruf vor dem Upload ab.
- Isoliertes PostgreSQL 16 mit realen Datenbankverbindungen. 46 bestanden, drei übersprungen. Abgedeckt waren unter anderem konkurrierende Claims, Wiederanlauf, Drucklogspalten sowie der Vollbackup-Transport. Die zuletzt geänderten Preview-, Monitor- und Archivpfade wurden erneut mit PostgreSQL geprüft. 20 bestanden und einer wurde übersprungen.
- Source-Size-Budget, Dependency Boundaries, Ruff und statische Typprüfung bestanden. Die Browserprüfung bestätigte Auftragsstatus und Klärungsdialog. Der Produktionsbuild hielt die Browser-Baseline ein. Die korrigierte Frontend-Fassung bestand den vollständigen Lauf mit 4.422 Tests in 413 Dateien, die Parität aller zwölf Sprachkataloge und drei Prüfungen der Mocker-Konfiguration. Im Backend-Volltest des WP3/WP4-Zwischenstands bestanden 13.861 Fälle und 217 wurden übersprungen. Fünf PDF-Fälle scheiterten beim Setup an fehlendem Pango. Der Konfigurationstest erfasste zwei Variablen des Teststarts. Im isolierten Testcontainer mit Pango und bereinigter Umgebung bestanden beide betroffenen Module am aktuellen Softwarestand mit zusammen zehn Tests. Ein einzelner vollständiger Backend-Lauf des aktuellen Stands steht aus. Die aktuelle gezielte SQLite-Prüfung mit Vorschau-API, Dateitransport, Monitor, Wiederanlauf und beiden folgenden Adaptern umfasste 53 bestandene Fälle. Die bestehende Update-API-Prüfung mit simulierter Release-Quelle bestand 47 Fälle.
- `test_security.sh --full` meldete bei Bandit keine Befunde mittlerer oder hoher Schwere. Das NPM-Audit bestand. Das Audit des lokalen Entwicklungs-Venv meldete 30 Hinweise für ein einzelnes Paket, das in beiden verwendeten Produktionsimages fehlt. Ein separater Audit des Beta-Produktionsimages prüfte 103 installierte Python-Paketstände mit den Projektausnahmen und meldete keine Treffer. CodeQL und Trivy wurden wegen fehlender lokaler Werkzeuge übersprungen.
- Der lokale Produktionscontainer des WP5-Stands wurde gebaut und als Benutzer `1000:1000` gestartet. `/health` und `/api/v1/auth/status` lieferten verwertbare Antworten. Lokale Image-ID `sha256:4454835c3a916b3d73ee4b2db0c9f368174c0730b1886a7f9e1df9ded7ed4e9e`. Die Prüfung erfolgte mit veröffentlichtem Port ausschließlich auf Loopback. Das ausgelieferte Artefakt, die Erkennung im regulären Updatekanal und die Rückkehr zum vorherigen Stand brauchen die vorgesehenen Release-Prüfungen.

## Rückkehrprobe für SQLite und PostgreSQL 16

Die isolierten Produktionscontainer verwendeten die Vor-Beta-Revision `eaf10ea2c` und den geprüften Softwarestand `c2793fbdc`. Das lokale Produktionsimage für diesen Stand hat die Image-ID `sha256:633eba16d6ad2616df3de167a97612bd4a879acd9f9ab5682575b8329a1ff8e7`.

Beide Durchläufe begannen mit einer instanzspezifischen Sicherung und einem synthetischen P2S-Eintrag. Nach dem Upgrade waren dessen ID und Einstellungen erhalten und die Betatabellen hinzugefügt. Anschließend wurde die SQLite-Datei in einem getrennten Volume beziehungsweise der PostgreSQL-Dump in einer getrennten Datenbank wiederhergestellt. Die ältere Version startete jeweils mit funktionierender Health- und Auth-API. Der vorherige Druckereintrag war vorhanden. Ein nach dem Upgrade geänderter Testwert blieb im separat gehaltenen Beta-Datenstand sichtbar. Die Rückkehrschritte sind in der [Beta-Anleitung](../../docs/moonraker-beta.md#auf-die-version-vor-der-beta-zurückkehren) dokumentiert.

## Latenz der gemeinsamen Statusabfrage

Lokaler A/B-Lauf mit getrennter Simulator- und App-Ausführung, dateibasiertem SQLite und 120 Stichproben je Phase bei 1 Hz. Die aktive Phase enthält einen simulierten P2S und neun weitere Statusquellen mit zwei absichtlichen HTTP-Timeouts. Beide Phasen lieferten in allen 120 Stichproben laufenden Bambu-Status. Der aktive Referenzstatus blieb frisch.

| Phase | Median | p95 | Maximum |
| --- | ---: | ---: | ---: |
| Beta aus | 18,958 ms | 30,849 ms | 38,759 ms |
| Beta ein | 24,458 ms | 44,268 ms | 52,640 ms |

Der Aufschlag von 43,5 % liegt über dem 20-%-Budget. Die Diagnose mit je 32 Stichproben bei 1 Hz ergab p95 von 33,350 ms aus, 36,860 ms ein mit Geräteabfragen und 29,834 ms ein mit neun gespeicherten Zuständen bei pausierten Abfragen. Mit aktivem Polling stieg auch p95 des internen Bambu-Abschnitts auf 5,032 ms. In der Cache-Gegenprobe lag er bei 2,001 ms. Der kurze Lauf grenzt die Last durch gleichzeitig laufende Geräteabfragen ein. Seine Streuung lässt keine feste absolute Verbesserung ableiten.

Der gemeinsame Abruf lädt nur die für die Ansicht benötigten Felder zusammen mit dem Live-Schalter. Die Authentifizierung und der Gerätescope werden weiterhin ausgewertet. Das Hintergrund-Polling verwendet einen eigenen Event-Loop, der beim Deaktivieren ausstehende Abfragen abbricht. Die Wiederholung verwendete dieselbe Stichprobenzahl und denselben Simulatoraufbau.

| Phase nach Änderung | Median | p95 | Maximum |
| --- | ---: | ---: | ---: |
| Beta aus | 15,882 ms | 34,603 ms | 46,444 ms |
| Beta ein | 14,310 ms | 32,173 ms | 45,248 ms |

Der Aufschlag beträgt in dieser Messung −7,0 %. Das relative 20-%-Budget ist in diesem Simulatorlauf eingehalten. Der simulierte P2S lieferte in beiden Phasen in 120 von 120 Stichproben laufenden Status. Der Referenzstatus blieb frisch. Wegen der Streuung der Basiswerte ergibt sich daraus kein allgemeiner Geschwindigkeitsgewinn. Eine Messung an realen Referenzgeräten findet für diese Beta nicht statt.

## Offene Freigaben

Es steht kein physisches Moonraker-Gerät zur Verfügung. Die konkrete Modell-, Firmware-, Slicer- und API-Kombination sowie der Mischbetrieb mit dem P2S bleiben deshalb ungeprüft; das ist das im ersten Abschnitt benannte Restrisiko. Referenzdaten, Prüfumfang der Softwarenachweise und Rücknahmeweg stehen in der [Hardwarematrix](../../docs/hardware-acceptance.md#moonraker-datei--und-auftragsbeta) und im [Prüfplan](quickstart.md). Die Abnahme des nächsten regulären Releases und die Rückkehrprobe mit dessen Artefakt stehen aus. Die Schreibfreigabe bleibt eine Entscheidung für das konkrete Geräteprofil. Die Rückkehrprobe auf SQLite und PostgreSQL 16 ist oben dokumentiert.

Die lokale Beta-Anleitung enthält Einrichtung, Rechte, Kamera, Roh-G-Code, Queue, Klärung und Wiederherstellung. Für das Website-Wiki wurden die deutschen und englischen Abschnitte zu Einrichtung, Queue und Updates lokal ergänzt. Die Veröffentlichung steht aus. [Projektanleitung](../../docs/moonraker-beta.md) · [Release-Abnahme](release-acceptance.md)
