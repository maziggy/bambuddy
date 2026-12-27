# AGENTS.md

Projektinstruktionen für agentische Arbeit in diesem Repository. Gilt für alle
Verzeichnisse unterhalb des Repo-Roots; eine näher gelegene `AGENTS.md` hat
Vorrang.

## Git-Freigaben

Branchanlage, Commit, Push und PR-Erstellung brauchen **jeweils** die
ausdrückliche Freigabe des Nutzers. Ein allgemeiner Arbeitsauftrag oder die
Freigabe einer anderen Git-Aktion genügt dafür nicht.

Konkret:

- Freigabe für einen Branch ermächtigt **nicht** zum Commit.
- Freigabe für einen Commit ermächtigt **nicht** zum Push.
- Freigabe für einen Push ermächtigt **nicht** zur PR-Erstellung.
- Lesende Git-Kommandos (`status`, `diff`, `log`, `show`, `branch --list`)
  benötigen keine Freigabe.

## Branch-Konvention

| Zweck | Schema |
| --- | --- |
| Korrektur eines Fehlers | `fix/<thema>-<issue-nummer>` |
| Neue Funktion | `feature/<thema>-<issue-nummer>` |
| Alles andere (Doku, Aufräumen, Abnahme-Nachweis) | Präfix **vorher** erfragen |

Regeln:

- Das Präfix `codex/` wird nicht mehr verwendet.
- Jeder neue Branch trägt zwingend eine Issue-Nummer. Der Branch ohne
  Issue-Bezug wird nicht angelegt.
- Betrifft ein Branch mehrere Issues, steht das führende Issue im Namen.
- Das Thema ist kleingeschrieben, sprechend und ohne Umlaute
  (`ä` → `ae`, `ö` → `oe`, `ü` → `ue`, `ß` → `ss`).
- Bei unklarer Issue-Zuordnung wird **vor** der Branchanlage nachgefragt.
- Für Arbeiten außerhalb der beiden Kategorien wird **vor** der Branchanlage
  nach dem Präfix gefragt. Die Issue-Nummer bleibt in jedem Fall Pflicht.

Beispiele: `fix/camera-viewer-release-307`, `feature/octoprint-beta-512`.

## Verhältnis zu CONTRIBUTING.md

`CONTRIBUTING.md` nennt die Präfixe `feature/`, `fix/`, `docs/`, `refactor/`
und `test/` ohne Issue-Nummer und ohne Freigabe-Regel. Für agentische Arbeit
gilt diese Datei: die Issue-Nummer ist Pflicht, und für Präfixe außerhalb von
`fix/` und `feature/` wird vorher gefragt.
