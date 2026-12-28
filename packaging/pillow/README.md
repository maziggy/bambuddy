# Temporary Pillow backport

PrintOps builds `13.0.0+printops.1` from the exact [Pillow 13.0.0 source](https://github.com/python-pillow/Pillow/tree/293218ad059d994baf1777d882911bed6a49704a) with the C change from [the upstream fix](https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08). The upstream license and wheel dependency notices are included in the wheel build. The local version identifies the modified distribution.

The [wheel workflow](../../.github/workflows/pillow-backport.yml) builds and attests the files for the PrintOps Python and platform matrix. Verify each downloaded artifact against repository `ichwars/PrintOps`, workflow `.github/workflows/pillow-backport.yml`, and the reviewed build commit before publishing it. Generate `wheels.json` from the verified wheel directory using `python packaging/pillow/make_manifest.py WHEEL_DIRECTORY`. The two dependency locks pin those wheel digests. All 25 published asset digests were checked against the attested build manifest. [Backport packages](https://github.com/ichwars/PrintOps/releases/tag/deps-pillow-13.0.0-printops.1) The manifest also records the digest of each wheel's compiled ImageMath extension.

The [audit wrapper](../../tools/audit_python_dependencies.py) checks the installed extension against the manifest and audits the complete environment against the public package versions. It records the known advisory as remediated only for the verified Pillow backport. The audit still reports every other finding for Pillow and the other dependencies.

When a fixed upstream release is available for the supported Python versions, switch back to upstream packages, regenerate both locks and remove the temporary build workflow, manifest, and Pillow-specific audit exception.
