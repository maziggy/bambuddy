#!/usr/bin/env python3
"""SpoolBuddy daemon — reads NFC tags and scale, pushes events to PrintOps backend."""

import asyncio
import base64
import logging
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, system_stats
from .api_client import WRITE_RESULT_PATH, APIClient
from .config import Config, validate_switchable_backend_url
from .display_control import DisplayControl
from .nfc_reader import NFCReader, NFCState
from .scale_reader import ScaleReader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("spoolbuddy")
logging.getLogger("daemon.pn5180").setLevel(logging.DEBUG)


def _spoolbuddy_env_path() -> Path:
    # installer writes this at <install>/spoolbuddy/.env; allow override for custom setups/tests
    override = os.environ.get("SPOOLBUDDY_ENV_FILE", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / ".env"


def _set_backend_url(path: Path, value: str) -> None:
    path = path.resolve(strict=True)
    original = path.stat()
    prefix = "SPOOLBUDDY_BACKEND_URL="
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith(prefix)]
    lines.append(prefix + value)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as replacement:
        temporary = Path(replacement.name)
    try:
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chown(temporary, -1, original.st_gid)
        temporary.chmod(stat.S_IMODE(original.st_mode))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _approved_backend_url(payload: object, config: Config) -> str:
    if (
        not isinstance(payload, dict)
        or set(payload) != {"connection_config_version", "backend_url"}
        or payload["connection_config_version"] != 1
        or not isinstance(payload["backend_url"], str)
    ):
        raise ValueError("Invalid backend address update")
    backend_url = validate_switchable_backend_url(payload["backend_url"])
    if backend_url != config.backend_url and backend_url not in config.allowed_backend_urls:
        raise ValueError("Backend URL is not approved on this device")
    return backend_url


def _get_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "unknown"


SSH_KEY_TAG = "printops-spoolbuddy"
ED25519_PUBLIC_KEY_PREFIX = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"


def _deploy_ssh_key(public_key: str) -> None:
    """Sync PrintOps's SSH public key into authorized_keys.

    Replaces any prior key tagged ``printops-spoolbuddy`` so the file always
    reflects PrintOps's *current* keypair. Without this, every PrintOps key
    rotation (data dir wipe, container recreate, etc.) leaves a stale entry
    behind and the file grows unbounded.
    """
    if not isinstance(public_key, str) or "\n" in public_key or "\r" in public_key:
        logger.warning("Ignoring malformed PrintOps SSH public key")
        return
    fields = public_key.split(maxsplit=2)
    try:
        if len(fields) < 2 or fields[0] != "ssh-ed25519":
            raise ValueError("Expected an Ed25519 public key")
        decoded = base64.b64decode(fields[1], validate=True)
        if not decoded.startswith(ED25519_PUBLIC_KEY_PREFIX) or len(decoded) != len(ED25519_PUBLIC_KEY_PREFIX) + 32:
            raise ValueError("Invalid Ed25519 public key")
    except ValueError:
        logger.warning("Ignoring malformed PrintOps SSH public key")
        return
    target = f"ssh-ed25519 {fields[1]} {SSH_KEY_TAG}"
    home = Path.home()
    ssh_dir = home / ".ssh"
    auth_keys = ssh_dir / "authorized_keys"

    try:
        ssh_dir.mkdir(mode=0o700, exist_ok=True)

        existing_lines: list[str] = []
        if auth_keys.exists():
            existing_lines = auth_keys.read_text().splitlines()

        kept = [
            line for line in existing_lines if not (line.startswith("ssh-ed25519 ") and line.split()[-1] == SSH_KEY_TAG)
        ]
        new_lines = kept + [target]

        # Already in sync — current key present and no stale PrintOps entries.
        if existing_lines == new_lines:
            return

        auth_keys.write_text("\n".join(new_lines) + "\n")
        auth_keys.chmod(0o600)
        removed = len(existing_lines) - len(kept)
        if removed:
            logger.info("SSH public key updated in %s (replaced %d stale entries)", auth_keys, removed)
        else:
            logger.info("SSH public key deployed to %s", auth_keys)
    except Exception as e:
        logger.warning("Failed to deploy SSH key: %s", e)


async def nfc_poll_loop(config: Config, api: APIClient, shared: dict):
    """Continuous NFC polling loop — runs in asyncio with blocking reads offloaded."""
    display: DisplayControl = shared["display"]

    try:
        while True:
            if shared.get("nfc_scan_paused", False):
                await asyncio.sleep(config.nfc_poll_interval)
                continue

            nfc: NFCReader | None = shared.get("nfc")
            if not nfc or not nfc.ok:
                await asyncio.sleep(config.nfc_poll_interval)
                continue

            event_type, event_data = await asyncio.to_thread(nfc.poll)

            if event_type == "tag_detected":
                display.wake()
                await api.tag_scanned(
                    device_id=config.device_id,
                    tag_uid=event_data["tag_uid"],
                    tray_uuid=event_data.get("tray_uuid"),
                    sak=event_data.get("sak"),
                    tag_type=event_data.get("tag_type"),
                    ndef_hex=event_data.get("ndef_hex"),
                )
            elif event_type == "tag_removed":
                await api.tag_removed(
                    device_id=config.device_id,
                    tag_uid=event_data["tag_uid"],
                )

            pending = shared.get("pending_write")
            if pending and pending.get("deadline", float("inf")) <= time.monotonic():
                shared.pop("pending_write", None)
                pending = None
            if pending and nfc.state == NFCState.TAG_PRESENT:
                tag_uid = nfc.current_uid
                write_id = pending.get("write_id")
                start_deadline = None
                if write_id:
                    check_started = time.monotonic()
                    check = await api.check_write(config.device_id, pending["spool_id"], write_id, tag_uid or "")
                    # A heartbeat can revoke or replace the request during this check.
                    if shared.get("pending_write") is not pending:
                        continue
                    shared.pop("pending_write")
                    if not isinstance(check, dict):
                        continue
                    status = check.get("status")
                    if status not in ("active", "wrong_tag"):
                        continue
                    if status == "active":
                        remaining = check.get("expires_in", 0)
                        if not isinstance(remaining, (int, float)) or not check_started + remaining > time.monotonic():
                            continue
                        start_deadline = check_started + remaining
                    # Remember the request before I/O, including while its result is buffered.
                    shared["finished_write_id"] = write_id

                if write_id and (status == "wrong_tag" or nfc.current_uid != tag_uid):
                    success, msg = False, "Place the tag that was present when the write was requested."
                elif nfc.current_sak in (0x00, 0x04):
                    logger.info("Executing pending tag write for spool %d", pending["spool_id"])
                    success, msg = await asyncio.to_thread(
                        nfc.write_ntag,
                        pending["ndef_data"],
                        pending.get("ndef_v2"),
                        **({"start_deadline": start_deadline} if start_deadline is not None else {}),
                    )
                else:
                    success = False
                    msg = f"Incompatible tag type (SAK=0x{nfc.current_sak:02X}). Place an NTAG tag to write."
                await api.write_tag_result(
                    device_id=config.device_id,
                    spool_id=pending["spool_id"],
                    tag_uid=tag_uid or "",
                    success=success,
                    message=msg,
                    **({"write_id": write_id} if write_id else {}),
                )
                if shared.get("pending_write") is pending:
                    shared.pop("pending_write", None)
                if not write_id and api.has_buffered(WRITE_RESULT_PATH):
                    shared["write_result_unsent"] = pending["spool_id"]

            await asyncio.sleep(config.nfc_poll_interval)
    finally:
        nfc: NFCReader | None = shared.get("nfc")
        if nfc:
            nfc.close()


async def scale_poll_loop(config: Config, api: APIClient, shared: dict):
    """Continuous scale reading loop — reads at 100ms, reports at 1s intervals."""
    scale: ScaleReader = shared["scale"]
    display: DisplayControl = shared["display"]
    if not scale.ok:
        logger.warning("Scale not available, skipping scale polling")
        return

    last_report = 0.0
    last_reported_grams: float | None = None
    last_reported_stable: bool | None = None
    last_wake_grams: float | None = None
    REPORT_THRESHOLD = 2.0  # Only report if weight changed by more than this (grams)
    WAKE_THRESHOLD = 50.0  # Only wake display on large changes (spool placed/removed, not sensor bounce)
    try:
        while True:
            result = await asyncio.to_thread(scale.read)

            if result is not None:
                grams, stable, raw_adc = result
                now = time.monotonic()

                if now - last_report >= config.scale_report_interval:
                    # A scale can settle without another two-gram step.
                    weight_changed = last_reported_grams is None or abs(grams - last_reported_grams) >= REPORT_THRESHOLD

                    if weight_changed or stable != last_reported_stable:
                        # Wake display only on STABLE large weight changes (spool
                        # placed/removed). Without the stability gate, a noisy load
                        # cell that bounces ≥50g around a midpoint repeatedly trips
                        # the threshold AND advances last_wake_grams to the noisy
                        # value, so the next bounce back also exceeds the threshold
                        # — wake fires every few seconds forever and the kiosk
                        # screen never stays blanked. The `stable` flag is True
                        # only when readings agree within 2g over a 1s window, so
                        # gating on it ensures last_wake_grams only advances to
                        # settled values.
                        wake_changed = stable and (
                            last_wake_grams is None or abs(grams - last_wake_grams) >= WAKE_THRESHOLD
                        )
                        if wake_changed:
                            display.wake()
                            last_wake_grams = grams
                        await api.scale_reading(
                            device_id=config.device_id,
                            weight_grams=grams,
                            stable=stable,
                            raw_adc=raw_adc,
                        )
                        last_reported_grams = grams
                        last_reported_stable = stable
                    last_report = now

            await asyncio.sleep(config.scale_read_interval)
    finally:
        scale.close()


def _sync_pending_write(api: APIClient, shared: dict, payload: dict | None, heartbeat_started: float) -> None:
    if not payload:
        shared.pop("pending_write", None)
        return
    write_id = payload.get("write_id")
    if write_id:
        pending = shared.get("pending_write")
        if pending and pending.get("write_id") == write_id:
            return
        shared.pop("pending_write", None)
        if payload.get("started_tag_uid") or shared.get("finished_write_id") == write_id:
            return
        remaining = payload.get("expires_in")
        if not isinstance(remaining, (int, float)):
            return
        deadline = heartbeat_started + remaining
        if not deadline > time.monotonic():
            return
        fields = {"write_id": write_id, "deadline": deadline}
    else:
        # Older servers use spool IDs. Retain the buffered-result guard for those servers.
        unsent = shared.get("write_result_unsent")
        if unsent == payload["spool_id"]:
            if not api.has_buffered(WRITE_RESULT_PATH):
                shared.pop("write_result_unsent", None)
            return
        fields = {}
    shared["pending_write"] = {
        **fields,
        "spool_id": payload["spool_id"],
        "ndef_data": bytes.fromhex(payload["ndef_data_hex"]),
        "ndef_v2": bytes.fromhex(payload.get("ndef_v2_hex") or "") or None,
    }


async def heartbeat_loop(config: Config, api: APIClient, start_time: float, shared: dict):
    """Periodic heartbeat to keep device registered and pick up commands."""
    display: DisplayControl = shared["display"]
    ip = _get_ip()

    while True:
        await asyncio.sleep(config.heartbeat_interval)

        nfc = shared.get("nfc")
        scale = shared.get("scale")
        uptime = int(time.monotonic() - start_time)
        stats = await asyncio.to_thread(system_stats.collect)
        heartbeat_started = time.monotonic()
        result = await api.heartbeat(
            device_id=config.device_id,
            nfc_ok=nfc.ok if nfc else False,
            scale_ok=scale.ok if scale else False,
            uptime_s=uptime,
            ip_address=ip,
            firmware_version=__version__,
            nfc_reader_type=nfc.reader_type if nfc else None,
            nfc_connection=nfc.connection if nfc else None,
            backend_url=config.backend_url,
            system_stats=stats,
        )

        if result:
            ssh_key = result.get("ssh_public_key")
            if ssh_key:
                _deploy_ssh_key(ssh_key)

            cmd = result.get("pending_command")
            if cmd != "write_tag":
                shared.pop("pending_write", None)
            if cmd == "tare":
                scale = shared.get("scale")
                if scale and scale.ok:
                    new_offset = await asyncio.to_thread(scale.tare)
                    logger.info("Tare executed: offset=%d", new_offset)
                    await api.update_tare(config.device_id, new_offset)
                    config.tare_offset = new_offset
                else:
                    logger.warning("Tare command received but scale not available")
                # Skip calibration sync — this heartbeat response predates the tare
                continue
            elif cmd == "apply_system_config":
                try:
                    backend_url = _approved_backend_url(result.get("pending_system_payload"), config)
                    await asyncio.to_thread(_set_backend_url, _spoolbuddy_env_path(), backend_url)
                except ValueError as exc:
                    await api.system_command_result(config.device_id, cmd, False, str(exc))
                except OSError:
                    logger.exception("Failed to apply system config")
                    await api.system_command_result(
                        config.device_id, cmd, False, "Could not update device configuration"
                    )
                else:
                    await api.system_command_result(config.device_id, cmd, True, "Updated backend URL")
                    logger.info("Applied system config update")
                continue
            elif cmd in ("run_nfc_diag", "run_scale_diag", "run_read_tag_diag"):
                if cmd == "run_scale_diag":
                    diagnostic = "scale"
                    script_name = "scale_diag.py"
                elif cmd == "run_read_tag_diag":
                    diagnostic = "read_tag"
                    script_name = "read_tag.py"
                else:
                    diagnostic = "nfc"
                    script_name = "pn5180_diag.py"
                script_path = Path(__file__).resolve().parent.parent / "scripts" / script_name

                if diagnostic in ("nfc", "read_tag"):
                    logger.info("Pausing NFC continuous scan for diagnostic")
                    shared["nfc_scan_paused"] = True
                    nfc_for_diag = shared.get("nfc")
                    if nfc_for_diag:
                        await asyncio.to_thread(nfc_for_diag.close)
                        shared["nfc"] = None

                logger.info("Running %s diagnostic via %s", diagnostic, script_path)
                try:
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, str(script_path)],
                        capture_output=True,
                        text=True,
                        timeout=45,
                    )
                    output = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
                    await api.diagnostic_result(
                        config.device_id,
                        diagnostic,
                        proc.returncode == 0,
                        output,
                        proc.returncode,
                    )
                except subprocess.TimeoutExpired:
                    await api.diagnostic_result(
                        config.device_id,
                        diagnostic,
                        False,
                        "Diagnostic timed out after 45 seconds",
                        -1,
                    )
                except Exception as e:
                    await api.diagnostic_result(
                        config.device_id,
                        diagnostic,
                        False,
                        f"Diagnostic execution failed: {e}",
                        -1,
                    )
                finally:
                    if diagnostic in ("nfc", "read_tag"):
                        logger.info("Reinitializing NFC continuous scan after diagnostic")
                        shared["nfc"] = NFCReader()
                        shared["nfc_scan_paused"] = False
                continue
            elif cmd == "write_tag":
                _sync_pending_write(api, shared, result.get("pending_write_payload"), heartbeat_started)
            elif cmd in ("reboot", "shutdown", "restart_daemon", "restart_browser"):
                logger.info("System command received: %s", cmd)
                try:
                    await api.system_command_result(config.device_id, cmd, True, f"Executing {cmd}")
                except Exception:
                    pass  # Best effort — we're about to restart/shutdown anyway
                if cmd == "reboot":
                    await asyncio.to_thread(subprocess.run, ["sudo", "reboot"], check=False)
                elif cmd == "shutdown":
                    await asyncio.to_thread(subprocess.run, ["sudo", "shutdown", "-h", "now"], check=False)
                elif cmd == "restart_daemon":
                    await asyncio.to_thread(
                        subprocess.run, ["sudo", "systemctl", "restart", "spoolbuddy.service"], check=False
                    )
                elif cmd == "restart_browser":
                    await asyncio.to_thread(
                        subprocess.run, ["sudo", "systemctl", "restart", "getty@tty1.service"], check=False
                    )
                continue

            tare = result.get("tare_offset", config.tare_offset)
            cal = result.get("calibration_factor", config.calibration_factor)
            if tare != config.tare_offset or cal != config.calibration_factor:
                config.tare_offset = tare
                config.calibration_factor = cal
                scale = shared.get("scale")
                if scale:
                    scale.update_calibration(tare, cal)
                logger.info("Calibration updated from backend: tare=%d, factor=%.6f", tare, cal)

            # Apply display settings from backend
            brightness = result.get("display_brightness")
            blank_timeout = result.get("display_blank_timeout")
            if brightness is not None:
                display.set_brightness(brightness)
            if blank_timeout is not None:
                display.set_blank_timeout(blank_timeout)

        display.tick()


async def main():
    config = Config.load()
    logger.info(
        "SpoolBuddy daemon v%s starting (device=%s, backend=%s)", __version__, config.device_id, config.backend_url
    )

    api = APIClient(config.backend_url, config.api_key)
    ip = _get_ip()
    start_time = time.monotonic()

    # Initialize hardware before registration so we can report capabilities
    nfc = NFCReader()
    scale = ScaleReader(
        tare_offset=config.tare_offset,
        calibration_factor=config.calibration_factor,
    )
    display = DisplayControl()

    # Register with backend (retries until success)
    reg = await api.register_device(
        device_id=config.device_id,
        hostname=config.hostname,
        ip_address=ip,
        firmware_version=__version__,
        has_nfc=True,
        has_scale=True,
        tare_offset=config.tare_offset,
        calibration_factor=config.calibration_factor,
        nfc_reader_type=nfc.reader_type,
        nfc_connection=nfc.connection,
        backend_url=config.backend_url,
        has_backlight=display.has_backlight,
    )

    # Use server-side calibration if available
    if reg:
        config.tare_offset = reg.get("tare_offset", config.tare_offset)
        config.calibration_factor = reg.get("calibration_factor", config.calibration_factor)
        scale.update_calibration(config.tare_offset, config.calibration_factor)

        # Auto-deploy PrintOps's SSH public key for remote updates
        ssh_key = reg.get("ssh_public_key")
        if ssh_key:
            _deploy_ssh_key(ssh_key)

    logger.info("Device registered, starting poll loops")

    shared: dict = {"nfc": nfc, "scale": scale, "display": display, "nfc_scan_paused": False}
    try:
        await asyncio.gather(
            nfc_poll_loop(config, api, shared),
            scale_poll_loop(config, api, shared),
            heartbeat_loop(config, api, start_time, shared),
        )
    except KeyboardInterrupt:
        logger.info("Shutting down")
    finally:
        await api.close()


if __name__ == "__main__":
    asyncio.run(main())
