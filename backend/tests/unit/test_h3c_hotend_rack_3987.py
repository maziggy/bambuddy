"""An H3C is sliced for its hotend rack (#3987).

The H3C is one extruder with nine hotends, and TPU 2.85mm prints only on its
TPU285 hotend. Sliced without the rack, the CLI cut the file for one Standard
hotend, put the TPU on it, and the printer refused it (HMS 0500-80D0). The
rack is read from the printer as Bambu Studio reads it and sent to the
sidecar, which then puts each filament on a hotend of the type it needs.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from backend.app.models.printer import Printer
from backend.app.schemas.slicer import PresetRef, SliceRequest
from backend.app.services import nozzle_volume_type as nvt
from backend.app.services.nozzle_volume_type import HotendRack, auto_hotend_rack, hotend_rack
from backend.app.services.slicer_api import SlicerApiService
from backend.tests.unit.test_slice_filament_map import TestSliceRouteWiring as FilamentMapRouteWiring


def _hotend(nozzle_id: int, code: str = "HS01", diameter: str = "0.4", addr_id: int | None = None) -> dict:
    """One ``nozzle_rack`` entry as bambu_mqtt stores it."""
    return {"id": nozzle_id, "type": code, "diameter": diameter, "addr_id": addr_id}


def _report_rack() -> list[dict]:
    """The report's H3C: Standard 0.4 at 0-6, the TPU285 hotend on the toolhead
    (id 0, home 7), and a 0.2 at 8."""
    rack = [_hotend(16 + p, addr_id=p) for p in range(7)]
    rack.append(_hotend(0, "HT01", "0.4", addr_id=7))
    rack.append(_hotend(24, "HS01", "0.2", addr_id=8))
    return rack


REPORT_TYPES = ("Standard",) * 7 + ("TPU285", "Standard")
REPORT_DIAMETERS = ("0.4",) * 8 + ("0.2",)

H3C_PROFILE = json.dumps({"name": "Bambu Lab H3C 0.4 nozzle", "extruder_max_nozzle_count": ["9"]})
H3C_STUB = json.dumps({"inherits": "Bambu Lab H3C 0.4 nozzle"})


class TestHotendRack:
    def test_the_reports_rack_in_rack_order(self):
        rack = hotend_rack(SimpleNamespace(nozzle_rack=_report_rack()), 9)
        assert rack == HotendRack(REPORT_TYPES, REPORT_DIAMETERS)

    def test_without_a_size_every_position_the_printer_lists(self):
        assert hotend_rack(SimpleNamespace(nozzle_rack=_report_rack())) == HotendRack(REPORT_TYPES, REPORT_DIAMETERS)

    @pytest.mark.parametrize(
        ("code", "volume_type"),
        [
            ("HS01", "Standard"),
            ("HH01", "High Flow"),
            ("HE01", "High Flow"),
            ("HU01", "TPU High Flow"),
            ("HT01", "TPU285"),
            ("HB01", "E3D High Flow"),
        ],
    )
    def test_the_type_is_the_codes_second_letter_as_in_bambu_studio(self, code, volume_type):
        rack = [_hotend(16, code), _hotend(17)]
        assert hotend_rack(SimpleNamespace(nozzle_rack=rack), 2).volume_types[0] == volume_type

    def test_a_missing_position_describes_nothing(self):
        rack = [e for e in _report_rack() if e.get("addr_id") != 4]
        assert hotend_rack(SimpleNamespace(nozzle_rack=rack), 9) is None

    @pytest.mark.parametrize("bad", [{"type": "HX01"}, {"type": ""}, {"diameter": ""}, {"diameter": "0"}])
    def test_a_hotend_that_cannot_be_read_describes_nothing(self, bad):
        rack = _report_rack()
        rack[3] = {**rack[3], **bad}
        assert hotend_rack(SimpleNamespace(nozzle_rack=rack), 9) is None

    def test_one_hotend_is_no_rack(self):
        assert hotend_rack(SimpleNamespace(nozzle_rack=[_hotend(16)])) is None
        assert hotend_rack(SimpleNamespace(nozzle_rack=[])) is None


class TestAutoHotendRack:
    @pytest.fixture
    def printers(self, monkeypatch):
        rows: list[Printer] = []
        statuses: dict[int, object] = {}
        monkeypatch.setattr(nvt.printer_manager, "get_status", lambda pid: statuses.get(pid))
        db = MagicMock()

        async def execute(query):
            assert "ORDER BY printers.name" in str(query)
            return MagicMock(scalars=lambda: MagicMock(all=lambda: sorted(rows, key=lambda p: p.name)))

        db.execute = execute

        def add(pid, name, rack, *, connected=True, model="H3C"):
            rows.append(Printer(id=pid, name=name, model=model, nozzle_count=1, is_active=True))
            statuses[pid] = SimpleNamespace(connected=connected, nozzle_rack=rack)

        return SimpleNamespace(db=db, add=add)

    async def test_the_first_printer_by_name_that_reports_its_rack(self, printers):
        printers.add(1, "Workshop", _report_rack())
        printers.add(2, "Attic", _report_rack()[:4])
        printers.add(3, "Basement", [_hotend(16 + p, "HH01") for p in range(9)], connected=False)
        rack = await auto_hotend_rack(printers.db, target_model="H3C", printer_json=H3C_PROFILE, allows=lambda _p: True)
        assert rack == HotendRack(REPORT_TYPES, REPORT_DIAMETERS)

    async def test_only_printers_the_caller_may_use(self, printers):
        printers.add(1, "Workshop", _report_rack())
        assert (
            await auto_hotend_rack(printers.db, target_model="H3C", printer_json=H3C_PROFILE, allows=lambda p: p == 2)
            is None
        )

    async def test_a_stock_stub_takes_the_size_from_the_printer(self, printers):
        printers.add(1, "Workshop", _report_rack())
        rack = await auto_hotend_rack(printers.db, target_model="N10", printer_json=H3C_STUB, allows=lambda _p: True)
        assert rack == HotendRack(REPORT_TYPES, REPORT_DIAMETERS)

    @pytest.mark.parametrize("model", ["H2C", "H2D", "X1C", None])
    async def test_printers_without_a_hotend_rack_are_left_alone(self, printers, model):
        printers.add(1, "Workshop", _report_rack(), model=model or "X1C")
        assert (
            await auto_hotend_rack(printers.db, target_model=model, printer_json=H3C_PROFILE, allows=lambda _p: True)
            is None
        )

    async def test_a_failing_lookup_slices_as_before(self):
        db = MagicMock(execute=AsyncMock(side_effect=RuntimeError("db gone")))
        assert await auto_hotend_rack(db, target_model="H3C", printer_json=H3C_PROFILE, allows=lambda _p: True) is None


class TestSidecarPayload:
    async def _body(self, **kwargs) -> bytes:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = request.content
            return httpx.Response(
                status_code=200,
                content=b"3MF",
                headers={"x-print-time-seconds": "0", "x-filament-used-g": "0", "x-filament-used-mm": "0"},
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        service = SlicerApiService("http://sidecar:3000", client=client)
        await service.slice_with_profiles(
            model_bytes=b"x",
            model_filename="Cube.stl",
            printer_profile_json="{}",
            process_profile_json="{}",
            filament_profile_jsons=["{}"],
            **kwargs,
        )
        return captured["body"]

    async def test_the_rack_is_sent_as_the_sidecars_fields(self):
        body = await self._body(hotend_rack=HotendRack(REPORT_TYPES, REPORT_DIAMETERS))
        assert b'name="extruderNozzleCount"\r\n\r\n9\r\n' in body
        assert (
            b'name="extruderNozzleVolumeType"\r\n\r\n'
            b"Standard,Standard,Standard,Standard,Standard,Standard,Standard,TPU285,Standard\r\n"
        ) in body
        assert b'name="extruderNozzleDiameter"\r\n\r\n0.4,0.4,0.4,0.4,0.4,0.4,0.4,0.4,0.2\r\n' in body

    async def test_no_rack_sends_no_field(self):
        assert b"extruderNozzle" not in await self._body()


class TestSliceRouteWiring:
    wiring = FilamentMapRouteWiring()
    RACK = HotendRack(REPORT_TYPES, REPORT_DIAMETERS)

    def _request(self, **kwargs) -> SliceRequest:
        return SliceRequest(
            printer_preset=PresetRef(source="local", id="printer"),
            process_preset=PresetRef(source="local", id="process"),
            filament_presets=[PresetRef(source="local", id="tpu")],
            export_3mf=True,
            **kwargs,
        )

    async def _run(self, request, *, rack=RACK, slicer="bambu_studio"):
        auto_rack = AsyncMock(return_value=rack)
        auto_flow = AsyncMock(return_value=["Standard"])

        async def _setting(_db, key):
            return {
                "preferred_slicer": slicer,
                "bambu_studio_api_url": "http://sidecar:3001",
                "orcaslicer_api_url": "http://sidecar:3000",
            }.get(key)

        patches = (
            patch("backend.app.services.nozzle_volume_type.auto_hotend_rack", new=auto_rack),
            patch("backend.app.services.nozzle_volume_type.auto_nozzle_volume_type", new=auto_flow),
            patch("backend.app.api.routes.settings.get_setting", new=AsyncMock(side_effect=_setting)),
        )
        service, _ = await self.wiring._run(request, printer_json=H3C_PROFILE, extra_patches=patches)
        return service.slice_with_profiles.await_args.kwargs, auto_rack

    async def test_the_printers_rack_is_sent_and_the_flow_left_to_it(self):
        kwargs, auto_rack = await self._run(self._request())
        assert kwargs["hotend_rack"] == self.RACK
        assert kwargs["nozzle_volume_type"] is None
        assert auto_rack.await_args.kwargs["target_model"] == "H3C"
        assert auto_rack.await_args.kwargs["printer_json"] == H3C_PROFILE

    async def test_the_rack_wins_over_the_dialogs_flow(self):
        kwargs, _ = await self._run(self._request(nozzle_volume_type=["Standard"]))
        assert kwargs["hotend_rack"] == self.RACK
        assert kwargs["nozzle_volume_type"] is None

    async def test_without_a_rack_the_flow_is_sent_as_before(self):
        kwargs, _ = await self._run(self._request(nozzle_volume_type=["Standard"]), rack=None)
        assert kwargs["hotend_rack"] is None
        assert kwargs["nozzle_volume_type"] == ["Standard"]

    async def test_orcaslicer_gets_no_rack(self):
        kwargs, auto_rack = await self._run(self._request(), slicer="orcaslicer")
        assert kwargs["hotend_rack"] is None
        auto_rack.assert_not_awaited()
