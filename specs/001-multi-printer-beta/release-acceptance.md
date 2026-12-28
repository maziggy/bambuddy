# Reguläre Release-Abnahme der Mehrdrucker-Beta

Stand 28.12.2026. Die [Softwareabnahme](rollout.md#softwareabnahme-auf-main) gilt für `64068d8065828afba8779a06f941a93e2848b534`. Moonraker, PrusaLink und OctoPrint kommen als standardmäßig ausgeschaltete Beta-Funktionen in den nächsten regulären Release. Die physische Geräteabnahme wurde nicht durchgeführt. Die nächste reguläre Version `1.2.8.8` ist lokal vorbereitet. Der stabile Tag und der genaue Release-Commit werden im regulären Release-Prozess zugeordnet. [#510](https://github.com/ichwars/PrintOps/issues/510)

## Verifizierter Ausgangsstand

| Referenz | Befund am 28.12.2026 |
| --- | --- |
| `main` | `64068d8065828afba8779a06f941a93e2848b534` mit erfolgreicher Hauptbranch-CI, CodeQL und Security Audit. |
| Letzte veröffentlichte App-Version | [v1.2.8.7](https://github.com/ichwars/PrintOps/releases/tag/v1.2.8.7). Der Tag zeigt auf `0252c12368fd8f6c981957d86f2602e50272e70e`. |
| Registry `1.2.8.7` und `latest` | Beide zeigen auf `sha256:fdb7e45fc39906ef869daf29db9e818d1bf3b64d795f0d2518de18868abccf35`. Versions- und Revisionslabels stimmen auf `linux/amd64` und `linux/arm64` überein. Die Attestation wurde für diesen Index und den Quellcommit von 1.2.8.7 verifiziert. |
| Registry `rc` | `sha256:242c5f48bd4794140fc17b06bcfb99d1bedfb8bdecb44555971be449990d0253` enthält auf beiden Plattformen `1.2.6rc9` aus `340c9b2a858b8fbb95f260b8b0cd40577b5035bf`. |

`pyproject.toml`, die App-Fallbackversion und die Docker-Standardversion stehen am geprüften Quellstand auf `1.2.8.7`. Bei der späteren Release-Vorbereitung sind diese Angaben, der neue Changelog-Abschnitt und die deutsch- und englischsprachigen Release Notes gemeinsam abzugleichen. Die Version der Container aus der offiziellen Release-Pipeline wird vom Tag übernommen. Den Changelog des exakten Release-Commits aus allen Änderungen seit `v1.2.8.7` ableiten. [Release-Prozess](../../.github/MAINTAINERS.md#release-process)

## Lokale Release-Vorbereitung 1.2.8.8

Die Versionsvorgaben in Backend, Paket und Dockerfile sind abgeglichen. Der [Changelog](../../CHANGELOG.md#unreleased) und die [zweisprachigen Release Notes](../../docs/releases/1.2.8.8.md) fassen den vollständigen Quellbereich seit `v1.2.8.7` mit 80 gemergten PRs und 497 Commits zusammen. Der Changelog enthält den ausstehenden Release unter `Unreleased`, bis das Veröffentlichungsdatum feststeht. Die sechs Website-Wiki-Seiten sind auf Deutsch und Englisch als lokale Release-Fassung mit dem Ablauf für das reguläre Update vorbereitet.

Der native Frontend-Produktionsbuild und die Sprachparität bestanden. Chromium bestätigte den Laufzeitcheck für Desktop und Mobil sowie acht Produktions-Smoke-Tests. 91 gezielte Backend-Tests deckten Versions- und Update-API, die drei Anbindungen, DB-Migration und Restore ab. Sieben Release-Prüftests und zehn Dokumentationsprüftests bestanden. Die Hauptbranch-CI des Quellstands bleibt ein eigener [Nachweis](https://github.com/ichwars/PrintOps/actions/runs/52078552385).

## Den regulären Release abnehmen

1. **Quellstand und Release**. Der stabile Versionstag muss auf den Build-Commit des Release-Laufs auf `main` zeigen. CI, CodeQL, Security Audit und die zum Tag gehörenden Container- und Windows-Builds müssen für genau diesen Commit erfolgreich sein. Den Entwurf und die Artefakte vor Veröffentlichung prüfen. Für die spätere Updateprobe wird der Release als reguläres Update veröffentlicht.
2. **Registry**. Versions-Tag, Digest und Attestation dem Build-Commit zuordnen. Das Image per Digest prüfen. Im Index müssen `linux/amd64` und `linux/arm64` enthalten sein. Beide Image-Konfigurationen müssen die erwartete Version und Revision melden. Die Ausgangswerte von `latest` und `rc` unmittelbar vor dem Lauf erfassen. Nach der regulären Promotion muss `latest` den geprüften stabilen Digest referenzieren. `rc` bleibt auf seinem bisherigen Digest.
3. **Isolierte Laufzeitprobe**. Den geprüften Digest mit synthetischen Daten und Simulatoren starten. HTTP-Health, Anmeldung, App-Version, Produktionsbundle und bestehende Geräte-IDs prüfen. Bei Neuinstallation und Upgrade aus einem Vor-Beta-Datenstand müssen alle drei Geräteschalter ausgeschaltet sein. Anschließend die Vorschauen für den Test einzeln aktivieren und Status sowie Verbindungsprobe prüfen. Vorhandene Softwarebelege übernehmen, wenn sich der betreffende Pfad zwischen dem geprüften und dem ausgelieferten Commit nicht geändert hat.
4. **Updatekanal**. In der isolierten Vor-Beta-Instanz mit erlaubter Updateprüfung den öffentlichen Release-Katalog über die App abfragen. Die App muss den stabilen Release bei ausgeschaltetem **Beta-Versionen einschließen** im regulären Kanal anbieten. Die Updateprüfung darf dabei keinen der drei Geräteschalter aktivieren.
5. **Restore und Rückkehr**. Vor-Beta-Snapshot und Beta-Datenstand getrennt halten. Für SQLite und PostgreSQL den passenden Vor-Beta-Datenstand getrennt mit dem verifizierten `1.2.8.7`-Digest starten. Health, Anmeldung, vorhandene Geräte-IDs und Daten prüfen. Beim Vollrestore mit dem Kandidaten müssen Beta-Schalter und Profilfreigaben zurückgesetzt sein. Testfälle mit passender Zuordnung müssen bereits gesendete Aufträge weiter abgleichen oder manuell klären können. Ein gespeicherter, aber noch nicht gesendeter Versuch darf nicht starten.
6. **Windows**. Das zum gleichen stabilen Tag gebaute Installationsartefakt, `SHA256SUMS.txt`, die Kennzeichnung als unsigniert und die Attestation prüfen. Installation, Start, Upgrade und Rückkehr mit synthetischen Daten in einer isolierten Windows-Umgebung prüfen.
7. **Abnahmeeintrag**. Tag, Commit, CI- und Release-Läufe, Index-Digest, Plattformen, Attestation-Ergebnis, Update- und Rückkehrergebnis sowie die geprüfte Wiki- und Changelog-Fassung in #510 eintragen. Das reguläre Release nach dem bestehenden [Release-Prozess](../../.github/MAINTAINERS.md#release-process) freigeben.

## Lesende Artefaktprüfung

Diesen Block mit dem freigegebenen stabilen Tag vor Veröffentlichung ausführen. Er liest GitHub und Registry. Die Ausgabe der Workflow-Abfrage ordnet die Auslieferungsjobs zu. Bei einem fehlenden oder erfolglosen Pflichtlauf bleibt die Abnahme offen.

```bash
set -euo pipefail

printf 'Freigegebenen stabilen Tag eingeben: '
read -r tag
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]

repo=ichwars/PrintOps
image=ghcr.io/ichwars/printops
version=${tag#v}
ref=$(gh api "repos/$repo/git/ref/tags/$tag" --jq '.object')
if [[ $(jq -er '.type' <<< "$ref") == tag ]]; then
  ref=$(gh api "repos/$repo/git/tags/$(jq -er '.sha' <<< "$ref")" --jq '.object')
fi
commit=$(jq -er 'select(.type == "commit").sha | select(test("^[a-f0-9]{40}$"))' <<< "$ref")
[[ $(gh api "repos/$repo/compare/$commit...main" --jq '.merge_base_commit.sha') == "$commit" ]]

gh release view "$tag" --repo "$repo" --json tagName,isDraft,isPrerelease,assets |
  jq -e --arg tag "$tag" 'select(.tagName == $tag and (.isPrerelease == false))'
gh api "repos/$repo/actions/runs?head_sha=$commit&branch=main&per_page=100" --paginate --slurp |
  jq -r --arg tag "$tag" '[.[].workflow_runs[] |
    select(.event == "push" or .display_title == ("build " + $tag))] |
    sort_by(.id, .run_attempt) | reverse[] |
    [.name, .display_title, .status, .conclusion, .html_url] | @tsv'

manifest=$(docker buildx imagetools inspect --format '{{json .Manifest}}' "$image:$version")
digest=$(jq -er '.digest | select(test("^sha256:[a-f0-9]{64}$"))' <<< "$manifest")
jq -e '[.manifests[] |
  select(.annotations["vnd.docker.reference.type"] != "attestation-manifest") |
  .platform.os + "/" + .platform.architecture] |
  sort == ["linux/amd64", "linux/arm64"]' <<< "$manifest"
docker buildx imagetools inspect --format '{{json .Image}}' "$image@$digest" |
  jq -e --arg commit "$commit" --arg version "$version" '
    [.["linux/amd64"], .["linux/arm64"]] |
    all(.config.Labels["org.opencontainers.image.revision"] == $commit
        and .config.Labels["org.opencontainers.image.version"] == $version)'
gh attestation verify "oci://$image@$digest" --repo "$repo" \
  --source-ref refs/heads/main --source-digest "$commit" \
  --signer-workflow "$repo/.github/workflows/release-container.yml"
printf 'Geprüftes Versionsimage %s@%s\n' "$image" "$digest"
```

Sobald der stabile Release veröffentlicht ist, prüft `tools/check_release_readiness.py` erneut den exakten Commit und die Pflichtläufe für die Promotion. Danach in derselben Shell die Tags abgleichen.

```bash
python3 tools/check_release_readiness.py "$tag" --expected-sha "$commit"
```

Nach der regulären Promotion muss `latest` denselben Digest wie das geprüfte Versionsimage liefern. `rc` mit dem vor dem Release erfassten Wert vergleichen.

```bash
[[ $(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image:latest") == "$digest" ]]
docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image:rc"
```

[Release-Integrität und Artefakte](../../docs/release-security.md) · [Rückkehr zur Version vor der Beta](../../docs/moonraker-beta.md#auf-die-version-vor-der-beta-zurückkehren)
