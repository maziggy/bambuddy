import hashlib
import json
import tempfile
import unittest
from importlib.metadata import PathDistribution
from pathlib import Path

from tools.audit_python_dependencies import PILLOW_UPSTREAM, PILLOW_VERSION, classify, verify_pillow
from tools.check_security_audit import findings


class AuditTests(unittest.TestCase):
    lock = {"packages": {"": {}, "node_modules/dompurify": {}, "node_modules/zod": {"dev": True}}}

    def test_npm_error_or_missing_inventory_never_means_clean(self):
        for report in ({}, {"error": {"code": "ENOAUDIT"}}, {"vulnerabilities": {}}):
            with self.subTest(report=report), self.assertRaises(ValueError):
                findings("npm", report, self.lock)

    def test_valid_clean_npm_report(self):
        self.assertEqual(
            findings("npm", {"vulnerabilities": {}, "metadata": {"vulnerabilities": {"total": 0}}}, self.lock), []
        )

    def test_unfixable_critical_still_blocks_production(self):
        report = {
            "vulnerabilities": {"dompurify": {"severity": "critical", "fixAvailable": False}},
            "metadata": {"vulnerabilities": {"total": 1}},
        }
        self.assertEqual(findings("npm", report, self.lock), [("dompurify", "critical")])

    def test_dev_only_finding_is_not_misreported_as_runtime(self):
        report = {
            "vulnerabilities": {"zod": {"severity": "high"}},
            "metadata": {"vulnerabilities": {"total": 1}},
        }
        self.assertEqual(findings("npm", report, self.lock), [])

    def test_pip_missing_or_skipped_scan_never_means_clean(self):
        for report in ({}, {"dependencies": []}, {"dependencies": [{"name": "x", "skip_reason": "failed"}]}):
            with self.subTest(report=report), self.assertRaises(ValueError):
                findings("pip", report)

    def test_pip_valid_clean_and_vulnerable_reports(self):
        report = {"dependencies": [{"name": "brotli", "version": "1.2.1", "vulns": []}]}
        self.assertEqual(findings("pip", report), [])
        report["dependencies"][0]["vulns"] = [{"id": "GHSA-test"}]
        self.assertEqual(findings("pip", report), [("brotli", "GHSA-test")])


class PillowBackportAuditTests(unittest.TestCase):
    def report(self):
        return {
            "dependencies": [
                {
                    "name": "Pillow",
                    "version": PILLOW_UPSTREAM,
                    "vulns": [
                        {"id": "PYSEC-existing", "aliases": ["GHSA-rr9w-vmjp-9cg9"]},
                        {"id": "GHSA-unrelated"},
                    ],
                },
                {"name": "other", "version": "1.0", "vulns": [{"id": "CVE-2026-137940"}]},
            ]
        }

    def test_only_the_verified_wheel_and_matching_pillow_advisory_are_exempt(self):
        expected = {"pillow": PILLOW_UPSTREAM, "other": "1.0"}
        stock = classify(self.report(), expected, None)
        self.assertEqual(len(findings("pip", stock)), 3)

        backport = classify(self.report(), expected, "verified.whl")
        self.assertEqual(findings("pip", backport), [("Pillow", "GHSA-unrelated"), ("other", "CVE-2026-137940")])
        self.assertEqual(backport["verified_pillow_backport"]["remediated_advisories"], ["PYSEC-existing"])

    def test_incomplete_report_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "complete installed inventory"):
            classify(self.report(), {"pillow": PILLOW_UPSTREAM, "other": "1.0", "missing": "2.0"}, None)

    def test_version_marker_alone_cannot_verify_the_backport(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dist_info = root / f"pillow-{PILLOW_VERSION}.dist-info"
            dist_info.mkdir()
            (dist_info / "METADATA").write_text(f"Name: Pillow\nVersion: {PILLOW_VERSION}\n")
            extension = "_imagingmath.cp313-win_amd64.pyd"
            (dist_info / "RECORD").write_text(f"PIL/{extension},,\n")
            (root / "PIL").mkdir()
            binary = root / "PIL" / extension
            binary.write_bytes(b"wheel extension")
            manifest = root / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "verified.whl": {
                            "extension": extension,
                            "extension_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                        }
                    }
                )
            )
            distribution = PathDistribution(dist_info)
            self.assertEqual(verify_pillow(distribution, manifest), "verified.whl")
            binary.write_bytes(b"unverified extension")
            with self.assertRaisesRegex(ValueError, "does not match"):
                verify_pillow(distribution, manifest)


if __name__ == "__main__":
    unittest.main()
