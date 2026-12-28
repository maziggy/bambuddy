# PrintOps und Lexware Office: Funktionsabgleich und Ausbaupfad

Dieses Dokument hält den Abgleich zwischen PrintOps und Lexware Office fest, auf
dem die Ausbauplanung im Business-Bereich beruht. Es ersetzt keine
Haushaltssoftware und keine Buchhaltung: PrintOps bereitet Belege und Zahlen vor,
Lexware Office bleibt für Buchführung, Abschluss und Meldungen zuständig.

Grundlage ist eine Aufnahme der **26 sichtbaren Funktionen** von Lexware Office im
Dezember 2026. Die Aufwandsangaben sind Schätzungen aus dieser Aufnahme, keine
Zusagen; sie schwanken mit dem Umfang der Belegarten, die tatsächlich gebraucht
werden.

## Was in PrintOps bereits vorhanden ist

Der Vergleich steht nicht auf einer grünen Wiese. Vorhanden sind unter anderem:

- `customer.py`, `commerce.py`, `commercial_document.py` und `document_layout.py`
  mit Kunden, Aufträgen, Belegen und Layouts.
- `procurement.py`, `warehouse_article.py`, `stock_reservation.py` und
  `number_sequence.py` mit Beschaffung, Lagerartikeln, Reservierungen und
  Nummernkreisen.
- `equipment.py` und `services/equipment_costs.py` mit Gerätekosten und
  Maschinenstundensatz.
- Zehn Lexware-Dienste (`lexware_client`, `lexware_sync`, `lexware_imports`,
  `lexware_mapping`, `lexware_documents`, `lexware_document_finance`,
  `lexware_document_originals`, `lexware_connections`, `lexware_documents`) sowie
  die Routen `lexware.py` und `lexware_documents.py`.
- Aus Release 1.2.8.5: Bestandsprüfung, Verbrauchshistorie, 30-Tage-Prognose,
  Übernahme von Materialbedarf in die Einkaufsliste, Bestellentwürfe aus
  Einkaufslisteneinträgen, Teil- und Restlieferungen, konfigurierbare Nummern.

Die Integration ist damit vorhanden — was fehlt, ist der durchgängige Belegfluss
in der Oberfläche und die Übernahme von Druckleistungen als Position.

## Stand der 26 Funktionen

### Vollständig vorhanden (3)

| # | Funktion |
| ---: | --- |
| 1 | Übersicht offener Posten mit manueller Zahlungserfassung |
| 2 | Kunden- und Lieferantenverwaltung |
| 3 | Umsatzstatistiken und Reports |

### Teilweise vorhanden (10)

| # | Funktion |
| ---: | --- |
| 4 | GoBD-Langzeitbelegarchiv |
| 5 | Mobile Belegerfassung und -prüfung |
| 6 | Angebote und Auftragsbelege einschließlich Rechnungen |
| 7 | Artikel- und Leistungskatalog |
| 8 | Mahnungen und Zahlungserinnerungen |
| 9 | Besondere Rechnungstypen |
| 10 | Kundenhistorie |
| 11 | Aufgaben und Erinnerungen, mit den vorhandenen Kundennotizen |
| 12 | Datei-Uploads und Kundenakte |
| 13 | Liquiditätsplanung |

### Fehlt (13)

| # | Funktion |
| ---: | --- |
| 14 | Rechnungen an Lexware übertragen |
| 15 | Umsatzsteuerprognose |
| 16 | USt-Voranmeldung und Zusammenfassende Meldung |
| 17 | Elektronisches Kassenbuch |
| 18 | GuV und EÜR |
| 19 | BWA |
| 20 | Anlagenverwaltung |
| 21 | Belegeingang per E-Mail |
| 22 | Serienrechnungen |
| 23 | Online-Kundenportal |
| 24 | Multibanking |
| 25 | Automatischer Zahlungsabgleich |
| 26 | Überweisungen für offene Belege |

## Ausbaupfad nach Priorität

| Prio | Umfang | Empfehlung | Aufwand |
| ---: | --- | --- | --- |
| 1 | Angebote, Auftragsbestätigungen, Lieferscheine und Rechnungen durchgängig in der Oberfläche bearbeiten. Lagerartikel und Druckleistungen als Positionen übernehmen. XRechnung, ZUGFeRD, Abschlags-, Teil-, Schluss- und EU-Rechnungen in der Oberfläche zugänglich machen. | Zuerst in PrintOps | 4–7 PW |
| 2 | Eingangsbelege und E-Rechnungen importieren, prüfen und zuordnen. Originale, Belegverlauf und Exporte erhalten. Beim Wechsel aus Lexware Bestandsbelege und Nummernkreise berücksichtigen. | In PrintOps | 4–7 PW |
| 3 | Offene Posten, Zahlungserinnerungen und Mahnungen vervollständigen. Bankdateien importieren, Zahlungen zur Zuordnung vorschlagen und per Bestätigung erfassen. Belege und Zahlungsdaten für die Buchhaltung exportieren. | In PrintOps | 3–5 PW |
| 4 | Kundenhistorie, Aufgaben, Wiedervorlagen, Kundenakte und Kundenportal ergänzen. Serien- und Sammelrechnungen, E-Mail-Belegeingang, mobilen Belegscan mit Texterkennung und Liquiditätsvorschau ausbauen. | Später in PrintOps, nach Bedarf | 10–18 PW |
| 5 | Buchungsjournal, Konten, Buchungsperioden und Korrekturen als Grundlage für Umsatzsteuerprognose, EÜR, GuV und BWA. | Vorerst in Lexware oder einer anderen Buchhaltung | 18–30 PW |
| 6 | Elektronisches Kassenbuch, Anlagenverwaltung mit Abschreibungen, USt-Voranmeldung und Zusammenfassende Meldung samt elektronischer Übermittlung. | Vorerst über Buchhaltung, Steuerberatung oder Behördenportal | 12–24 PW |
| 7 | Multibanking, laufender automatischer Zahlungsabgleich und Überweisungen aus PrintOps. | Vorerst extern, später bei Bedarf über einen Banking-Anbieter | 8–16 PW |

Jede Stufe liegt als eigenes Issue im Repository:

| Stufe | Issue |
| ---: | --- |
| 1 | [#638](https://github.com/ichwars/PrintOps/issues/638) |
| 2 | [#639](https://github.com/ichwars/PrintOps/issues/639) |
| 3 | [#640](https://github.com/ichwars/PrintOps/issues/640) |
| 4 | [#641](https://github.com/ichwars/PrintOps/issues/641) |
| 5 | [#642](https://github.com/ichwars/PrintOps/issues/642) |
| 6 | [#643](https://github.com/ichwars/PrintOps/issues/643) |
| 7 | [#644](https://github.com/ichwars/PrintOps/issues/644) |

Die Stufen 1 bis 3 werden in PrintOps gebaut, die Stufen 5 bis 7 bleiben bewusst
außerhalb: eine eigene Buchführung ist kein Nebenprodukt einer
Fertigungsplattform, und die Übermittlung an Finanzverwaltung oder Bank ist ein
Zulassungsthema, kein Feature.

## Was PrintOps bewusst nicht wird

- Keine eigene Buchhaltung mit Kontenrahmen, Buchungsperioden und Abschluss.
- Keine Übermittlung an Finanzverwaltung oder Bankinstitute aus PrintOps heraus.
- Keine Steuerberatung. Belege und Zahlen werden aufbereitet und exportiert, die
  Bewertung bleibt beim Steuerberater.

## Nahtstelle zu einer offenen Aufgabe

Priorität 1 verlangt **Druckleistungen als Position**. Dafür braucht ein
abgeschlossener Drucklauf einen Maschinenanteil in seinen Kosten. Der
Stundensatz existiert bereits
(`backend/app/services/equipment_costs.py`, `Printer.hourly_rate`) und wird in der
Kalkulation verwendet, aber nicht in die Kosten eines gelaufenen Drucks
übernommen. Diese Lücke ist als eigenes Issue erfasst und sollte vor oder mit
Priorität 1 geschlossen werden, sonst hat die Position keinen belastbaren Wert.
