"""Plate-check detection area per camera (#3870).

The four plate_detection_roi_* columns are the chamber's area (and the only
one on a single-camera printer); plate_detection_roi_birdseye is BirdsEye's.
The check reads the area of the camera it compares against.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

from backend.app.utils.printer_cameras import plate_roi_for

CHAMBER_ROI = {"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.5}
BIRDSEYE_ROI = {"x": 0.05, "y": 0.1, "w": 0.9, "h": 0.8}


def _printer(*, chamber=CHAMBER_ROI, birdseye=BIRDSEYE_ROI):
    chamber = chamber or {}
    return SimpleNamespace(
        plate_detection_roi_x=chamber.get("x"),
        plate_detection_roi_y=chamber.get("y"),
        plate_detection_roi_w=chamber.get("w"),
        plate_detection_roi_h=chamber.get("h"),
        plate_detection_roi_birdseye=birdseye,
    )


def test_chamber_or_no_camera_reads_the_four_columns():
    expected = (0.1, 0.2, 0.6, 0.5)
    assert plate_roi_for(_printer(), "chamber") == expected
    assert plate_roi_for(_printer(), None) == expected


def test_birdseye_reads_its_own_area():
    assert plate_roi_for(_printer(), "birdseye") == (0.05, 0.1, 0.9, 0.8)


def test_unset_areas_are_none():
    assert plate_roi_for(_printer(chamber=None), "chamber") is None
    assert plate_roi_for(_printer(chamber={"x": 0.1, "y": 0.2, "w": 0.6}), None) is None
    assert plate_roi_for(_printer(birdseye=None), "birdseye") is None


def test_birdseye_never_falls_back_to_the_chamber_area():
    """The views differ completely: the chamber's area is meaningless on BirdsEye."""
    assert plate_roi_for(_printer(birdseye=None), "birdseye") is None


@pytest.mark.parametrize(
    "stored",
    [
        "0.1,0.2,0.3,0.4",
        [0.1, 0.2, 0.3, 0.4],
        {"x": 0.1, "y": 0.2, "w": 0.3},
        {"x": 0.1, "y": 0.2, "w": 0.3, "h": "0.4"},
        {"x": 0.1, "y": 0.2, "w": 0.3, "h": True},
        {"x": 0.1, "y": 0.2, "w": 0.3, "h": 1.5},
        {"x": -0.1, "y": 0.2, "w": 0.3, "h": 0.4},
    ],
)
def test_malformed_birdseye_area_is_none(stored):
    assert plate_roi_for(_printer(birdseye=stored), "birdseye") is None


def test_integer_bounds_are_accepted():
    assert plate_roi_for(_printer(birdseye={"x": 0, "y": 0, "w": 1, "h": 1}), "birdseye") == (0.0, 0.0, 1.0, 1.0)


# ---------------------------------------------------------------------------
# Update route and response
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.integration
async def test_update_sets_and_clears_the_birdseye_area(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()

    response = await async_client.patch(
        f"/api/v1/printers/{printer.id}", json={"plate_detection_roi_birdseye": BIRDSEYE_ROI}
    )
    assert response.status_code == 200
    assert response.json()["plate_detection_roi_birdseye"] == BIRDSEYE_ROI

    # Another field alone leaves it as it is.
    response = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"name": "Renamed"})
    assert response.json()["plate_detection_roi_birdseye"] == BIRDSEYE_ROI

    response = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"plate_detection_roi_birdseye": None})
    assert response.status_code == 200
    assert response.json()["plate_detection_roi_birdseye"] is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_setting_the_birdseye_area_leaves_the_chamber_area(
    async_client: AsyncClient, printer_factory, db_session
):
    printer = await printer_factory()
    await async_client.patch(f"/api/v1/printers/{printer.id}", json={"plate_detection_roi": CHAMBER_ROI})
    await async_client.patch(f"/api/v1/printers/{printer.id}", json={"plate_detection_roi_birdseye": BIRDSEYE_ROI})

    await db_session.refresh(printer)
    assert plate_roi_for(printer, "chamber") == (0.1, 0.2, 0.6, 0.5)
    assert plate_roi_for(printer, "birdseye") == (0.05, 0.1, 0.9, 0.8)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_update_rejects_an_area_out_of_range(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    response = await async_client.patch(
        f"/api/v1/printers/{printer.id}",
        json={"plate_detection_roi_birdseye": {"x": 0.1, "y": 0.2, "w": 1.4, "h": 0.5}},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_malformed_stored_area_does_not_break_the_printer_list(
    async_client: AsyncClient, printer_factory, db_session
):
    printer = await printer_factory()
    printer.plate_detection_roi_birdseye = {"x": "left"}
    await db_session.commit()

    response = await async_client.get("/api/v1/printers/")
    assert response.status_code == 200
    listed = next(p for p in response.json() if p["id"] == printer.id)
    assert listed["plate_detection_roi_birdseye"] is None


# ---------------------------------------------------------------------------
# Check route
# ---------------------------------------------------------------------------


async def _check(async_client: AsyncClient, printer_id: int, state, query: str = ""):
    mock_result = MagicMock(debug_image=None)
    mock_result.to_dict.return_value = {"is_empty": True, "message": "ok", "needs_calibration": False}
    mock_detector = MagicMock()
    mock_detector.get_calibration_count.return_value = 1
    mock_detector.MAX_REFERENCES = 5
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=state),
        patch("backend.app.services.plate_detection.is_plate_detection_available", return_value=True),
        patch("backend.app.services.plate_detection.check_plate_empty", new_callable=AsyncMock) as mock_check,
        patch("backend.app.services.plate_detection.PlateDetector", return_value=mock_detector),
    ):
        mock_check.return_value = mock_result
        response = await async_client.get(f"/api/v1/printers/{printer_id}/camera/check-plate{query}")
    assert response.status_code == 200
    return mock_check.call_args.kwargs, response.json()


def _two_cameras(live: int):
    return MagicMock(liveview_camera=live, liveview_cameras=[4, 5], chamber_light=True)


async def _printer_with_areas(printer_factory, *, birdseye=BIRDSEYE_ROI):
    return await printer_factory(
        plate_detection_roi_x=0.1,
        plate_detection_roi_y=0.2,
        plate_detection_roi_w=0.6,
        plate_detection_roi_h=0.5,
        plate_detection_roi_birdseye=birdseye,
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_check_uses_the_birdseye_area_when_birdseye_is_live(async_client: AsyncClient, printer_factory):
    printer = await _printer_with_areas(printer_factory)
    kwargs, body = await _check(async_client, printer.id, _two_cameras(5))
    assert kwargs["camera"] == "birdseye"
    assert kwargs["roi"] == (0.05, 0.1, 0.9, 0.8)
    assert body["roi"] == BIRDSEYE_ROI
    assert body["camera"] == "birdseye"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_check_uses_the_chamber_area_when_chamber_is_live(async_client: AsyncClient, printer_factory):
    printer = await _printer_with_areas(printer_factory)
    kwargs, body = await _check(async_client, printer.id, _two_cameras(4))
    assert kwargs["roi"] == (0.1, 0.2, 0.6, 0.5)
    assert body["roi"] == CHAMBER_ROI
    assert body["camera"] == "chamber"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_check_on_a_single_camera_printer_uses_the_chamber_area(async_client: AsyncClient, printer_factory):
    printer = await _printer_with_areas(printer_factory)
    state = MagicMock(liveview_camera=None, liveview_cameras=[], chamber_light=True)
    kwargs, body = await _check(async_client, printer.id, state)
    assert kwargs["roi"] == (0.1, 0.2, 0.6, 0.5)
    assert body["camera"] is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_check_without_a_birdseye_area_behaves_as_no_area(async_client: AsyncClient, printer_factory):
    printer = await _printer_with_areas(printer_factory, birdseye=None)
    kwargs, body = await _check(async_client, printer.id, _two_cameras(5))
    assert kwargs["roi"] is None
    assert body["roi"] == {"x": 0.15, "y": 0.35, "w": 0.70, "h": 0.55}


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("external", "query", "camera"),
    [
        # Turned on with a URL but no type: the capture falls back to the
        # built-in camera, so its live camera's references count (#3870).
        ({"external_camera_enabled": True, "external_camera_url": "rtsp://192.0.2.7/live"}, "", "birdseye"),
        # Asked for the external camera on a printer without one: the same.
        ({}, "?use_external=true", "birdseye"),
        (
            {
                "external_camera_enabled": True,
                "external_camera_url": "rtsp://192.0.2.7/live",
                "external_camera_type": "rtsp",
            },
            "",
            None,
        ),
    ],
)
async def test_check_names_the_camera_its_capture_reads(
    async_client: AsyncClient, printer_factory, external, query, camera
):
    printer = await printer_factory(**external)
    kwargs, body = await _check(async_client, printer.id, _two_cameras(5), query)
    assert kwargs["camera"] == camera
    assert body["camera"] == camera


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(("query", "camera"), [("", "birdseye"), ("?use_external=true", "birdseye")])
async def test_calibration_tags_the_camera_its_capture_reads(async_client: AsyncClient, printer_factory, query, camera):
    """Asked for the external camera on a printer without one, the capture is
    the built-in camera's, so the reference is the live camera's (#3870)."""
    printer = await printer_factory()
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=_two_cameras(5)),
        patch("backend.app.services.plate_detection.is_plate_detection_available", return_value=True),
        patch("backend.app.services.plate_detection.calibrate_plate", new_callable=AsyncMock) as mock_calibrate,
    ):
        mock_calibrate.return_value = (True, "Calibration saved (1/5 references)", 0)
        response = await async_client.post(f"/api/v1/printers/{printer.id}/camera/plate-detection/calibrate{query}")
    assert response.status_code == 200, response.text
    assert mock_calibrate.call_args.kwargs["camera"] == camera


_NULL_TYPE = {"external_camera_enabled": True, "external_camera_url": "http://192.0.2.7:81/stream"}
_FULL_EXTERNAL = {**_NULL_TYPE, "external_camera_type": "mjpeg"}


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(
    ("external", "camera"),
    [
        # Saved from Settings without touching the type dropdown, which shows
        # mjpeg but stores nothing: the plate capture falls back to the
        # built-in camera, so the status names its live camera (#3870).
        (_NULL_TYPE, "birdseye"),
        (_FULL_EXTERNAL, None),
        ({}, "birdseye"),
    ],
)
async def test_status_names_the_camera_a_check_would_read(async_client: AsyncClient, printer_factory, external, camera):
    printer = await printer_factory(**external)
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=_two_cameras(5)),
        patch("backend.app.services.plate_detection.is_plate_detection_available", return_value=True),
    ):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/camera/plate-detection/status")
    assert response.status_code == 200, response.text
    assert response.json()["camera"] == camera


@pytest.mark.asyncio
@pytest.mark.integration
async def test_status_names_the_camera_without_opencv_too(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(**_NULL_TYPE)
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=_two_cameras(5)),
        patch("backend.app.services.plate_detection.is_plate_detection_available", return_value=False),
    ):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/camera/plate-detection/status")
    assert response.json()["camera"] == "birdseye"


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize(("external", "camera"), [(_NULL_TYPE, "birdseye"), (_FULL_EXTERNAL, None)])
async def test_calibration_names_the_camera_it_tagged(async_client: AsyncClient, printer_factory, external, camera):
    printer = await printer_factory(**external)
    with (
        patch("backend.app.services.printer_manager.printer_manager.get_status", return_value=_two_cameras(5)),
        patch("backend.app.services.plate_detection.is_plate_detection_available", return_value=True),
        patch("backend.app.services.plate_detection.calibrate_plate", new_callable=AsyncMock) as mock_calibrate,
    ):
        mock_calibrate.return_value = (True, "Calibration saved (1/5 references)", 0)
        response = await async_client.post(f"/api/v1/printers/{printer.id}/camera/plate-detection/calibrate")
    assert response.status_code == 200, response.text
    assert response.json()["camera"] == camera
    assert mock_calibrate.call_args.kwargs["camera"] == camera


@pytest.mark.asyncio
@pytest.mark.integration
async def test_check_on_a_null_type_external_printer_names_the_live_camera(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(**_NULL_TYPE)
    kwargs, body = await _check(async_client, printer.id, _two_cameras(5))
    assert kwargs["camera"] == "birdseye"
    assert body["camera"] == "birdseye"
