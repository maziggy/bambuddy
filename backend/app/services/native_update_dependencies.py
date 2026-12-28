"""Prepare native update wheels from the release's runtime and build locks."""

import hashlib
import os
import sys
import tempfile
from pathlib import Path

from backend.app.services.subprocess_deadline import run_step


class NativeDependencyInstallError(RuntimeError):
    """An update's dependency stage failed before applying the release files."""


async def install_locked_native_dependencies(
    app_dir: Path, runtime_lock: bytes, build_lock: bytes, *, timeout: float
) -> None:
    """Prepare every wheel in a separate environment before mutating the app's Python environment."""

    async def run(*args, step: str) -> None:
        process, _, _ = await run_step(*args, cwd=str(app_dir), step=step, timeout=timeout)
        if process.returncode != 0:
            raise NativeDependencyInstallError(f"{step} failed (exit code {process.returncode}).")

    with tempfile.TemporaryDirectory(prefix="printops-update-") as temp_dir:
        staging = Path(temp_dir)
        runtime_path = staging / "requirements.lock.txt"
        runtime_path.write_bytes(runtime_lock)
        build_path = staging / "requirements-native-build.lock.txt"
        build_path.write_bytes(build_lock)
        wheelhouse = staging / "wheels"
        wheelhouse.mkdir()
        build_env = staging / "build-env"
        build_python = build_env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

        await run(sys.executable, "-I", "-m", "venv", str(build_env), step="native build environment")
        await run(
            str(build_python),
            "-I",
            "-m",
            "pip",
            "install",
            "--require-hashes",
            "--only-binary=:all:",
            "-r",
            str(build_path),
            step="native build tooling",
        )
        await run(
            str(build_python),
            "-I",
            "-m",
            "pip",
            "wheel",
            "--require-hashes",
            "--no-cache-dir",
            "--no-build-isolation",
            "--check-build-dependencies",
            "--wheel-dir",
            str(wheelhouse),
            "-r",
            str(runtime_path),
            step="native wheel preparation",
        )

        wheels = sorted(wheelhouse.glob("*.whl"))
        if not wheels:
            raise NativeDependencyInstallError("The runtime lock did not produce any wheels.")
        wheel_lock = staging / "wheels.lock.txt"
        with wheel_lock.open("w", encoding="utf-8") as handle:
            for wheel in wheels:
                with wheel.open("rb") as archive:
                    digest = hashlib.file_digest(archive, "sha256").hexdigest()
                handle.write(f"{wheel.as_uri()} --hash=sha256:{digest}\n")

        await run(
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--require-hashes",
            "-r",
            str(wheel_lock),
            "-q",
            step="pip install",
        )
