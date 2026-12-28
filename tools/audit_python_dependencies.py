"""Audit the installed Python inventory, including the verified Pillow backport."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

from packaging.utils import canonicalize_name
from packaging.version import Version

from tools.check_security_audit import findings

PILLOW_VERSION = "13.0.0+printops.1"
PILLOW_UPSTREAM = "13.0.0"
PILLOW_ADVISORIES = {"CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"}
MANIFEST = Path(__file__).resolve().parents[1] / "packaging/pillow/wheels.json"


def verify_pillow(distribution: metadata.Distribution, manifest: Path = MANIFEST) -> str:
    """Return the matching attested wheel name for the installed extension."""
    if distribution.version != PILLOW_VERSION:
        raise ValueError("Unexpected Pillow backport version")
    records = json.loads(manifest.read_text(encoding="utf-8"))
    extension_paths = [
        path
        for path in distribution.files or ()
        if len(path.parts) == 2
        and path.parts[0] == "PIL"
        and path.name.startswith("_imagingmath.")
        and path.suffix in {".pyd", ".so"}
    ]
    if len(extension_paths) != 1:
        raise ValueError("Expected one installed Pillow ImageMath extension")
    extension_path = extension_paths[0]
    with distribution.locate_file(extension_path).open("rb") as stream:
        extension_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    for name, wheel in records.items():
        if wheel["extension"] == extension_path.name and wheel["extension_sha256"] == extension_sha256:
            return name
    raise ValueError("Installed Pillow extension does not match an attested backport wheel")


def inventory() -> tuple[dict[str, str], str | None]:
    packages = {}
    verified_wheel = None
    for distribution in metadata.distributions():
        name = canonicalize_name(distribution.metadata["Name"])
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError(f"Invalid installed package name: {name!r}")
        version = str(Version(distribution.version))
        if name in packages:
            raise ValueError(f"Duplicate installed distribution: {name}")
        if name == "pillow" and version == PILLOW_VERSION:
            verified_wheel = verify_pillow(distribution)
            # PyPI only knows the upstream version. Query it to retain every
            # unrelated or newly published advisory for this package.
            version = PILLOW_UPSTREAM
        packages[name] = version
    return packages, verified_wheel


def classify(report: dict, expected: dict[str, str], verified_wheel: str | None) -> dict:
    findings("pip", report)
    observed = {
        canonicalize_name(package["name"]): str(Version(package["version"])) for package in report["dependencies"]
    }
    if observed != expected or len(observed) != len(report["dependencies"]):
        raise ValueError("pip-audit result does not match the complete installed inventory")

    if verified_wheel is None:
        return report

    pillow = next(package for package in report["dependencies"] if canonicalize_name(package["name"]) == "pillow")
    kept = []
    remediated = []
    for vulnerability in pillow["vulns"]:
        aliases = vulnerability.get("aliases", [])
        if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
            raise ValueError("Invalid pip-audit alias list")
        if PILLOW_ADVISORIES.intersection([vulnerability["id"], *aliases]):
            remediated.append(vulnerability["id"])
        else:
            kept.append(vulnerability)
    pillow["vulns"] = kept
    report["verified_pillow_backport"] = {
        "installed_version": PILLOW_VERSION,
        "audited_version": PILLOW_UPSTREAM,
        "wheel": verified_wheel,
        "remediated_advisories": remediated,
    }
    return report


def audit(output: Path, ignore: list[str]) -> int:
    packages, verified_wheel = inventory()
    with tempfile.TemporaryDirectory(prefix="printops-pip-audit-") as directory:
        requirements = Path(directory) / "inventory.txt"
        requirements.write_text(
            "".join(f"{name}=={version}\n" for name, version in sorted(packages.items())), encoding="utf-8"
        )
        raw_report = Path(directory) / "report.json"
        arguments = [
            sys.executable,
            "-m",
            "pip_audit",
            "--no-deps",
            "--disable-pip",
            "-r",
            str(requirements),
            "--desc",
            "on",
            "--format",
            "json",
            "--output",
            str(raw_report),
        ]
        for advisory in ignore:
            arguments.extend(("--ignore-vuln", advisory))
        process = subprocess.run(arguments, check=False)
        if process.returncode not in {0, 1}:
            raise ValueError(f"pip-audit failed with exit code {process.returncode}")
        raw = json.loads(raw_report.read_text(encoding="utf-8"))
        if process.returncode != bool(findings("pip", raw)):
            raise ValueError("pip-audit exit code does not match its vulnerability report")
        report = classify(raw, packages, verified_wheel)
    unresolved = findings("pip", report)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if verified_wheel:
        print(f"Verified the installed Pillow backport against {verified_wheel}")
    for name, advisory in unresolved:
        print(f"Unresolved pip finding: {name}: {advisory}")
    print(f"Valid pip report; {len(unresolved)} blocking findings")
    return int(bool(unresolved))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ignore-vuln", action="append", default=[])
    args = parser.parse_args()
    if PILLOW_ADVISORIES.intersection(args.ignore_vuln):
        parser.error("The Pillow advisory requires an attested installed backport")
    try:
        return audit(args.output, args.ignore_vuln)
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"Python dependency audit could not be verified: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
