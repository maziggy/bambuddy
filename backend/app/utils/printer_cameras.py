"""A printer's live-view cameras (#3870).

A printer with a BirdsEye camera (H2D, H2C, H3C, P3C) still has one live-view
stream; ``change_liveview_cam_idx`` picks which camera feeds it, for every
client at once. The printer reports ``ipcam.current_liveview`` and
``ipcam.support_liveview_cams`` with these ids (measured on an H3C). Id 1, in
``cam_present``, is an internal calibration camera and is never exposed.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.app.services.bambu_mqtt import PrinterState

CHAMBER = "chamber"
BIRDSEYE = "birdseye"

_NAMES: dict[int, str] = {4: CHAMBER, 5: BIRDSEYE}
_IDS: dict[str, int] = {name: cam for cam, name in _NAMES.items()}
_ORDER = (CHAMBER, BIRDSEYE)


def camera_name(camera_id: int | None) -> str | None:
    return _NAMES.get(camera_id) if camera_id is not None else None


def camera_id(name: str | None) -> int | None:
    return _IDS.get(name) if name else None


def parse_camera_ids(value: object) -> list[int]:
    """The integer ids in a report list; anything else is dropped."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, int) and not isinstance(v, bool)]


def exposed_cameras(ids: list[int]) -> list[str]:
    """The cameras Bambuddy offers, in a fixed order (chamber first)."""
    names = {camera_name(cam) for cam in ids}
    return [name for name in _ORDER if name in names]


def live_camera_for(state: "PrinterState | None") -> str | None:
    """The camera feeding the live view, or None when it does not matter.

    None for a single-camera printer, an unknown live camera or no state:
    callers then treat every camera as the same one (#3870).
    """
    if state is None or len(exposed_cameras(state.liveview_cameras)) < 2:
        return None
    return camera_name(state.liveview_camera)


def captures_from_external_camera(printer: object) -> bool:
    """Whether a plate check or calibration captures from the external camera.

    What ``capture_camera_image`` really does: it needs a saved type to dial
    the camera, and without one it falls back to the built-in camera, whose
    references and area are then the live camera's (#3870). The live view and
    AI failure detection follow a looser rule (enabled and a URL), as do the
    switch's 409 and the UI's hiding of the switch: the camera page streams any
    URL, as MJPEG when no type is saved.

    The two rules differ for a printer with a URL and no saved type, which is
    common: Settings shows "MJPEG" in the type dropdown but saves no type until
    it is changed. Such a printer's live view is the external camera while its
    plate check reads the built-in one. The plate routes therefore return the
    camera they resolve, and the UI shows that instead of deriving it.
    """
    return bool(
        getattr(printer, "external_camera_enabled", False)
        and getattr(printer, "external_camera_url", None)
        and getattr(printer, "external_camera_type", None)
    )


Roi = tuple[float, float, float, float]
_ROI_KEYS = ("x", "y", "w", "h")


def stored_roi(value: object) -> Roi | None:
    """A stored ``{x, y, w, h}`` detection area (fractions 0-1), or None if it isn't one."""
    if not isinstance(value, dict):
        return None
    parts: list[float] = []
    for key in _ROI_KEYS:
        v = value.get(key)
        if isinstance(v, bool) or not isinstance(v, int | float) or not 0 <= v <= 1:
            return None
        parts.append(float(v))
    return (parts[0], parts[1], parts[2], parts[3])


def plate_roi_for(printer: object, camera: str | None) -> Roi | None:
    """The plate check's detection area for the camera it reads (#3870).

    The four ``plate_detection_roi_*`` columns are the chamber camera's area,
    and the only one on a single-camera printer or an external camera (None).
    BirdsEye has its own and never borrows the chamber's: the views differ.
    """
    if camera == BIRDSEYE:
        return stored_roi(getattr(printer, "plate_detection_roi_birdseye", None))
    x, y, w, h = (getattr(printer, f"plate_detection_roi_{key}", None) for key in _ROI_KEYS)
    if x is None or y is None or w is None or h is None:
        return None
    return (x, y, w, h)
