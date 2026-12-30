"""A slicer rack pick that arrives late becomes each job's rack choice (#4165).

The slicer's options can land after the virtual printer queued the jobs.
Each plate has its own filament groups, so the pick is turned into a rack
choice per job, from that job's own plate.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.virtual_printer.manager import VirtualPrinterInstance
from backend.app.utils.threemf_tools import RackGroup, RackPlan

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _plan(slot_groups):
    """Group 0 is the fixed hotend, every other group is on the rack."""
    return RackPlan(
        slot_groups=slot_groups,
        groups={
            g: RackGroup(group_id=g, on_rack=g != 0, nozzle_diameter="0.40", volume_type="High Flow")
            for g in set(slot_groups)
        },
    )


async def test_each_job_gets_the_choice_of_its_own_plate(test_engine, db_session, printer_factory, tmp_path):
    printer = await printer_factory()
    plate_1 = PrintQueueItem(printer_id=printer.id, status="pending", position=1, plate_id=1)
    plate_2 = PrintQueueItem(printer_id=printer.id, status="pending", position=2, plate_id=2)
    unreadable = PrintQueueItem(printer_id=printer.id, status="pending", position=3, plate_id=3)
    db_session.add_all([plate_1, plate_2, unreadable])
    await db_session.commit()

    inst = VirtualPrinterInstance(
        target_printer_id=printer.id,
        vp_id=95,
        name="LateRackChoice",
        mode="queue",
        model="O1C2",
        access_code="12345678",
        serial_suffix="391800095",
        base_dir=tmp_path,
        session_factory=async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False),
    )
    inst._mqtt = MagicMock()
    inst._recent_queue_items["test.3mf"] = ([plate_1.id, plate_2.id, unreadable.id], 1_000_000.0)
    # Same wire, different groups per plate; the third plate has no rack plan.
    inst._recent_queue_item_rack_plans["test.3mf"] = {
        plate_1.id: _plan([1, 0, 2]),
        plate_2.id: _plan([2, 0, 1]),
    }

    with patch("backend.app.services.virtual_printer.manager.time.monotonic", return_value=1_000_001.0):
        await inst.on_print_command(
            "test.3mf",
            {"command": "project_file", "file": "test.3mf", "nozzle_mapping": [16, 1, 18], "timelapse": True},
        )

    for item in (plate_1, plate_2, unreadable):
        await db_session.refresh(item)
    assert json.loads(plate_1.nozzle_rack_choice) == {"1": 1, "2": 3}
    assert json.loads(plate_2.nozzle_rack_choice) == {"2": 1, "1": 3}
    assert plate_1.nozzle_mapping is None and plate_2.nozzle_mapping is None
    assert json.loads(unreadable.nozzle_mapping) == [16, 1, 18]
    assert unreadable.nozzle_rack_choice is None
    # The shared fields still reach every job.
    assert plate_1.timelapse and plate_2.timelapse and unreadable.timelapse
    assert "test.3mf" not in inst._recent_queue_item_rack_plans
