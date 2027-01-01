"""Farm days for the queue's waiting notifications (#3967).

A small farm of three X1Cs runs for many scheduler passes: jobs and copies go
out, print for a while and end, plates wait to be confirmed, a plate changer
runs empty, printers are switched off and on, uploads are refused and the
scheduler restarts. Every "Queue Job Waiting" is recorded with the pass it went
out in, next to the reason of every job after that pass.

The check ("storm") is the issue's: the same ask told again although nothing
new happened. A notice is a storm when each thing it asks for was told before,
for the same printer (pinned jobs) or for "Any X1C", and stood ever since:

* some pending job of that printer or model showed it at the end of every pass
  in between;
* a filament ask also stands through a pass in which no job of that scope named
  any filament (a busy printer hides it);
* a job matched to a printer while its upload runs keeps showing what it showed
  before (a refused upload hands it back).

The scenarios also count what must still be told: every plate that waits, and a
printer that goes offline again after printing.
"""

from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update

from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.bambu_ftp import FtpFailureKind
from backend.app.services.print_scheduler import _ASK, PrintScheduler, _wait_asks
from backend.tests.unit.test_scheduler_loaded_filament_first_3587 import (
    _add_item,
    _mode,
    _run,
    _set,
    ctx,  # noqa: F401 - fixture
)

WAITING = "backend.app.services.notification_service.notification_service.on_queue_job_waiting"
MODEL = "model"


class Farm:
    """Printers 1-3 (X1C). ``unmatched`` lack the filament every model job needs."""

    def __init__(self, ctx, *, prints_for: int = 4, plate_confirm: bool = False):
        self.ctx = ctx
        self.scheduler = PrintScheduler()
        self.waiting = AsyncMock()
        self.on: set[int] = {1, 2, 3}
        self.unmatched: set[int] = set()
        self.refusing: set[int] = set()
        self.plate_wait: set[int] = set()
        self.plate_confirm = plate_confirm
        self.prints_for = prints_for
        # printer id -> (queue item id, pass its print ends after)
        self.printing: dict[int, tuple[int, int]] = {}
        # printer id -> passes a print of another, untracked job still runs
        self.other_job: dict[int, int] = {}
        self.pass_no = 0
        # (pass, {item id: (scope, reason)}, [(scope, notice)])
        self.log: list[tuple[int, dict[int, tuple[object, str | None]], list[tuple[object, str]]]] = []
        self.jobs: list[int] = []

    def restart(self) -> None:
        self.scheduler = PrintScheduler()

    async def add(self, **fields) -> int:
        item_id = await _add_item(self.ctx, position=len(self.jobs) + 1, **fields)
        self.jobs.append(item_id)
        return item_id

    async def plates(self, pid: int, remaining: int | None) -> None:
        async with self.ctx.session_maker() as db:
            await db.execute(
                update(Printer)
                .where(Printer.id == pid)
                .values(plate_capacity=None if remaining is None else 5, plates_remaining=remaining)
            )
            await db.commit()

    def busy(self, pid: int) -> bool:
        return pid in self.printing or self.other_job.get(pid, 0) > 0

    def confirm_plate(self, pid: int) -> None:
        self.plate_wait.discard(pid)

    async def _set_status(self, item_id: int, **values) -> None:
        async with self.ctx.session_maker() as db:
            await db.execute(update(PrintQueueItem).where(PrintQueueItem.id == item_id).values(**values))
            await db.commit()

    async def _refuse(self, item_id: int, pid: int) -> list[tuple[object, str]]:
        before = len(self.waiting.await_args_list)
        async with self.ctx.session_maker() as db:
            item = (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id == item_id))).scalar_one()
            printer = (await db.execute(select(Printer).where(Printer.id == pid))).scalar_one()
            with (
                patch(WAITING, self.waiting),
                patch("backend.app.services.print_scheduler.ws_manager.send_queue_item_failed", AsyncMock()),
            ):
                await self.scheduler._requeue_after_upload_refused(
                    db, item, printer, "refused", None, FtpFailureKind.NETWORK
                )
        return [self._notice(c) for c in self.waiting.await_args_list[before:]]

    @staticmethod
    def _notice(call) -> tuple[object, str]:
        return (call.kwargs.get("printer_id") or MODEL, call.kwargs["waiting_reason"])

    async def pass_(self, n: int = 1) -> None:
        for _ in range(n):
            await self._one_pass()

    async def _one_pass(self) -> None:
        self.pass_no += 1
        # Prints that end now leave their printer idle, or waiting for its plate.
        for pid, (item_id, ends) in list(self.printing.items()):
            if self.pass_no > ends:
                del self.printing[pid]
                await self._set_status(item_id, status="completed")
                if self.plate_confirm:
                    self.plate_wait.add(pid)
        for pid in list(self.other_job):
            self.other_job[pid] -= 1
            if self.other_job[pid] <= 0:
                del self.other_job[pid]
        on, plate_wait = set(self.on), set(self.plate_wait)
        busy = {pid for pid in on if self.busy(pid)}
        launched = MagicMock()
        before = len(self.waiting.await_args_list)
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "backend.app.services.print_scheduler._plate_clear_holds",
                    MagicMock(side_effect=lambda pid, req: pid in plate_wait),
                )
            )
            await _run(
                self.ctx,
                self.scheduler,
                waiting=self.waiting,
                launched=launched,
                connected=lambda pid: pid in on,
                idle=lambda pid: pid in on and pid not in busy and pid not in plate_wait,
                unmatched_on=set(self.unmatched),
            )
        told = [self._notice(c) for c in self.waiting.await_args_list[before:]]
        # The pass's dispatches: refused, or printing until `prints_for` passes from now.
        if launched.called:
            ids, item_printers, _limit = launched.call_args[0]
            for item_id in ids:
                pid = item_printers[item_id]
                if pid in self.refusing:
                    told += await self._refuse(item_id, pid)
                    continue
                await self._set_status(item_id, status="printing", printer_id=pid)
                self.printing[pid] = (item_id, self.pass_no + self.prints_for)
        reasons = {}
        async with self.ctx.session_maker() as db:
            for item in (await db.execute(select(PrintQueueItem).where(PrintQueueItem.id.in_(self.jobs)))).scalars():
                if item.status != "pending":
                    continue
                scope = item.printer_id or MODEL
                if item.target_model and item.printer_id:
                    # A model job matched to a printer shows its reason again once handed back.
                    reasons[item.id] = (MODEL, None)
                    continue
                reasons[item.id] = (scope, item.waiting_reason)
        self.log.append((self.pass_no, reasons, told))

    def storms(self) -> list[str]:
        storms: list[str] = []
        told_at: dict[tuple[object, tuple[str, str]], int] = {}
        last_shown: dict[int, tuple[object, str | None]] = {}
        stood: dict[tuple[object, tuple[str, str]], bool] = {}
        for pass_no, reasons, told in self.log:
            for scope, notice in told:
                asks = {a for a in _wait_asks(notice, ("X1C",)) if a[0] != "stock"}
                if asks and all(told_at.get((scope, a)) is not None and stood.get((scope, a)) for a in asks):
                    storms.append(f"pass {pass_no}: {notice!r} told again for {scope}")
                for a in asks:
                    told_at[(scope, a)] = pass_no
                    stood[(scope, a)] = True
            # What each scope shows at the end of this pass.
            shown: dict[object, set[tuple[str, str]]] = {}
            names_filament: set[object] = set()
            for item_id, (scope, reason) in reasons.items():
                if reason is None and item_id in last_shown and scope == MODEL:
                    scope, reason = last_shown[item_id]
                last_shown[item_id] = (scope, reason)
                asks = _wait_asks(reason, ("X1C",))
                shown.setdefault(scope, set()).update(asks)
                if any(kind != _ASK for kind, _text in asks):
                    names_filament.add(scope)
            for scope, ask in list(stood):
                if not stood[(scope, ask)]:
                    continue
                hidden = ask[0] != _ASK and scope in shown and scope not in names_filament
                stood[(scope, ask)] = ask in shown.get(scope, set()) or hidden
        return storms

    def episodes(self, reason: str) -> int:
        """How many times a run of passes began in which some job showed *reason*."""
        runs, showing = 0, False
        for _pass, reasons, _told in self.log:
            now = any(r == reason for _scope, r in reasons.values())
            runs += now and not showing
            showing = now
        return runs

    def told(self) -> list[tuple[int, object, str]]:
        return [(pass_no, scope, notice) for pass_no, _reasons, told in self.log for scope, notice in told]

    def dump(self) -> str:
        return "\n".join(f"{p:4d} {r} -> {t}" for p, r, t in self.log)


async def _model_day(farm: Farm, *, copies: int, restart: bool) -> None:
    """An "Any X1C" job in copies over a day, and more copies queued in the afternoon."""
    f = farm
    for _ in range(copies):
        await f.add()
    # Night: every printer off and without a plug.
    f.on = set()
    await f.pass_(4)
    # Morning: on. X1C-1 and X1C-2 lack the filament, X1C-3 prints someone else's job.
    f.on = {1, 2, 3}
    f.unmatched = {1, 2}
    f.other_job = {3: 6}
    await f.pass_(8)
    # X1C-3 takes copies; X1C-1 prints others' jobs on and off in between.
    for turn in range(4):
        f.other_job[1] = 3 if turn % 2 else 0
        await f.pass_(5)
    if restart:
        f.restart()
        await f.pass_(3)
    # X1C-3 runs out of plates, X1C-2 gets the filament but refuses every upload.
    await f.plates(3, 0)
    f.unmatched = {1}
    f.refusing = {2}
    for _ in range(2):
        await f.add()
    for _ in range(5):
        await f.pass_(3)
        f.scheduler._upload_backoff.clear()  # the backoff has run out by the next round
    # X1C-2 takes files again, X1C-3 is refilled; X1C-1 prints others' jobs on and off.
    f.refusing = set()
    await f.plates(3, 5)
    for turn in range(6):
        f.other_job[1] = 2 if turn % 2 else 0
        await f.pass_(4)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on48", "onNL"])
@pytest.mark.parametrize("copies", [1, 4])
@pytest.mark.parametrize("restart", [False, True])
async def test_model_job_farm_day(ctx, mode, copies, restart):
    await _mode(ctx, on=mode != "off", hours={"off": None, "on48": "48", "onNL": "None"}[mode])
    farm = Farm(ctx, prints_for=8)
    await _model_day(farm, copies=copies, restart=restart)
    storms = farm.storms()
    assert not storms, "\n".join(storms) + "\n" + farm.dump()
    told = [notice for _pass, _scope, notice in farm.told()]
    # What is new is told: every X1C off with no plug, X1C-2's refused upload
    # once, and X1C-3's empty plate changer once.
    assert told[0] == "Offline, no Auto On smart plug: X1C-1, X1C-2, X1C-3", farm.dump()
    # With a maximum wait the plate changer next to a filament wait is never told
    # (#3967 case 7, a later change); without one the new copies tell it.
    plate_changer = sum("Plate changer empty: X1C-3" in notice for notice in told)
    assert plate_changer == (0 if mode == "on48" else 1), farm.dump()
    assert sum("X1C-2 is not accepting files" in notice for notice in told) == 1, farm.dump()


async def _pinned_day(farm: Farm, *, batch: int, restart: bool) -> None:
    """A batch pinned to X1C-1, a plate to confirm after every print."""
    f = farm
    for _ in range(batch):
        await f.add(printer_id=1)
    for round_no in range(batch):
        await f.pass_(f.prints_for + 2)
        if restart and round_no == 1:
            f.restart()
        await f.pass_(3)
        f.confirm_plate(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("filament_first", [False, True])
@pytest.mark.parametrize("restart", [False, True])
async def test_pinned_batch_farm_day(ctx, filament_first, restart):
    await _mode(ctx, on=filament_first, hours="None")
    farm = Farm(ctx, plate_confirm=True)
    await _pinned_day(farm, batch=4, restart=restart)
    storms = farm.storms()
    assert not storms, "\n".join(storms) + "\n" + farm.dump()
    told = [notice for _pass, _scope, notice in farm.told()]
    # Every plate left behind by a print with a job waiting behind it is told once.
    plate = "Waiting for plate confirmation: X1C-1"
    assert farm.episodes(plate) == 3
    assert told == [plate] * 3, farm.dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("period", [1, 3])
async def test_printer_switched_off_between_prints(ctx, period):
    """X1C-1, without a plug, is switched off after each print: each time is told, once for its jobs."""
    await _mode(ctx, on=False, hours=None)
    farm = Farm(ctx, prints_for=2)
    for _ in range(4):
        await farm.add(printer_id=1)
    for _ in range(4):
        farm.on = {2, 3}
        await farm.pass_(period)
        farm.on = {1, 2, 3}
        await farm.pass_(1)
    storms = farm.storms()
    assert not storms, "\n".join(storms) + "\n" + farm.dump()
    told = [notice for _pass, _scope, notice in farm.told()]
    offline = "Offline, no Auto On smart plug: X1C-1"
    assert farm.episodes(offline) >= 2
    assert told == [offline] * farm.episodes(offline), farm.dump()


@pytest.mark.asyncio
async def test_a_model_job_and_a_pinned_job_on_one_printer(ctx):
    """Both wait for X1C-2's plate changer: once for the printer, once for "Any X1C"."""
    await _mode(ctx, on=False, hours=None)
    await _set(ctx, "require_plate_clear", "false")
    farm = Farm(ctx)
    await farm.plates(2, 0)
    farm.other_job = {1: 50, 3: 50}
    for _ in range(2):
        await farm.add()
        await farm.add(printer_id=2)
    await farm.pass_(5)
    storms = farm.storms()
    assert not storms, "\n".join(storms) + "\n" + farm.dump()
    assert sorted((str(scope), notice) for _pass, scope, notice in farm.told()) == [
        ("2", "Plate changer empty: X1C-2"),
        ("model", "Plate changer empty: X1C-2 | Busy: X1C-1, X1C-3"),
    ], farm.dump()
