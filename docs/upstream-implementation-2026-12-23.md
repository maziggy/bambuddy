# PrintOps: Prüfbasis des Upstream-Abgleichs ab 23. Dezember 2026

Dieses Dokument begründet die neue Prüfbasis für `tools/compare_upstream.py`. Der
vorherige Stand steht in [upstream-implementation-2026-10-11.md](upstream-implementation-2026-10-11.md);
die dortigen 36 Punkte und die 17 optionalen Erweiterungen aus
[optional-upstream-implementation-2026-10-14.md](optional-upstream-implementation-2026-10-14.md)
bleiben als historische Bestandsaufnahme erhalten und gelten weiter.

## Prüfstand

| Seite | Commit | Datum |
| --- | --- | --- |
| PrintOps | `98861e23b` | 23.12.2026 |
| Bambuddy, neue Prüfbasis | `a3b38bce6` | 11.12.2026 |
| Bambuddy, aktueller `main` | `bae18bc50` | 23.12.2026 |
| Gemeinsamer Vorfahr | `259da3f18` | 09.07.2026 |

Die Prüfbasis liegt bewusst nicht auf dem heutigen `main`. Zwischen `a3b38bce6`
und `bae18bc50` liegen zehn Upstream-Commits, die nicht Teil dieses Abgleichs
waren; sie bleiben damit als offen sichtbar, statt durch eine zu weit gezogene
Basis stillschweigend als geprüft zu gelten.

## Was geprüft wurde

Grundlage war ein vollständiger, ausschließlich lesender Abgleich:

- Bambuddy als Bare-Clone außerhalb des Repos, PrintOps dort nur als zweiter
  Remote; der Arbeitsstand in PrintOps wurde nicht verändert.
- `tools/compare_upstream.py` über die gesamte Divergenz, also alle 3015
  fehlenden Bambuddy-Commits gegen die 1475 eigenen.
- Modul- und Symbolvergleich beider Bäume (`git ls-tree`, `git grep`).
- Die offenen Issues und Pull Requests beider Projekte, einschließlich des
  `upstream-sync`-Registers in PrintOps.

Zahlenbild der Divergenz:

| Kennzahl | Anzahl |
| --- | ---: |
| Fehlende Bambuddy-Commits | 3015 |
| Eigene PrintOps-Commits | 1475 |
| Davon mit identischem Patch | 1 |
| Artefakt-Commits (Bug-report-Logs, Screenshots, `BACKERS`, `CHANGELOG`, `Rebuilt frontend`) | 945 |
| Test-Commits | 377 |
| Changelog-Einträge der Upstream-Versionen 1.2.5 bis 1.4.0 | 1147 |

Ein einziger identischer Patch bei 3015 Commits ist der eigentliche Befund: der
Fork hat nichts übernommen, sondern parallel entwickelt. Der Commit-Zähler ist
deshalb kein Fortschrittsmaß, und ein pauschaler Nachvollzug würde rund 950
Artefakt-Commits in dieses Repository ziehen.

## Ergebnis: elf Befunde, zehn Issues

Aus rund 1700 inhaltlichen Änderungen haben elf Punkte den Filter für dieses
Produkt passiert. Sie liegen als Issues vor, in Abarbeitungsreihenfolge:

| Issue | Thema | Upstream-Bezug |
| --- | --- | --- |
| #624 | Bibliotheksordner brauchen einen Eigentümer | `upstream-sync` |
| #625 | Start ungeprüfter Aufträge braucht ein eigenes Recht | `upstream-sync` |
| #626 | Spulen-IDs beim CSV-Export und -Import erhalten | `upstream-sync` |
| #627 | Verbrauch bei Abbruch, Runout und AMS-Backup prüfen | `upstream-sync` |
| #628 | Backup und Restore gegen laufende Datenbank absichern | `upstream-sync` |
| #629 | Fremdmodell-G-code serverseitig ablehnen | `upstream-sync` |
| #630 | Plattenfreigabe je Datei und Auftrag | `upstream-sync` |
| #631 | Queue-Jobs mit Auftragsnummer versehen | eigene Funktion |
| #632 | Auftrag mit Produktionsbatch verknüpfen | eigene Funktion |
| #633 | Maschinenstundensatz je Drucklauf in die Kosten übernehmen | eigene Funktion |

Die letzten drei tragen bewusst kein `upstream-sync`: sie gehören zur
Business-Linie und sollen nicht in jedem Wochenlauf als Upstream-Punkt
mitgezählt werden.

## Bewusst nicht übernommen

| Upstream-Funktion | Begründung |
| --- | --- |
| Kunden-Guthaben, `finance_balance`, eigene Finanzseite | PrintOps stellt Rechnungen; eine Guthabenführung zieht Buchhaltungspflichten nach sich, die bewusst an Lexware delegiert sind. |
| Annoncen-Feed der Bambuddy-Maintainer | Maintainer-Infrastruktur eines fremden Projekts, kein Releasekanal von PrintOps. |
| ManyFold, OctoEverywhere, MCP-Endpunkt | Drittintegrationen ohne Bestands-, Rechte- oder Druckerbezug. |
| Plattenwechsler-Magazin, BIQU Panda Breath | Setzen Hardware voraus, die nicht betrieben wird. |
| Spulen-Presets je Druckermodell (Bambuddy #149) | PrintOps löst Presets über `preset_resolver` und `spool_filament_preset`; das Upstream-Modell läuft daran vorbei. |
| Weitere Sprachen (pl, ru, sv), Währungen DOP/EGP, Provider-Sortierung | Reiner Komfort ohne Produktbezug. |
| Dependency- und Advisory-Blöcke | Überwiegend `npm audit`/`pip-audit`-Hygiene. PrintOps führt mit `react-router` 8 einen anderen Major; die 7.x-Advisories sind nicht übertragbar, der eigene Audit-Stand bleibt maßgeblich. |

Zur Klarstellung, weil der Punkt im Upstream-Changelog wie eine Lücke aussieht:
der Maschinenstundensatz existiert in PrintOps bereits
(`backend/app/services/equipment_costs.py`, `Printer.hourly_rate`) und wird in
der Kalkulation verwendet. Offen ist nur die Übernahme in die Kosten eines
tatsächlich gelaufenen Drucks (#633).

## Triage des `upstream-sync`-Registers

Das Register führte 165 Issues, davon waren 28 offen. Diese 28 wurden einzeln
neu bewertet:

| Entscheidung | Anzahl | Issues |
| --- | ---: | --- |
| Behalten | 8 | #126, #291, #311, #312, #417, #451, #466, #468 |
| Behalten, als optional markiert | 5 | #434, #438, #453, #454, #474 |
| Geschlossen, Software in `main`, Rest ist Geräteabnahme | 9 | #293, #296, #298, #307, #308, #314, #410, #465, #469 |
| Geschlossen als bewusst nicht | 6 | #149, #150, #323, #435, #449, #455 |

Die neun Geräteabnahmen tragen jetzt das Label `device-acceptance` und bleiben
über einen Filter auffindbar. Ihr Anteil war der Grund, warum der Stapel größer
wirkte als er war: bei ihnen ist die Software fertig, offen ist allein die
Abnahme an physischer Hardware.

`#311` bleibt mit `#126` verknüpft und nicht zusammengelegt, damit die
Sicherheitsprüfung aus `#126` ihren eigenen Verlauf behält. `#312` ist als `bug`
eingeordnet: die Anzeige meldet beim Trocknen ein belegtes Fach, das leer ist.

## Offen nach dieser Basis

Zehn Bambuddy-Commits zwischen `a3b38bce6` und `bae18bc50` sind nicht geprüft.
Sie erscheinen im nächsten Lauf als „neu seit der Prüfbasis" und werden dort
einzeln bewertet — nicht pauschal als übernommen.
