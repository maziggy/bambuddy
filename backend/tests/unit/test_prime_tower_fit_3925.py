"""#3925: a project sliced for a printer with a smaller plate keeps its prime
tower on the plate.

The Bambu Studio CLI moves the objects and the tower to a new plate only on a
"machine switch", which it does not count when the loaded process is made for
the new printer, as Bambuddy's always is. The tower then keeps the old plate's
coordinates and the slice fails with "G-code outside of the printable area".
Bambuddy pulls it back the way Studio's app does after a printer change
(``wipe_tower_legal_corner_range``): its corner at least 15 mm inside each edge
of the area every nozzle reaches, counting the tower's size.
"""

import contextlib
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.slicer_3mf_tower import fit_prime_tower, tower_settings, tower_width

H3C_PLATE = ["0x0", "330x0", "330x320", "0x320"]
P3C_PLATE = ["0x0", "256x0", "256x256", "0x256"]


def _3mf(compression: int = zipfile.ZIP_STORED, **config) -> bytes:
    project = {
        "printable_area": H3C_PLATE,
        "enable_prime_tower": "1",
        "prime_tower_width": "60",
        "wipe_tower_x": ["219.786"],
        "wipe_tower_y": ["87.4203"],
        **config,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/project_settings.config", json.dumps(project))
    return buf.getvalue()


def _tower(data: bytes) -> tuple[list[str], list[str]]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        config = json.loads(zf.read("Metadata/project_settings.config"))
    return config["wipe_tower_x"], config["wipe_tower_y"]


class TestFitPrimeTower:
    def test_a_tower_off_the_smaller_plate_comes_back_to_its_edge(self):
        out = fit_prime_tower(_3mf(), P3C_PLATE, 60.0)
        # 256 - 60 - 15: the right-most corner Studio allows. y already fits.
        assert _tower(out) == (["181"], ["87.4203"])

    def test_a_tower_in_the_legal_range_leaves_the_file_as_it_was(self):
        source = _3mf(wipe_tower_x=["150"], printable_area=P3C_PLATE)
        assert fit_prime_tower(source, P3C_PLATE, 60.0) is source

    def test_a_tower_on_the_plate_but_inside_the_margin_comes_back(self):
        # 195 + 60 = 255 is on a 256 mm plate, but Studio keeps 15 mm for the brim.
        out = fit_prime_tower(_3mf(wipe_tower_x=["195"]), P3C_PLATE, 60.0)
        assert _tower(out)[0] == ["181"]

    def test_only_where_every_nozzle_reaches(self):
        # H2D: the left nozzle reaches x 0..325, the right one 25..350.
        h2d = ["0x0", "350x0", "350x320", "0x320"]
        areas = ["0x0,325x0,325x320,0x320", "25x0,350x0,350x320,25x320"]
        out = fit_prime_tower(_3mf(wipe_tower_x=["5", "300"], wipe_tower_y=["100", "100"]), h2d, 60.0, areas)
        assert _tower(out)[0] == ["40", "250"]

    def test_a_tower_the_file_turns_off_is_fitted_too(self):
        # The process sliced with may turn it on; an unprinted tower's position is unused.
        out = fit_prime_tower(_3mf(enable_prime_tower="0"), P3C_PLATE, 60.0)
        assert _tower(out)[0] == ["181"]

    def test_every_plate_is_fitted(self):
        out = fit_prime_tower(_3mf(wipe_tower_x=["219.786", "40"], wipe_tower_y=["87.4", "290"]), P3C_PLATE, 60.0)
        assert _tower(out) == (["181", "40"], ["87.4", "181"])

    def test_a_plate_that_does_not_start_at_zero(self):
        out = fit_prime_tower(_3mf(wipe_tower_x=["-20"]), ["-10x-10", "246x-10", "246x246", "-10x246"], 60.0)
        assert _tower(out)[0] == ["5"]

    def test_a_tower_wider_than_the_plate_pins_to_the_low_edge(self):
        out = fit_prime_tower(_3mf(), ["0x0", "80x0", "80x80", "0x80"], 60.0)
        assert _tower(out) == (["15"], ["15"])

    @pytest.mark.parametrize(
        "source",
        [
            _3mf(wipe_tower_x=[]),
            b"not a zip",
        ],
        ids=["no-tower-position", "unreadable"],
    )
    def test_left_alone(self, source):
        assert fit_prime_tower(source, P3C_PLATE, 60.0) == source

    def test_an_unreadable_plate_leaves_the_file_alone(self):
        source = _3mf()
        assert fit_prime_tower(source, ["junk"], 60.0) is source


class TestTowerSettings:
    def test_reads_the_tower_and_plate(self):
        settings = tower_settings(_3mf())
        assert settings is not None
        assert settings.plate == H3C_PLATE
        assert settings.width == 60.0

    def test_a_file_without_a_plate(self):
        settings = tower_settings(_3mf(printable_area=None))
        assert settings is not None and settings.plate is None

    def test_none_without_a_tower_position(self):
        assert tower_settings(_3mf(wipe_tower_x=[])) is None
        assert tower_settings(b"not a zip") is None

    def test_width_falls_back_to_studios_default(self):
        assert tower_width(0.0, 0.0) == 35.0
        assert tower_width(60.0, 35.0) == 60.0


def _resolved(profile: dict | None):
    from backend.app.services.slicer_api import ResolvedProfile

    return ResolvedProfile(profile, "ok" if profile else "sidecar_unavailable")


async def _slice(
    source: bytes,
    printer: dict | None,
    process: dict | None,
    resolve_error=None,
    models: tuple[str | None, str | None] = (None, None),
    **request_fields,
):
    """The bytes the slice was sent, with the sidecar resolving the presets as given."""
    from backend.app.api.routes.library import _run_slicer_with_fallback
    from backend.app.core.printer_scope import ALL_PRINTERS
    from backend.app.schemas.slicer import PresetRef, SliceRequest
    from backend.app.services import preset_resolver, slicer_api as slicer_api_module

    request = SliceRequest(
        printer_preset=PresetRef(source="standard", id="Bambu Lab P3C 0.4 nozzle"),
        process_preset=PresetRef(source="standard", id="0.20mm Standard @BBL P3C"),
        filament_presets=[PresetRef(source="standard", id="Bambu PLA Basic @BBL P3C")],
        plate=1,
        **request_fields,
    )
    service = MagicMock()
    service.close = AsyncMock()
    service.resolve_profile = AsyncMock(
        side_effect=resolve_error or (lambda _json, category: _resolved(printer if category == "machine" else process))
    )
    service.slice_with_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))
    service.slice_without_profiles = AsyncMock(side_effect=slicer_api_module.SlicerApiServerError("stop here"))

    async def _setting(_db, key):
        return {"preferred_slicer": "bambu_studio", "bambu_studio_api_url": "http://sidecar:3000"}.get(key)

    async def _resolve(_db, _user, ref, slot):
        return preset_resolver._resolve_standard(ref, slot)

    with (
        patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(side_effect=_setting)),
        patch("backend.app.services.preset_resolver.resolve_preset_ref", new=AsyncMock(side_effect=_resolve)),
        patch("backend.app.services.slicer_3mf_convert.extract_source_printer_model", return_value=models[0]),
        patch("backend.app.api.routes.library._resolve_target_printer_model", new=AsyncMock(return_value=models[1])),
        patch.object(slicer_api_module, "SlicerApiService", return_value=service),
        patch.object(slicer_api_module, "get_stall_timeout_seconds", new=AsyncMock(return_value=60.0)),
        patch("backend.app.services.filament_map.auto_filament_map", new=AsyncMock(return_value=None)),
        patch("backend.app.services.nozzle_fit.fitted_nozzles_for", new=AsyncMock(return_value=[])),
        patch("backend.app.services.nozzle_volume_type.auto_nozzle_volume_type", new=AsyncMock(return_value=None)),
        contextlib.suppress(Exception),
    ):
        await _run_slicer_with_fallback(
            SimpleNamespace(get=AsyncMock(return_value=None)),
            model_bytes=source,
            model_filename="part.3mf",
            request=request,
            current_user_id=None,
            printer_scope=ALL_PRINTERS,
        )
    return service, service.slice_with_profiles.await_args.kwargs["model_bytes"]


@pytest.mark.asyncio
class TestTheSlice:
    async def test_the_tower_is_fitted_to_the_target_plate(self):
        _, sent = await _slice(_3mf(), {"printable_area": P3C_PLATE}, {"prime_tower_width": "60"})
        assert _tower(sent)[0] == ["181"]

    async def test_the_wider_of_the_file_and_process_widths_is_used(self):
        _, sent = await _slice(_3mf(), {"printable_area": P3C_PLATE}, {"prime_tower_width": "35"})
        assert _tower(sent)[0] == ["181"]

    @pytest.mark.parametrize("file_width", ["35", None])
    async def test_a_process_wider_than_the_file_wins(self, file_width):
        source = _3mf(prime_tower_width=file_width)
        _, sent = await _slice(source, {"printable_area": P3C_PLATE}, {"prime_tower_width": "60"})
        assert _tower(sent)[0] == ["181"]

    async def test_a_plate_the_sidecar_cannot_resolve_leaves_the_tower(self):
        _, sent = await _slice(_3mf(), None, None)
        assert _tower(sent)[0] == ["219.786"]

    async def test_no_lookup_without_a_tower(self):
        service, _ = await _slice(_3mf(wipe_tower_x=[]), {"printable_area": P3C_PLATE}, {})
        service.resolve_profile.assert_not_awaited()

    async def test_no_lookup_for_the_files_own_printer(self):
        service, sent = await _slice(_3mf(), {"printable_area": P3C_PLATE}, {}, models=("H3C", "H3C"))
        service.resolve_profile.assert_not_awaited()
        assert _tower(sent)[0] == ["219.786"]

    async def test_a_plate_the_same_size_is_left_alone(self):
        source = _3mf(printable_area=P3C_PLATE, wipe_tower_x=["195"])
        _, sent = await _slice(source, {"printable_area": P3C_PLATE}, {"prime_tower_width": "60"})
        assert sent == source

    async def test_a_file_without_a_plate_is_fitted(self):
        _, sent = await _slice(_3mf(printable_area=None), {"printable_area": P3C_PLATE}, {"prime_tower_width": "60"})
        assert _tower(sent)[0] == ["181"]

    async def test_no_width_anywhere_takes_studios_default(self):
        # 256 - 35 - 15.
        _, sent = await _slice(_3mf(prime_tower_width=None, wipe_tower_x=["240"]), {"printable_area": P3C_PLATE}, {})
        assert _tower(sent)[0] == ["206"]

    async def test_a_damaged_archive_entry_still_slices(self):
        # The model entry's bytes no longer match its CRC: reading it raises.
        source = _3mf().replace(b"<model/>", b"<modxl/>")
        _, sent = await _slice(source, {"printable_area": P3C_PLATE}, {"prime_tower_width": "60"})
        assert sent == source

    async def test_an_unresolved_plate_is_logged(self, caplog):
        with caplog.at_level("WARNING"):
            await _slice(_3mf(), None, None)
        assert "Prime tower not checked against the target plate" in caplog.text

    async def test_a_failed_lookup_still_slices(self):
        # Best effort: the check never stops a slice it would not have stopped.
        _, sent = await _slice(_3mf(), None, None, resolve_error=RuntimeError("odd answer"))
        assert _tower(sent)[0] == ["219.786"]
