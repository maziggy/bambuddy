# PrusaLink-Beta in PrintOps

Ein lokaler PrusaLink-Drucker bekommt eine gemeinsame PrintOps-Drucker-ID für die Vorschau, die Zugriffsrechte und die Warteschlange. Die Lesevorschau zeigt Zustand, Temperaturen und, soweit vom Gerät gemeldet, den aktuellen Dateinamen und Fortschritt.

## Lesevorschau einrichten

1. Schalte als Administrator unter **Einstellungen → Geräteverwaltung → Geräte** die **PrusaLink-Beta** ein. Der Schalter ist ab Werk aus und wirkt sofort.
2. Wähle unter **Drucker → Drucker hinzufügen** die Anbindung **PrusaLink**. Gib die lokale HTTP(S)-Adresse und den API-Schlüssel des Druckers ein. Teste die Verbindung und speichere den Eintrag. Das optionale Modell lässt sich per Texteingabe suchen oder frei eintragen. Das Gerät erscheint im gemeinsamen Druckerraster.
3. Weise den Drucker in der Benutzerverwaltung den berechtigten Konten zu. Für eine optionale lokale Snapshot- oder MJPEG-Kamera verwende das Kamerafeld dieses Druckereintrags. Ein Schnappschuss erfordert den Gerätescope und das Kamera-Leserecht.

**Hinweis zu HTTPS:** PrintOps prüft das Zertifikat der Geräteverbindung ausschließlich gegen den Zertifikatsspeicher des mitgelieferten Pakets certifi. Der Zertifikatsspeicher des Betriebssystems und Zertifikate aus Umgebungsvariablen bleiben unberücksichtigt. Selbstsignierte Druckerzertifikate und Zertifikate einer eigenen Zertifizierungsstelle lehnt PrintOps deshalb ab; die Vorschau meldet für dieses Gerät einen Verbindungsfehler. Für HTTPS braucht es ein Zertifikat, dem certifi vertraut, üblicherweise über einen lokalen Reverse-Proxy. Im vertrauenswürdigen lokalen Netz bleibt die unverschlüsselte HTTP-Adresse zulässig. Kamera-Snapshots und MJPEG-Bilder ruft PrintOps unabhängig davon ab und vertraut dabei dem Standard-Zertifikatsspeicher des Systems; ein Zertifikat, das nur dort hinterlegt ist, wird für die Kamera akzeptiert, für die Geräte-API aber weiterhin abgelehnt.

Die Adresse und der Hinweis auf den hinterlegten Schlüssel stehen Administratoren in der Verwaltung zur Verfügung. Beim Wechsel der Adresse musst du den API-Schlüssel erneut eingeben. Die App-Einrichtung verwendet einen API-Schlüssel für die moderne lokale Schnittstelle.

Die erweiterte Druckerkarte bietet [Druckerinformationen, Aktualisieren und Verbindung testen](moonraker-beta.md#gerätezugriff) im Drei-Punkte-Menü.

## Roh-G-Code vormerken

1. Hinterlege in den Druckerdetails ein **G-Code-Profil** mit Slicer-Profilname, Druckermodell und Düsendurchmesser.
2. Lade die passende `.gcode`-Textdatei in der verwalteten Bibliothek mit der Option **Rohen G-Code für die Drucker-Beta speichern** hoch. Die derzeit geprüfte Dateistrecke umfasst einzelne Rohdateien und den USB-Speicher. `.bgcode` bleibt außerhalb dieses Ablaufs.
3. Wähle **G-Code vormerken**, den konkreten Drucker und das Material. Bestätige die freie Druckplatte. Fehlende Slicer-Metadaten dürfen Konten mit Änderungsrecht für den Drucker bestätigen. Derselbe Ablauf steht für archivierte Rohdateien über **Wiederholen** zur Verfügung.

Die Queue speichert die Datei- und Profilbindung. Für einen Gerätestart braucht der konkrete Profilstand eine Schreibfreigabe. Eine physische Geräteabnahme findet für diese Beta nicht statt, weil kein Referenzgerät verfügbar ist; maßgeblich sind die Softwareprüfungen. Bis zur Freigabe des Profilstands steht das Vormerken zur Verfügung.

Die [administrative Profilfreigabe und ihr Widerruf](moonraker-beta.md#profilfreigabe-erteilen-und-widerrufen) laufen über **Drucker → Bearbeiten**. Der Widerruf hält den Abgleich bereits gestarteter und ungeklärter Aufträge aufrecht.

## Auftragsstatus und Rückkehr

Im geprüften Softwareablauf überträgt PrintOps die Datei ohne Autostart und prüft die gespeicherten Bytes. Eine unklare Startantwort blockiert weitere Starts an diesem Drucker. Ein Abschluss erfordert ein Jobdetail mit derselben beobachteten ID und derselben USB-Datei. Geht dieses Detail verloren, bleibt der Auftrag zur Klärung. Ein Administrator kann ihn mit dokumentierter Beobachtung und frischem Leerlauf ohne Erfolgsbuchung schließen.

### Abschluss nur nach vorheriger Live-Beobachtung

Ein Abschluss wird nur erkannt, wenn der Druck vorher mindestens einmal live beobachtet wurde. Die Gegenprüfung des Endzustands braucht zwei Angaben aus dieser Beobachtung: die Job-ID des laufenden Auftrags und den beobachteten Startzeitpunkt. Beide entstehen ausschließlich aus einer Statusabfrage während des Laufs.

Fehlt diese Live-Beobachtung, bleibt der Versuch ungeklärt. Das betrifft zum Beispiel einen Verbindungsverlust im Startfenster: PrintOps hat die Datei übertragen, sah den Auftrag aber nie als laufend. Der Auftrag wird dann nicht automatisch abgeschlossen, auch wenn das Gerät später ein passendes Jobdetail meldet. Er ist über die administrative Klärung zu schließen: ein Konto mit Administratorrecht und Gerätescope bestätigt eine frische Leerlaufbeobachtung und dokumentiert den Grund. Dabei entsteht keine Erfolgsbuchung; der Auftrag wird als geklärt und abgebrochen geführt.

Diese Grenze folgt aus dem Prüfpfad, nicht aus einem Gerätefehler: Ohne gespeicherte Job-ID und Startzeit lässt sich ein späteres Jobdetail keinem PrintOps-Versuch mehr sicher zuordnen.

Beim Deaktivieren stoppt die Vorschau für diesen Provider sofort. Bereits gestartete und ungeklärte Versuche können im laufenden System weiter beobachtet werden. Die Vollwiederherstellung deaktiviert alle drei Beta-Schalter und widerruft Schreibfreigaben. Der Ablauf zum Versionswechsel steht in der [Anleitung zur Rückkehr](moonraker-beta.md#auf-die-version-vor-der-beta-zurückkehren). Eine Geräteabnahme findet für diese Beta nicht statt; die Softwarenachweise und die offenen Hardwarepunkte stehen in der [Hardwarematrix](hardware-acceptance.md#weitere-beta-adapter).
