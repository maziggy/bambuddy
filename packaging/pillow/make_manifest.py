"""Record hashes from Pillow wheels whose GitHub attestations were verified."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

from prepare import VERSION


def manifest(directory: Path) -> dict[str, dict[str, str]]:
    result = {}
    for wheel in sorted(directory.rglob("*.whl")):
        if not wheel.name.startswith(f"pillow-{VERSION}-") or wheel.name in result:
            raise ValueError(f"Unexpected or duplicate backport wheel: {wheel.name}")
        with wheel.open("rb") as stream:
            wheel_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        with ZipFile(wheel) as archive:
            extensions = []
            for entry in archive.namelist():
                path = PurePosixPath(entry)
                if (
                    len(path.parts) == 2
                    and path.parts[0] == "PIL"
                    and path.name.startswith("_imagingmath.")
                    and path.suffix in {".pyd", ".so"}
                ):
                    extensions.append(path)
            if len(extensions) != 1:
                raise ValueError(f"Expected one ImageMath extension in {wheel.name}")
            extension = extensions[0]
            extension_hash = hashlib.sha256(archive.read(extension.as_posix())).hexdigest()
        result[wheel.name] = {
            "sha256": wheel_hash,
            "extension": extension.name,
            "extension_sha256": extension_hash,
        }
    if not result:
        raise ValueError("No backport wheels were found")
    return result


if __name__ == "__main__":
    print(json.dumps(manifest(Path(sys.argv[1])), indent=2, sort_keys=True))
