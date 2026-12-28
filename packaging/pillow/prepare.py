"""Apply the approved Pillow patch to the exact upstream release tree."""

import subprocess
import sys
from pathlib import Path

UPSTREAM_REVISION = "293218ad059d994baf1777d882911bed6a49704a"
UPSTREAM_VERSION = "13.0.0"
VERSION = "13.0.0+printops.1"


def prepare(source: Path) -> None:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    if revision != UPSTREAM_REVISION:
        raise ValueError(f"Unexpected Pillow source revision: {revision}")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=source):
        raise ValueError("Pillow source checkout is not clean")

    patch = Path(__file__).with_name("upstream-fix.patch").resolve()
    # Apply to the canonical Git blob, even when Windows checks it out as CRLF.
    subprocess.run(["git", "apply", "--cached", str(patch)], cwd=source, check=True)
    subprocess.run(["git", "checkout-index", "-f", "--", "src/_imagingmath.c"], cwd=source, check=True)

    version_file = source / "src/PIL/_version.py"
    version = version_file.read_bytes()
    old = f'__version__ = "{UPSTREAM_VERSION}"'.encode()
    if version.count(old) != 1:
        raise ValueError("Unexpected upstream Pillow version declaration")
    version_file.write_bytes(version.replace(old, f'__version__ = "{VERSION}"'.encode()))
    smoke = Path(__file__).with_name("smoke.py")
    (source / "printops-wheel-smoke.py").write_bytes(smoke.read_bytes())


if __name__ == "__main__":
    prepare(Path(sys.argv[1]).resolve())
