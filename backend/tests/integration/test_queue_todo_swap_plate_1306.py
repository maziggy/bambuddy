"""GET /queue/todo: build plates to swap for the waiting jobs (#1306)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem, PrintQueueVariant
from backend.app.models.settings import Settings
from backend.tests.integration.test_printer_scope_1727 import _admin_token, _auth, _group, _user
from backend.tests.integration.test_queue_todo_3615 import (  # noqa: F401 - fixtures
    URL,
    _quiet_scheduler_state,
    make_item,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

SMOOTH, TEXTURED = {"required_plate_type": "smooth_pei"}, {"required_plate_type": "textured_pei"}


@pytest.fixture
async def tracking(db_session):
    db_session.add(Settings(key="build_plate_tracking_enabled", value="true"))
    await db_session.commit()


@pytest.fixture
def printer(printer_factory):
    async def _make(name, plate=None, **kwargs):
        return (
            await printer_factory(name=name, model=kwargs.pop("model", "X1C"), installed_plate_type=plate, **kwargs)
        ).id

    return _make


async def _rows(client, **kwargs):
    """(printer group, plate wanted, plate fitted, printers, jobs) of each swap entry."""
    response = await client.get(URL, **kwargs)
    assert response.status_code == 200, response.text
    return [
        (
            g["printer_name"] if g["printer_id"] else f"any {g['target_model']}",
            e["plate"]["label"],
            e["plate"]["fitted"],
            [p["name"] for p in e["printers"]],
            [j["name"] for j in e["jobs"]],
        )
        for g in response.json()["groups"]
        for e in g["entries"]
        if e["kind"] == "swap_plate"
    ]


async def test_one_row_per_printer_with_its_jobs(async_client, tracking, printer, make_item):  # noqa: F811
    a = await printer("A", "textured_pei")
    await make_item(a, "One", **SMOOTH)
    await make_item(a, "Two", **SMOOTH)
    assert await _rows(async_client) == [("A", "Smooth PEI Plate", "Textured PEI Plate", ["A"], ["One", "Two"])]
    # Recording the swap takes the row away.
    await async_client.put(f"/api/v1/printers/{a}/installed-plate", json={"plate_type": "smooth_pei"})
    assert await _rows(async_client) == []


async def test_nothing_while_tracking_is_off(async_client, printer, make_item):  # noqa: F811
    await make_item(await printer("A", "textured_pei"), **SMOOTH)
    assert await _rows(async_client) == []


async def test_a_model_job_names_every_printer_that_would_do(async_client, tracking, printer, make_item):  # noqa: F811
    await printer("A", "textured_pei")
    await printer("B", "engineering")
    await printer("Other", "textured_pei", model="A1")
    await make_item(None, "Any", target_model="X1C", **SMOOTH)
    assert await _rows(async_client) == [("any X1C", "Smooth PEI Plate", None, ["A", "B"], ["Any"])]


@pytest.mark.parametrize("plate", ["smooth_pei", None], ids=["right-plate", "untracked"])
async def test_no_swap_when_some_printer_already_suits(async_client, tracking, printer, make_item, plate):  # noqa: F811
    """The job waits for that printer, busy or not."""
    await printer("A", "textured_pei")
    await printer("B", plate)
    await make_item(None, target_model="X1C", **SMOOTH)
    assert await _rows(async_client) == []


async def test_a_pattern_is_part_of_the_plate(async_client, tracking, printer, make_item):  # noqa: F811
    a = await printer("A", "smooth_pei")
    await make_item(a, "Job", **SMOOTH, required_plate_pattern="Carbon Fiber")
    assert await _rows(async_client) == [("A", "Smooth PEI Plate · Carbon Fiber", "Smooth PEI Plate", ["A"], ["Job"])]


@pytest.mark.parametrize(
    "job", [{"required_plate_type": "any"}, {"required_plate_type": None}, {**SMOOTH, "manual_start": True}]
)
async def test_jobs_that_ask_for_no_plate_yet(async_client, tracking, printer, make_item, job):  # noqa: F811
    await make_item(await printer("A", "textured_pei"), **job)
    assert await _rows(async_client) == []


async def test_a_printer_is_asked_for_one_plate_the_next_jobs(async_client, tracking, printer, make_item):  # noqa: F811
    a = await printer("A", "engineering")
    await make_item(a, "First", **SMOOTH)
    await make_item(a, "Second", **TEXTURED)
    await make_item(a, "Third", **SMOOTH)
    assert await _rows(async_client) == [("A", "Smooth PEI Plate", "Engineering Plate", ["A"], ["First", "Third"])]


async def test_the_plate_of_an_earlier_job_is_not_taken_away(async_client, tracking, printer, make_item):  # noqa: F811
    """The next job's plate is on: swapping it for a later job would only hold that one."""
    a = await printer("A", "textured_pei")
    await make_item(a, "Next", **TEXTURED)
    await make_item(a, "Later", **SMOOTH)
    assert await _rows(async_client) == []


async def test_two_plates_need_two_printers(async_client, tracking, printer, make_item):  # noqa: F811
    await printer("A", "engineering")
    await printer("B", "engineering")
    for name, plate in (("S", "smooth_pei"), ("T", "textured_pei"), ("C", "cool_plate")):
        await make_item(None, name, target_model="X1C", required_plate_type=plate)
    # The third plate has no printer left until one of these two is swapped.
    assert [(r[1], r[4]) for r in await _rows(async_client)] == [
        ("Smooth PEI Plate", ["S"]),
        ("Textured PEI Plate", ["T"]),
    ]


async def test_a_printer_that_is_printing_is_not_listed(async_client, tracking, printer, make_item):  # noqa: F811
    a, b = await printer("A", "textured_pei"), await printer("B", "textured_pei")
    await make_item(a, "Now", status="printing", **TEXTURED)
    await make_item(a, "Pinned", **SMOOTH)
    await make_item(None, "Any", target_model="X1C", **SMOOTH)
    assert await _rows(async_client) == [("B", "Smooth PEI Plate", "Textured PEI Plate", ["B"], ["Any"])]

    # Nor one whose print was started on the printer itself.
    pm = "backend.app.services.print_scheduler.printer_manager"
    with (
        patch(f"{pm}.is_connected", MagicMock(return_value=True)),
        patch(f"{pm}.get_status", MagicMock(return_value=MagicMock(state="RUNNING"))),
    ):
        assert await _rows(async_client) == []
    assert b


async def test_alternatives_need_the_plate_of_their_own_slice(async_client, db_session, tracking, printer):
    await printer("A", "engineering", model="X1C")
    await printer("B", "smooth_pei", model="A1")
    library = LibraryFile(filename="a.gcode.3mf", file_path="a", file_size=1, file_type="gcode.3mf")
    db_session.add(library)
    await db_session.flush()
    item = PrintQueueItem(status="pending", position=1, target_model="X1C", required_plate_type="any")
    item.variants = [
        PrintQueueVariant(library_file_id=library.id, position=i, target_model=model, required_plate_type=plate)
        for i, (model, plate) in enumerate((("X1C", "smooth_pei"), ("A1", "textured_pei")))
    ]
    db_session.add(item)
    await db_session.commit()
    ((_, label, _, printers, _),) = await _rows(async_client)
    assert (label, printers) in [("Smooth PEI Plate", ["A"]), ("Textured PEI Plate", ["B"])]


async def test_only_printers_the_caller_may_see(async_client, tracking, printer, make_item):  # noqa: F811
    a, b = await printer("A", "textured_pei"), await printer("B", "textured_pei")
    await make_item(a, "Ours", **SMOOTH)
    await make_item(b, "Theirs", **SMOOTH)
    token = await _admin_token(async_client)
    perms = await _group(async_client, token, "perms", permissions=["printers:read", "queue:read_all"])
    team = await _group(async_client, token, "team", printer_ids=[a])
    member = _auth((await _user(async_client, token, "member", [perms, team]))[0])
    assert [r[0] for r in await _rows(async_client, headers=member)] == ["A"]
