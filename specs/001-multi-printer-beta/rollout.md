# Geräteabnahme und Rollout der Drucker-Beta

Für diese Beta wird keine physische Geräteabnahme durchgeführt, weil kein Contributor ein Referenzgerät besitzt. Maßgeblich sind die Softwarenachweise. Die Geräte- und Laufprotokollschritte dieser Seite bleiben als Vorlage für einen späteren Lauf stehen und sind kein Gate dieser Beta.

## Prüfstand und Freigabe

Die Beta mit administrativer Profilfreigabe wurde auf Hauptbranch `72a124730` für die CI zusammengeführt. Der Hauptbranch änderte seit der zuvor integrierten Fassung `d694a614` ausschließlich Dokumentation. Der [WP7-Volltest und Parallelversuch](wp7-octoprint.md#wp7-volltest-und-parallelbetrieb) belegt den früheren Softwarestand `1abcd7049`. Der Volltest des Profilfreigabestands und die Prüfung des CI-Kandidaten sind eigene Nachweise.

| Stufe | Vorhanden | Zur Freigabe offen |
| --- | --- | --- |
| G1 · Interne Beta | Softwareabnahme für Moonraker, PrusaLink und OctoPrint auf `64068d806` bestanden. | Zuordnung der Release-Artefakte zum ausgelieferten Commit. |
| G2 · Schreibende Gerätebeta | Profilfreigabe, Roh-G-Code-Queue, Wiederanlauf und Abschluss der simulierten Aufträge sind softwareseitig abgenommen. | Für den konkreten Einsatz gilt die administrative Freigabe je gespeichertem Geräteprofil. Physische Geräteabnahme für diese Beta nicht durchgeführt. |
| G3 · Regulärer Release | Auslieferung im nächsten regulären Release mit drei standardmäßig ausgeschalteten Beta-Schaltern festgelegt. Wiki und Changelog lokal abgeglichen. [Release-Abnahmeplan](release-acceptance.md). | Exakten Release-Commit und stabilen Tag zuordnen, abgestimmte Dokumentation veröffentlichen und die ausgelieferten Artefakte abnehmen. |

### Softwareabnahme auf main

Am 28.12.2026 auf `64068d806` abgeschlossen. Die vollständige Hauptbranch-CI enthält 21 erfolgreiche Jobs. Der redaktionelle PR-Job wurde beim Push übersprungen. Host- und Docker-Backend-Suite, PostgreSQL-Migrationsprüfung, Frontend-Tests und Sprachparität, Produktionsbuild mit Browserprüfung, Containerprüfung und PrintOps PR Validation liefen erfolgreich. Auch CodeQL und Security Audit bestanden. [CI](https://github.com/ichwars/PrintOps/actions/runs/52078552385) · [CodeQL](https://github.com/ichwars/PrintOps/actions/runs/52078552296) · [Security Audit](https://github.com/ichwars/PrintOps/actions/runs/52078552360)

Zwei gezielte Backend-Prüfungen ergänzen den Zielstand.

- **Moonraker, AT-04.** Gebündelter Statusabruf mit dateibasiertem SQLite, separatem Simulatorprozess, neun HTTP-Quellen mit zwei absichtlichen Timeouts und simuliertem P2S. Je 120 Stichproben bei 1 Hz mit der regulären Einstellung von 600.000 Hashing-Runden für API-Schlüssel. p95 lag bei **79,744 ms aus und 78,417 ms ein (-1,66 %)**. Das Budget von +20 % ist eingehalten. Der P2S lieferte in allen 240 Antworten laufenden Druck und wechselnden Fortschritt. Der Referenzstatus blieb frisch.
- **Alle drei Adapter, AT-07/AT-08.** Drei getrennte HTTP-Simulatoren lieferten ihre eigenen Statusdaten, erholten sich nach einzeln ausgelösten Störungen und reagierten unabhängig auf die Schalter. In der gemeinsamen Queue wurden drei gleichnamige Dateien mit verschiedenen Inhalten überlappend übertragen. Die Profile wurden über die Admin-API freigegeben. Trotz verlorener OctoPrint-Startantwort gab es je einen Upload und einen Start. Ein neuer HTTP-Client glich alle Läufe eindeutig ab. Der wiederholte REST-Abgleich erzeugte insgesamt drei Abschlüsse und drei Drucklog-Einträge.

Der bisherige Dev-Nachweis für Karten, Menüs und den P2S stammt aus [#558](https://github.com/ichwars/PrintOps/pull/558). Auf dem Zielstand wurden die drei Varianten von „Drucker hinzufügen“ im Chromium-Produktionsbundle bei 390 Pixel Breite und verkleinertem Viewport erneut geprüft. Auswahl, Formular und Verbindungsprobe mit synthetischen Antworten funktionierten für alle drei Provider. Die lokalen Rollout-Proben unten belegen Upgrade, Vollrestore und Rückkehr auf SQLite und PostgreSQL 16 für die dort benannten älteren Stände.

Physische Geräteabnahme **nicht durchgeführt**. Die Abnahme gilt für die nachgewiesenen Softwarepfade. PrusaLink-`.bgcode` benötigt eine eigene Freigabe. Wiki und Changelog sind lokal abgeglichen. Der [Release-Abnahmeplan](release-acceptance.md) dokumentiert den verifizierten Rückkehrstand und die Prüfungen für den stabilen Tag, die ausgelieferten Artefakte und den regulären Updatekanal. [#510](https://github.com/ichwars/PrintOps/issues/510)

### Dokumentation und regulärer Release · #510

Die Wiki-Quellen für Drucker, Warteschlange und Sicherung/Updates sind auf Deutsch und Englisch ergänzt. Die Vorschau wurde aus den sechs aktuell ausgelieferten Artikeln erstellt. Sie erhält deren bestehende Abschnitte und ergänzt die Beta-Anleitung im Artikel und Inhaltsverzeichnis. Der Changelog beschreibt denselben Funktionsumfang unter `Unreleased`. Die Veröffentlichung folgt dem konkreten Release.

Moonraker, PrusaLink und OctoPrint sind als standardmäßig ausgeschaltete Beta-Funktionen für den regulären Release `1.2.8.8` vorbereitet. Die Aktivierung erfolgt pro Anbindung in der App. Die [Release-Abnahme](release-acceptance.md) hält den attestierten Rückkehr-Digest von `1.2.8.7` und die Prüfungen für das stabile Release fest.

### Administrative Profilfreigabe · #512

Ein angemeldetes Administrationskonto mit Zugriff auf das Zielgerät öffnet **Drucker → Bearbeiten**. Nach dem Speichern des G-Code-Profils kann es den angezeigten Stand freigeben oder die Freigabe widerrufen. Änderungen an Profil, Ziel oder Zugangsdaten setzen die Freigabe zurück. Die API weist veraltete Profil-Hashes ab und erlaubt den Widerruf auch bei ausgeschaltetem Betaschalter. Das Anwendungslog erfasst Geräte-ID, handelndes Konto, Profil-Hash und Freigabestatus bei Änderungen.

Der Widerruf sperrt neue Starts und das Fortsetzen. Pause und Abbruch bleiben für den gebundenen laufenden Auftrag verfügbar. Ein bereits reservierter Upload darf keinen Start mehr auslösen, auch nach sofortiger erneuter Freigabe. Bereits versandte Startanfragen und beobachtete Drucke bleiben an das ursprüngliche Profil gebunden. Positive Belege aus der Gerätebeobachtung können sie abschließen. Für ungeklärte Versuche bleibt die dokumentierte Klärung nach frisch bestätigtem Leerlauf möglich. Beim Vollrestore setzt PrintOps Geräteschalter und Profilfreigaben zurück. Bereits gesendete Versuche bleiben bei passender Geräte- und Profilzuordnung abgleichbar und administrativ klärbar. Ein zuvor nicht gesendeter Versuch kann nach dem Restore kein Startfenster öffnen.

Der lokale Funktionstest vom 13. Dezember 2026 lief mit drei separaten HTTP-Simulatoren. Nach dem Widerruf wechselte ein Versuch mit verlorener Startantwort von `unknown` zu `printing`. Bei zwei bereits laufenden Versuchen wurde die Freigabe während `printing` widerrufen. Der reguläre Abgleich verbuchte danach für jeden Versuch genau einen Abschluss, auch beim wiederholten Abgleich. Neue Starts und Steuerbefehle wurden abgewiesen. Ein separater Test widerrief und erneuerte die Freigabe während des Uploads und bestätigte, dass kein Start gesendet wurde. Die gezielten Backend-Prüfungen bestanden auf beiden unterstützten Datenbanken, einschließlich Gerätescope, veralteter Profil-Hashes, Migration und Vollrestore im jeweils anwendbaren Testaufbau. Dieser Lauf belegt die Funktion mit Simulatoren. Eine reale Geräteabnahme findet nicht statt; der Release-Nachweis steht aus.

## Gerätetests vorbereiten

Diese Schritte beschreiben eine Geräteprüfung für den Fall, dass später ein Referenzgerät zur Verfügung steht. Für diese Beta werden sie nicht ausgeführt.

1. Isolierte PrintOps-Instanz mit Authentifizierung, verifiziertem Build und eigenen Daten bereitstellen. Testkonto mit passendem Gerätebereich und lokalem API-Schlüssel anlegen. Ein administratives Konto führt Aufnahme und Schalterprüfung aus. Native Bedienung und physische Stoppmöglichkeit vor einem Schreibtest prüfen.
2. Für jeden Lauf Version und OCI-Digest, DB-Typ, Drucker/Host, Firmware, lokale API, API-Rolle, Proxy-Pfad, Slicer-Version, Modell, Düse und Profil-Hash protokollieren. Testdatei aus exakt diesem Profil frisch erzeugen. Zuordnung, sichtbare Zustände, Zeitpunkte, Versuch-ID und anonymisierte Belege erfassen. Schlüssel und Zugangsdaten bleiben in der isolierten Testinstanz.
3. Zuerst lesend prüfen. Schalter einzeln aktivieren, Verbindung testen, Gerätezuweisung und Status mit begrenzter Rolle prüfen. Mit fremder ID müssen Status und Kamera verborgen bleiben. Kamera je nach Ausstattung mit der am Druckereintrag zugeordneten lokalen Quelle prüfen. Andere angeschlossene Drucker nur mit bestehender Berechtigung und lesend als Vergleich beobachten.
4. Für den Schreibteil erst die konkrete Profilfreigabe prüfen. Eine reservierte `.gcode`-Datei mit passendem Modell, Düse und Material, bestätigter freier Platte und dokumentiertem Hash verwenden. Jeweils nur einen steuernden Bedienplatz nutzen. Ohne eindeutige Jobzuordnung bleibt der Versuch offen. Bei falschem Ziel, fremdem Auftrag, doppeltem Start, fehlerhafter Zählung oder Datenverlust den betroffenen Provider deaktivieren und den Versuch abgleichen.

| Kombination | Ausführung und Nachweis | Bestehensgrenze |
| --- | --- | --- |
| Moonraker · AT-04, AT-07, AT-08 | Single-Tool-Referenz und P2S lesend in einer Instanz beobachten. Mit dem [WP2-Aufbau](wp2-acceptance.md) eine simulierte Referenz und acht HTTP-Simulatoren prüfen; zwei reale Referenzen setzen verfügbare Referenzgeräte voraus. Je 120 Abfragen bei 1 Hz ein und aus, zwei verzögerte Antworten, Ausfall und Wiederverbindung. Für die spätere Schreibprobe Upload ohne Autostart, exakten Pfad, Pause/Fortsetzen und eindeutige Historienzuordnung in getrennten Testfällen prüfen. | Status frisch innerhalb zweier Pollintervalle, P2S-Fortschritt sichtbar, p95-Aufschlag höchstens 20 %. Endbeleg für genau den begonnenen Versuch und genau ein Eintrag. |
| PrusaLink · AT-07, AT-08, AT-11 | Moderne lokale API mit begrenztem Schlüssel. USB verfügbar und schreibbar, danach in einem getrennten Lauf fehlend oder schreibgeschützt prüfen. Vor dem Start Langname, FAT-Kurzname und Dateibytes am Ziel abgleichen. Statuszuteilung bei gleicher, leerer oder wechselnder Job-ID und erreichbarem Enddetail aufnehmen. `.bgcode` separat bewerten. | Ohne gültigen USB- und Dateibeleg bleibt der Start gesperrt. Nur die beobachtete Job-ID und die passende Datei dürfen den Lauf abschließen. Verschwindendes Jobdetail bleibt ungeklärt. |
| OctoPrint · AT-07, AT-08, AT-12 | Host, realer Drucker, API-Rolle und Proxy zusammen erfassen. Zuerst nur Status aus einem eingeschränkten Konto. Dann isoliert gleichnamige Dateien in verschiedenen Ordnern bzw. Speichern prüfen. Einen authentifizierten Endbeleg mit beobachteter Jobdatei vergleichen und in einem weiteren Lauf den Socket unterbrechen. | Fremder Drucker, Ordner oder Speicher führen zu keinem Kontrollbefehl. Eindeutiger positiver Endbeleg erzeugt genau eine Buchung. Ohne eindeutige Anmeldebestätigung steht der REST-Abgleich mit passendem Dateiverlauf zur Verfügung. |
| Mischbetrieb und Rücknahme · AT-08, AT-09, AT-10, AT-13 | Ein isolierter Testdruck mit verlorener Startantwort, Neuverbindung oder Neustart. Betroffenen Betaschalter umlegen und in einem getrennten Lauf die konkrete Profilfreigabe während eines aktiven bzw. ungeklärten Versuchs zurücknehmen. Queue, Archiv, Drucklog und gegebenenfalls Produktionsqualität abgleichen. Ein Profilwechsel wird getrennt geprüft. | Kein erneuter Start aus der Reservierung. Lauf bleibt abgleichbar. Keine Doppelbuchung und keine Gutschrift ohne passenden fachlichen Nachweis. Wiederherstellung startet mit ausgeschalteten Betaschaltern und widerrufenen Profilfreigaben. |

### Laufprotokoll je Referenz

| Eintrag | Zu erfassen |
| --- | --- |
| Herkunft | Testdatum mit Zeitzone, Prüfer, Abnahme-ID, App-Commit und Digest, DB-Pfadart, Drucker-/Hostmodell, Firmware, API und Netzweg. |
| Berechtigungen | App-Rolle und Gerätescope, Host-Rolle, separat bestätigte Fähigkeiten und Admin-Freigabe des Profil-Hashes. |
| Datei und Lauf | Slicer-Version, Modell, Düse, Profil- und Datei-Hash, Versuch-ID, gebundene Geräte-ID, Speicher und relativer Pfad. |
| Beobachtung | Erwartet und tatsächlich, Zeitpunkte von Upload, Start, Verbindungsverlust und Ende. Queue, Archiv, Drucklog und eventuelle Produktionswirkung. |
| Entscheidung | Geprüfte Fähigkeit, Ergebnis, anonymisierter Beleg, offene Abweichung und beobachtete Rücknahme. |

## Lokaler Rollout und Rückkehr

1. Vor dem Release Hauptbranch und ausgewählten Commit abgleichen. Den CI-Lauf für den exakten Commit und die beiden Architekturartefakte `linux/amd64` und `linux/arm64` zuordnen. Der lokale Probecontainer dient als amd64-Nachweis. Den späteren Registry-Manifest-Digest, die Attestation und die App-Version aus der tatsächlichen Pipeline belegen. [Auslieferungs- und Signierweg](../../docs/release-security.md).
2. Das stabile Versionsimage per verifiziertem Digest prüfen. Vor dem Release den aktuellen Stand von `latest` und `rc` erfassen. Nach dem regulären Release und der Promotion muss `latest` auf den geprüften stabilen Digest zeigen. Die Updateprüfung muss den Release auch mit ausgeschalteter Einstellung `include_beta_updates` anbieten. Die Geräteschalter wirken unabhängig davon.
3. Die Version der Testinstanz nach dem Start abfragen. Health, Authentifizierung, vorhandene Geräte-ID und Produktionsbundle prüfen. Für ein Upgrade vor dem Wechsel einen geprüften Snapshot und die alte Image-Referenz sichern. Die Stufen erst nach dokumentierter Abnahme freigeben. Änderungen am Wiki und an externen Referenzen folgen der vereinbarten Freigabe zur Veröffentlichung.
4. Bei Rücknahme zuerst neue Starts sperren und aktive oder ungeklärte Versuche klären. Nach dem Wechsel zur alten Version deren eigenen Vor-Beta-Datenstand wiederherstellen und Health, Anmeldung, Gerät und Daten prüfen. Den neueren Stand getrennt sichern. Aufträge und Buchungen seit dem Sicherungszeitpunkt abgleichen. [Rückkehr zur Vor-Beta-Version](../../docs/moonraker-beta.md#auf-die-version-vor-der-beta-zurückkehren).

Die [lesende Artefaktprüfung zum regulären Release](release-acceptance.md#lesende-artefaktprüfung) verbindet stabilen Tag, CI, Registry-Index und Attestation. Derselbe verifizierte Digest dient für die isolierte Laufzeit- und Rückkehrprobe.

## CI-Kandidat mit Profilfreigabe

Der Anwendungskandidat `bec40e042` auf Basis von `72a124730` liegt im lokalen Branch `codex/multi-printer-beta-ci`. Gegenüber dem Profilfreigabestand `60c64a1cf` ändern sich Dokumentation und die Modulbeschreibung des Statusadapters. Die Prüfung des Python-Syntaxbaums bestätigte denselben ausführbaren Anwendungscode. Lokale Vergleichsunterlagen gehören zum Arbeitszweig.

Der Backend-Volltest auf `60c64a1cf` ist mit **14.296 bestandenen und 52 übersprungenen Tests** abgeschlossen. Der erste koordinierte Lauf blieb nach einem Worker-Ausfall am Container-Speicherlimit bei 99 Prozent stehen. Vier Archiv-Zusammenführungstests meldeten in diesem Lauf `busy`. Der vollständige Nachlauf prüfte die Suite in vier unabhängigen Gruppen. Archiv-Zusammenführung, Vollbackup-Rundlauf und das Modul des beendeten Workers wurden separat ausgeführt. Alle Testgruppen und Einzelmodule endeten erfolgreich.

Das vorhandene [CI-Profil](../../.github/workflows/ci.yml) klassifiziert den Kandidaten als `full`. Ein Entwurfs-PR gegen `main` ordnet die Ausführung der Prüfung **PrintOps PR Validation** und der zugehörigen Backend-, Frontend-, Sicherheits- und Containerjobs zu. Dieser Abschnitt hält die damalige CI-Vorbereitung fest. Der spätere Hauptbranch-Lauf steht unter [Softwareabnahme auf main](#softwareabnahme-auf-main). Die Release-Pipeline und ihre Artefaktprüfungen folgen im gesonderten Releaseschritt.

Das lokale Linux-amd64-Prüfabbild zum gleichwertigen Anwendungsstand `40b2a4fa4` mit der ID `sha256:7c76b3db3c288c3071f9430b6fe24674ff0dcdcf41f7c0bc3b08ce204d5ef1e1` verwendet die bereits geprüfte Produktionsruntime und das neu gebaute Bundle. Im isolierten Lauf bestanden HTTP- und Bundle-Prüfung sowie Neuinstallation, Upgrade, Vollrestore, Rückkehr und erneuter Start mit SQLite und PostgreSQL 16. Die Profilfreigabe und der Widerruf liefen über die Admin-API. Nach dem Vollrestore waren Geräte- und Profilfreigaben zurückgesetzt. Die Abgleichfreigabe des ungeklärten Versuchs war zurückgesetzt und der vor dem Start widerrufene Versuch blieb gesperrt.

Beim PostgreSQL-Vergleich stimmten je 3.291 Schemaobjekte bei Neuinstallation und Neustart sowie nach dem Upgrade der beiden Referenzversionen und deren Neustart überein. Ruff in der CI-Version, BasedPyright im gesperrten Baseline-Modus, Programmgrößen- und Abhängigkeitsprüfung waren erfolgreich. Auf der Frontend-Seite bestanden ESLint, TypeScript, Produktionsbuild mit Browser-Syntaxprüfung, alle zwölf Locales und die Mocker-Prüfungen. Für alle 4.444 Vitest-Fälle liegt ein erfolgreicher Lauf vor. Ein Modul wurde mit dem vollständigen Quelllayout separat wiederholt.

## Lokale Prüfergebnisse vor der Profilfreigabe

Der Backend-Volltest auf `e364b1e6c` endete fehlerfrei mit 14.294 bestandenen und 52 übersprungenen Tests. Wie bei WP7 liefen fünf Archivtests in einem eigenen Prozess. In der übrigen Suite bestanden mit vier Workern und `--dist=loadscope` 14.289 Tests bei 52 Übersprüngen in 14:22 Minuten. Ruff, das Quellgrößenlimit der zusammengeführten Dateien und die Abhängigkeitsgrenzen bestanden.

Der Produktionsbuild der Zusammenführung bestand TypeScript, alle zwölf Sprachkataloge und die Safari-16-Syntaxprüfung für 241 JavaScript-Dateien. Der Linux-amd64-Prüfcontainer nutzt die Produktionsruntime mit `1000:1000`. Die Prüfsimulation meldet `1.2.8.8rc1`. Diese Versionsangabe identifiziert nur die lokale Probe. Image-ID `sha256:c89d7884e71c355bc99fbca50017ed5915aa0c163c7afce3fc7ebb906cb7c81d`.

Im lokalen Rolloutversuch bestanden Neuinstallation, Ausgangsstand mit Daten, Upgrade, Vollrestore, Rückkehr und erneuter Start des getrennt gehaltenen Beta-Stands jeweils auf SQLite und PostgreSQL 16. Als Rückkehrabbild diente der lokal gebaute Vor-Beta-Hauptbranch `aab4d6e9f`. Der veröffentlichte Tag `v1.2.8.7` zeigt auf `0252c1236`. Die Probe mit dem tatsächlich ausgelieferten Registry-Abbild bleibt Teil der Release-Abnahme.

Die integrierte Fassung erhielt die ID des synthetischen Bestandsdruckers. Ihr Vollrestore behielt die drei synthetischen Profile und entfernte alle drei Schreibfreigaben. Die Geräteschalter standen danach auf aus. Die Vor-Beta-Version konnte ihr eigenes Backup in einer frischen Instanz einlesen. Der separate Beta-Datenstand enthielt nach der Rückkehr weiterhin seine eigene Änderung. Health, Admin-Anmeldung und ein ausgeliefertes JavaScript-Bundle wurden in den jeweiligen Instanzen geprüft.

Die gezielten Frontend-Prüfungen auf der integrierten Fassung bestanden mit 182 Fällen. Der wiederholte Funktionslauf mit drei getrennten Simulatorprozessen prüfte Ausfälle, Umschalten, drei überlappende Uploads, verlorene Startantwort und die drei einmaligen Abschlüsse. Die kurze Probe mit zehn Stichproben je Phase prüft die Integration. Die Latenzmessung mit 120 Stichproben je Phase steht im [WP7-Nachweis](wp7-octoprint.md#wp7-volltest-und-parallelbetrieb).

Die Registry-Vorprüfung fand für `1.2.8.7` und `latest` den gemeinsamen Manifest-Digest `sha256:fdb7e45fc39906ef869daf29db9e818d1bf3b64d795f0d2518de18868abccf35`. `rc` stand auf `sha256:242c5f48bd4794140fc17b06bcfb99d1bedfb8bdecb44555971be449990d0253`. Für `e364b1e6c` gab es zum Prüfzeitpunkt keinen GitHub-Actions-Lauf. Die verlinkte Wiki-Repository-Abfrage lieferte 404 und das native Wiki ist deaktiviert. Die Anleitungen für die drei Beta-Anbindungen liegen lokal im Projekt.

Im simulierten Release-Katalog erkannte die Update-API die Vorabversion nur bei aktivierter Beta-Präferenz. Das Umschalten änderte keinen der drei Geräteschalter. Umgekehrt ließ das Aktivieren der Geräte-Betas die Beta-Präferenz ausgeschaltet. Der gezielte Lauf bestand 52 Tests und fünf Subtests zur Update-API und Release-Prüfung.

Für die reguläre Windows-Auslieferung den Installer-Lauf am stabilen Tag und die Setup- und Upgrade-Probe erfassen. Der lokale OCI-Prüfcontainer belegt den Linux-amd64-Pfad.
