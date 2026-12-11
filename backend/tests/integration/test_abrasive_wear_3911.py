"""Abrasive wear through a real print's end, and the printer setting (#3911).

The run's print log entry and its charge read the same rates and the same
abrasive share of the plate that ran, so they show the same wear.
"""

from __future__ import annotations

import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.core.config import settings
from backend.app.models.archive import PrintArchive
from backend.app.models.printer import Printer
from backend.tests.integration.test_billing_energy_wear_3581 import (  # noqa: F401
    WRITES_A_WAITING_CHARGE,
    _plug,
    _start,
    _switch_on,
)
from backend.tests.integration.test_external_print_confirmation_1898 import (  # noqa: F401
    _clear_print_state,
)
from backend.tests.integration.test_run_lifecycle import (  # noqa: F401
    SUBTASK,
    _all_runs,
    _charges,
    _clean,
    _complete,
    farm,
)

PLATE_FILAMENTS = "backend.app.services.abrasive_wear._plate_filaments"


def _plate(*filaments):
    """The plate the run printed, as its sliced file lists it: (filament_id, type, grams)."""
    return patch(PLATE_FILAMENTS, return_value=list(filaments))


@pytest.mark.asyncio
@pytest.mark.integration
class TestAtThePrintsEnd:
    async def _rates(self, db_session, farm, normal, abrasive):
        printer = await db_session.get(Printer, farm.printer)
        printer.wear_cost_per_hour = normal
        printer.abrasive_wear_cost_per_hour = abrasive
        await db_session.commit()

    async def test_the_charge_and_the_run_split_the_wear_by_weight(self, test_engine, db_session, farm):
        """Two hours, a quarter of the plate's grams PA-CF: 0.25 * 0.75 + 1.00 * 0.25 = 0.4375 an hour."""
        await _switch_on(db_session, "billing_completed_wear")
        await self._rates(db_session, farm, 0.25, 1.0)
        await _start(test_engine, db_session, farm, hours=2)

        plug = _plug()
        with (
            _plate(("GFA00", "PLA", 75.0), ("GFN03", "PA-CF", 25.0)) as plate,
            plug[0],
            plug[1],
            plug[2],
            plug[3],
            patch(WRITES_A_WAITING_CHARGE, new=AsyncMock()),
        ):
            await _complete(test_engine, farm.printer, "completed", name=SUBTASK)

        [charge] = await _charges(db_session)
        assert charge.description == f"Print charge: {SUBTASK} (filament 5.00 + wear 0.88)"
        [run] = await _all_runs(db_session, farm.archive)
        assert round(run.wear_cost, 3) == 0.875, "the run's wear is the charge's"
        # Both read the plate the queue item printed.
        assert {call.args[1] for call in plate.call_args_list} == {1}

    async def test_the_share_is_read_from_the_archives_own_file(self, test_engine, db_session, farm):
        """No parser mock: the archive's sliced file on disk, plate 1 as the queue item printed it."""
        archive = await db_session.get(PrintArchive, farm.archive)
        path = settings.base_dir / archive.file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                '<config><plate><metadata key="index" value="1"/>'
                '<filament id="1" tray_info_idx="GFA00" type="PLA" used_g="60"/>'
                '<filament id="2" tray_info_idx="GFG50" type="PETG-CF" used_g="20"/>'
                "</plate></config>",
            )
        try:
            await _switch_on(db_session, "billing_completed_wear")
            await self._rates(db_session, farm, 0.25, 1.0)
            await _start(test_engine, db_session, farm, hours=2)

            plug = _plug()
            with plug[0], plug[1], plug[2], plug[3], patch(WRITES_A_WAITING_CHARGE, new=AsyncMock()):
                await _complete(test_engine, farm.printer, "completed", name=SUBTASK)
        finally:
            path.unlink()

        # 2 h × (0.25 × 0.75 + 1.00 × 0.25)
        [run] = await _all_runs(db_session, farm.archive)
        assert round(run.wear_cost, 3) == 0.875
        [charge] = await _charges(db_session)
        assert charge.description.endswith("wear 0.88)")

    async def test_without_an_abrasive_rate_the_file_is_not_read(self, test_engine, db_session, farm):
        await _switch_on(db_session, "billing_completed_wear")
        await self._rates(db_session, farm, 0.25, None)
        await _start(test_engine, db_session, farm, hours=2)

        plug = _plug()
        with (
            _plate(("GFN03", "PA-CF", 25.0)) as plate,
            plug[0],
            plug[1],
            plug[2],
            plug[3],
            patch(WRITES_A_WAITING_CHARGE, new=AsyncMock()),
        ):
            await _complete(test_engine, farm.printer, "completed", name=SUBTASK)

        plate.assert_not_called()
        [run] = await _all_runs(db_session, farm.archive)
        assert round(run.wear_cost, 2) == 0.5


@pytest.mark.asyncio
@pytest.mark.integration
class TestPrinterSetting:
    async def test_set_read_and_clear(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory()

        response = await async_client.patch(
            f"/api/v1/printers/{printer.id}", json={"wear_cost_per_hour": 0.3, "abrasive_wear_cost_per_hour": 0.9}
        )
        assert response.status_code == 200
        assert (response.json()["wear_cost_per_hour"], response.json()["abrasive_wear_cost_per_hour"]) == (0.3, 0.9)

        listed = (await async_client.get("/api/v1/printers/")).json()
        assert next(p for p in listed if p["id"] == printer.id)["abrasive_wear_cost_per_hour"] == 0.9

        response = await async_client.patch(
            f"/api/v1/printers/{printer.id}", json={"abrasive_wear_cost_per_hour": None}
        )
        assert response.status_code == 200
        assert response.json()["abrasive_wear_cost_per_hour"] is None
        assert response.json()["wear_cost_per_hour"] == 0.3

    async def test_negative_rate_is_rejected(self, async_client: AsyncClient, printer_factory):
        printer = await printer_factory()
        response = await async_client.patch(f"/api/v1/printers/{printer.id}", json={"abrasive_wear_cost_per_hour": -1})
        assert response.status_code == 422
