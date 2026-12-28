# Spezifikation der PrintOps-Mehrdrucker-Beta

**Stand** 12. Dezember 2026 · **Status** Planung · **Zielstand** PrintOps-Main `eaf10ea2`

PrintOps soll Bambu-Drucker und ausgewählte weitere FDM-Drucker in einer Installation verwalten. Die erste Beta deckt einen vollständigen Druckablauf für Klipper mit Moonraker ab. PrusaLink und OctoPrint folgen als einzeln freizugebende Beta-Wellen. Die Freigabe benennt jeweils die geprüften Geräte, Firmwarestände, Verbindungspfade und Slicer-Profile.

## Nutzerszenarien und Abnahme

### US1 · Lokalen Drucker einrichten und beobachten (P1)

Als Instanzadministrator richte ich einen lokalen Beta-Drucker mit manuell eingegebenen Verbindungsdaten ein. Berechtigte Nutzer sehen ihn neben den Bambu-Geräten und erkennen, wann der Status zuletzt bestätigt wurde.

- Bei deaktivierter Beta lassen sich für neue Beta-Drucker weder Einrichtung noch Verbindungsprobe oder Dispatch auslösen. Bestehende Bambu-Zugänge arbeiten wie bisher.
- Bei aktivierter Beta liefert eine erfolgreiche lesende Verbindungsprobe Gerätetyp, verfügbare Fähigkeiten und verwertbare Diagnose. Ein ungültiger Schlüssel, ein unerreichbarer Drucker und ein erreichbarer Druckserver ohne betriebsbereiten Drucker sind unterscheidbar.
- Nach Verbindungsverlust wird der Status sichtbar veraltet oder offline. Nach der Wiederverbindung wechselt er erst mit frischen Daten zurück. Unbekannte Sensordaten bleiben unbekannt.

### US2 · G-Code über die Warteschlange drucken (P1)

Als berechtigter Bediener lade ich eine bereits geslicte Datei in die Bibliothek, setze sie auf einen konkreten Beta-Drucker und verfolge den Druck bis zum Ergebnis. Ich kann einen eindeutig zugeordneten Druck pausieren, fortsetzen oder abbrechen, sofern Gerät und Druckzustand dies erlauben.

- Eine kompatible Datei mit passendem freigegebenem Geräteprofil und erforderlichen Materialinformationen durchläuft die vorhandenen Prüfungen. Ziel, Material und Dateifassung stehen vor dem Versand fest.
- Falsches Profil, falsches Dateiformat, belegter Drucker, eine ausstehende Plattenfreigabe oder fehlende Rechte führen zu einem verständlichen Grund. Der Scheduler startet hierfür keinen Druck.
- Ein Upload oder angenommener Startbefehl allein zeigt den Druck als ausstehend an. Erst die bestätigte Gerätebeobachtung zeigt ihn als laufend.
- Ein erfolgreicher Abschluss erscheint einmal in Verlauf und Archiv. Produktionsmengen folgen der vorhandenen Qualitätsbestätigung. Geschätzter oder unbekannter Materialverbrauch ist als solcher erkennbar.

### US3 · Verbindungsfehler und parallele Aufträge beherrschen (P1)

Als Bediener kann ich bei einem Zeitüberschreitungsfehler nachvollziehen, ob der Druck noch aussteht, läuft oder geklärt werden muss. Im selben Betrieb werden Bambu- und Beta-Drucker parallel bedient.

- Geht die Antwort beim Start verloren, wird die physische Aktion nicht automatisch wiederholt. Ein neuer Versuch ist erst nach eindeutig belegtem Nichtstart, gültigen Vorbedingungen und ausdrücklicher Bedienentscheidung zulässig.
- Nach App-Neustart, Gerätetrennung oder doppelter Meldung wird der Lauf nur mit belastbarer Identität zugeordnet. Ein extern begonnener oder gleichnamiger Druck übernimmt weder Auftrag noch Buchungen.
- Wenn ein Gerät weiterhin druckt, bleibt der Auftrag an dieses Gerät gebunden. Ein ungeklärter Zustand blockiert weitere Starts auf demselben Gerät, bis er anhand positiver Evidenz geklärt oder nach dokumentierter Prüfung manuell abgeschlossen wurde.

### US4 · Weitere lokale Schnittstellen nutzen (P2)

Als Betreiber kann ich nach Freigabe PrusaLink und OctoPrint getrennt aktivieren. Für Geräte ohne eine für den PrintOps-Auftragsablauf ausreichende Antwort bleiben die bereits geprüften lesenden Funktionen verfügbar.

- PrusaLink verwendet lokale Authentifizierung und das unterstützte Speicherziel. OctoPrint prüft seine eigenen Rollen und meldet serverseitig getrennte oder offline Drucker als nicht startbereit.
- Datei-, Steuerungs- und Abschlussgrenzen sind pro Gerät sichtbar. Funktionen ohne gesicherte Geräte- oder API-Unterstützung sind serverseitig gesperrt.

### US5 · Beta ausrollen und zurücknehmen (P1)

Moonraker, PrusaLink und OctoPrint werden mit dem nächsten regulären PrintOps-Release als Beta-Funktionen ausgeliefert. Alle drei Geräteschalter sind standardmäßig aus.

Als Administrator kann ich die Beta pro Installation und unterstützter Schnittstelle aktivieren, einen einzelnen Drucker zunächst lesend testen und dessen Dispatch gezielt freischalten. Bei Problemen kann ich neue Aufträge anhalten und laufende Drucke zu Ende beobachten.

- Beim Deaktivieren werden neue Verbindungsproben, Freischaltungen, Uploads und Starts blockiert. Ein bereits beobachteter Druck oder ungeklärter Start bleibt zur Zuordnung sichtbar. Berechtigte Bediener können einen wirksam zugeordneten aktiven Druck weiterhin pausieren oder abbrechen.
- Ein Upgrade mit bestehender Datenbank erhält Geräte, Warteschlange, Historie, Berechtigungen und Backups. Ein Rückkehrtest mit wiederhergestellter Sicherung ist Teil der Release-Abnahme.

## Umfang und Grenzen

| Welle | Verbindlicher Umfang | Freigabe |
| --- | --- | --- |
| 1 · Moonraker | LAN-Verbindung, Live-Status, Fortschritt, Temperaturen, Bibliotheksupload von `.gcode`, expliziter Zieldrucker, Warteschlange, Start/Pause/Fortsetzen/Abbruch, Wiederanlauf, Druckhistorie und Wiederholungsdruck aus dem gesicherten Quellartefakt | Softwareabnahme mit Simulator- und Testnachweisen. Es gilt keine Gerätefreigabe; wirksam bleiben der Beta-Schalter und die administrative Profilfreigabe je Gerät. Bestehende externe Kamera kann separat zugeordnet werden. |
| 2 · PrusaLink | Gleicher Grundablauf im Umfang der nachgewiesenen lokalen API. `.bgcode` erst nach nachgewiesener Parser-, Geräte- und Materialkompatibilität. | Softwareabnahme mit simulierten Antworten. Es gilt keine Gerätefreigabe; wirksam bleiben der Beta-Schalter und die administrative Profilfreigabe je Gerät. Bis dahin steht das Vormerken zur Verfügung, der Gerätestart erst nach Freigabe. |
| 3 · OctoPrint | Gleicher Grundablauf über ein lokales OctoPrint-Hostsystem. Druck aus dem lokalen Hostspeicher. | Softwareabnahme mit simulierten Antworten. Es gilt keine Gerätefreigabe; wirksam bleiben der Beta-Schalter und die administrative Profilfreigabe je Gerät. |
| Nachgelagerte Erweiterungen | Elegoo SDCP und weitere Hersteller-APIs, Cloud-Anbindung, automatische Suche, virtuelle Slicer-Hosts, internes Slicing, provider-native Kamera-Erkennung, Mehrwerkzeug/Mehrfarbwahl und Trocknung | Jeweils eigener Umfang. Ein Geräte- und Firmwarebeleg wird für diese Erweiterungen gesondert benannt. |

Die Beta nutzt explizit gewählte Einzelgeräte. Automatische Modell- und Standortzuweisung stehen für Beta-Geräte zunächst aus. Fremd gestartete Drucke erscheinen als Gerätebeobachtung ohne Zuordnung zu einem PrintOps-Auftrag. Aufnahme fremder Dateien und providerübergreifende automatische Modellzuweisung können darauf aufbauen.

## Funktionale Anforderungen

- **FR-001** Beta und Schnittstellen sind standardmäßig aus. Nur berechtigte Instanzadministratoren schalten sie frei. Bei ausgeschalteter PrintOps-Authentifizierung bleiben Beta-Einrichtung und alle Beta-Gerätebefehle gesperrt. Jedes neue Beta-Gerät startet im Lesemodus.
- **FR-002** Einrichtung, Probe und Ändern validieren Adresse, Transport, Profil und Authentifizierung. Der Typ eines bestehenden Druckerdatensatzes bleibt unveränderlich.
- **FR-003** PrintOps normalisiert Betriebszustand, Temperatur, Fortschritt, Job und Zeitpunkt. Unbekannte Werte bleiben unbelegt. Online, stale und offline sind unterscheidbar.
- **FR-004** Die Oberfläche zeigt Beta, geprüfte Fähigkeiten, verständliche Fehler und den Freigabestatus. Die Sprachkataloge bleiben vollständig synchron.
- **FR-005** Druckerbereich, Datei- und Auftragsrechte, Eigentum und API-Schlüssel-Grenzen gelten bei UI, API und Hintergrundbearbeitung. Geheimnisse erscheinen weder in Antworten, URLs und Diagnose noch in ungeschützten Exporten.
- **FR-006** Polling, Upload und Start eines Beta-Geräts blockieren weder Bambu-Verarbeitung noch API/UI. Jede Geräteoperation hat begrenzte Wartezeiten. Offline und Wiederverbindung führen zu begrenzten, unabhängigen Abfragen je Gerät.
- **FR-007** Die Bibliothek kann freigegebenen rohen G-Code erkennen, begrenzt einlesen und eindeutig typisieren. Bestehende Archiv- und Bambu-3MF-Prüfungen gelten weiterhin.
- **FR-008** Ein Auftrag bindet ein konkretes Gerät und eine unveränderliche Quellfassung. Format, Slicer-/Zielprofil, Maschinenkonfiguration, Düse und Single-Tool-Umfang werden überprüft. Bei fehlenden Metadaten kann ein Berechtigter die Eignung für genau diesen Dateihash und dieses Profil dokumentieren. Explizite Widersprüche sind nicht übersteuerbar.
- **FR-009** Bestehende Material-, Benutzer-, Platten-, Termin-, Auftrags- und Belegungsregeln bleiben wirksam. Wenn eine bestehende Policy Material- oder Belegungsnachweise verlangt, wartet der Auftrag bis zum Nachweis.
- **FR-010** Der Scheduler beansprucht Auftrag und Gerät atomar. Ein erfolgreicher Upload erlaubt den Start erst nach erneuter Prüfung der Sperren und einer dauerhaften Bindung des Startversuchs.
- **FR-011** Nur frische, identifizierbare Gerätebeobachtung bestätigt einen Start. Ein belegter Nichtstart, eine Ablehnung und ein unklarer Start haben verschiedene Folgen. Keine automatische Wiederholung eines mehrdeutigen physischen Befehls.
- **FR-012** Pause, Fortsetzen und Abbruch erfordern vorhandene Gerätefähigkeit, erlaubten Zustand, Rechte und gültige Zuordnung. Der sichtbare Zustand folgt dem Gerät.
- **FR-013** Unterbrochene Starts und laufende Drucke werden nach Timeout, Verbindungs- oder App-Neustart abgeglichen. Fehler oder fehlende Identität halten den Auftrag zur Prüfung. Externe oder alte Läufe ändern keine fremden Aufträge.
- **FR-014** Ein belegtes Ende erzeugt einen einzelnen Drucklauf, einen Archivbezug und höchstens eine Material-/Produktionsverbuchung nach bestehender fachlicher Policy. Unbekannte Messwerte lösen keine fiktiven Buchungen aus.
- **FR-015** PrintOps unterscheidet Abschluss, Abbruch, Fehler und ungeklärtes Ende. Eine Qualitätsbestätigung bleibt bei Produktionsaufträgen erforderlich. Wiederholungsdrucke prüfen die aktuelle Zielkompatibilität erneut.
- **FR-016** Deaktivieren und Rollback stoppen neue physische Aufträge und bewahren bestehende Zuordnungen, Verlauf und Daten. Ungeklärte Jobs bleiben bis zur Klärung gesperrt.
- **FR-017** SQLite und PostgreSQL behalten beim Upgrade und erneuten Start alle Bestandsdrucker, deren Zugangsdaten, Berechtigungen, Queue und Archive. Die Sicherung und Wiederherstellung sind getestet.
- **FR-018** Diagnose und Betriebsdokumentation nennen freigegebene Konfigurationen und Grenzen. Hardware-Nachweise halten Versionen und beobachtete Ergebnisse fest.
- **FR-019** PrusaLink wird pro nachgewiesener Datei- und Jobfähigkeit aktiviert. Fehlt für den lokalen Speicher oder die Erkennung des Abschlusses ein belastbarer Nachweis, bleibt der entsprechende schreibende Ablauf gesperrt.
- **FR-020** OctoPrint wird mit eigenem Berechtigungscheck, Host- und Druckerstatus sowie eindeutigem Job-/Dateipfad integriert. Ein verbundener OctoPrint-Server mit getrenntem Drucker ist kein startbares Ziel.
- **FR-021** Erfolgreiche Bambu-Import-, Druck-, AMS-, Warteschlangen- und Wiederanlauffälle sowie bisherige Bedien- und API-Konventionen bleiben kompatibel.
- **FR-022** Der Netzwerkzugriff bleibt auf das konfigurierte und geprüfte lokale Druckerziel begrenzt. Zugangsdaten werden nur an dieses Ziel gesendet. Datei-Downloads und Uploads halten Größenlimits, validierte Pfade und Aufräumregeln ein.

## Zentrale Entitäten

- **Druckerprofil und Verbindung** mit unveränderlicher Schnittstelle, Geräteprofil, optionalem Zugang und Lesemodus oder freigegebenem Dispatch.
- **Druckdatei und Kompatibilitätsnachweis** mit Dateiformat, Hash, Profil, Materialinformationen und validiertem Ziel.
- **Dispatch-Versuch, Gerätejob und Drucklauf** mit dauerhafter Zuordnung zu Auftrag, Gerät und Datei sowie eindeutigem bestätigtem Ergebnis.
- **Kompatibilitäts- und Abnahmenachweis** mit Modell, Firmware, API-/Hostversion, Slicer-Profil und geprüften Fähigkeiten.

## Messbare Erfolgskriterien

| ID | Freigabekriterium |
| --- | --- |
| SC-001 | Aktivierung aus frischer und migrierter Installation, Lesemodus und Rollentrennung bestehen zu 100 % in der festgelegten Abnahmematrix. |
| SC-002 | Für die freigegebene Kombination weist ein vollständiger PrintOps-Queue-Durchlauf das richtige Ziel, den korrekten Archiveintrag und genau eine Abschlussbuchung je Lauf nach. Vorhandene Geräte- und Protokollbelege decken die unverändert übernommenen Fälle ab. |
| SC-003 | Nach simuliertem Antwortverlust, Neustart, Paralleltick und wiederholten Ereignissen werden null doppelte Starts, falsche Zuordnungen oder Doppelbuchungen beobachtet. |
| SC-004 | Bei einem simulierten Bambu-Zustand und acht bis neun simulierten HTTP-Druckern blockieren parallele Timeouts keinen Bambu-Auftragsfortschritt; der neunte Simulator übernimmt die Rolle der fehlenden Moonraker-Referenz. Die p95-Antwortzeit des lokalen Status-Leseendpunkts steigt im kontrollierten Vergleich um höchstens 20 % gegenüber demselben Build mit ausgeschalteter Beta. Läufe über dem Budget und ihre Ursachen stehen im Messprotokoll der [WP2-Abnahme](wp2-acceptance.md) und der [WP5-Softwareabnahme](wp5-software-acceptance.md); eine Auswahl unter mehreren Läufen ersetzt die Messung nicht. |
| SC-005 | Falsches Zielprofil, Format, Scope und unbekannte oder unzulässige Gerätefähigkeit führen in allen Negativfällen zu null physischen Startbefehlen. |
| SC-006 | Frische Statusupdates erscheinen bei aktiver Standardabfrage innerhalb zweier Pollintervalle. Veraltete Werte werden innerhalb der im Plan dokumentierten Grenzen als stale angezeigt. |
| SC-007 | Wiederholtes Upgrade und Restore bewahren alle geprüften Bambu- und Beta-Datensätze auf SQLite und PostgreSQL. Reine Deaktivierung lässt einen bereits gestarteten oder unklaren Lauf beobachtbar. |
| SC-008 | Für jede freigegebene Konfiguration existieren Messwerte und anonymisierte Belege zu Upload, Start, Pause, Fortsetzen, Abbruch und Abschluss. Solange keine Geräteabnahme vorliegt, stammen sie aus simulierten Antworten und Integrationstests; Belege von realer Hardware ersetzt das nicht. Mindestens ein Wiederholungsdruck und ein sichtbarer Verbindungsabbruch sind nachgewiesen. |
| SC-009 | Betroffene Backend-, UI-, i18n-, Build-, Sicherheits- und Bambu-Regressionsprüfungen bestehen am freizugebenden Stand. Wiki und Fehlerdiagnosen nennen denselben Umfang wie die Freigabematrix. |

## Annahmen

Die Beta ist eine lokale FDM-Integration. Die [Adapterschicht](research.md#d1--gemeinsame-adapterschicht) dokumentiert die gemeinsamen Protokoll- und Integrationsfälle. PrintOps weist die eigenen Berechtigungs-, Dispatch-, Zuordnungs- und Lastgrenzen nach. Gerätespezifische Freigabefragen werden für diese Beta nicht mit Referenzhardware beantwortet, weil kein Contributor ein Referenzgerät besitzt; an ihre Stelle treten die Softwarenachweise der jeweiligen Abnahmeseite.
