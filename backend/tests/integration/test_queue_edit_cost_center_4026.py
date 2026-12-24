"""Editing a queue job keeps its cost center (#4026).

With billing on, every edit of a queue item checked the editor's right to
bill the item's cost center, also when the edit left it on that center. So
someone with ``queue:update_all`` who is not a member of the center got a 403
for changing anything, and the edit dialog, which listed only the editor's
own centers, moved the job to their private one. Now the right is checked
only when the edit moves the job to another center; the budget is checked on
the center it stays on.
"""

from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.core.auth import get_password_hash
from backend.app.models.archive import PrintArchive
from backend.app.models.finance import CostCenter, CostCenterMember
from backend.app.models.group import Group
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.user import User

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

PASSWORD = "Pass1word!"


async def _set(db_session, key: str, value: str) -> None:
    row = await db_session.scalar(select(Settings).where(Settings.key == key))
    if row is None:
        db_session.add(Settings(key=key, value=value))
    else:
        row.value = value
    await db_session.commit()


async def _stored(test_engine, item_id: int) -> PrintQueueItem:
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as fresh:
        item = await fresh.get(PrintQueueItem, item_id)
    assert item is not None
    return item


async def _login(client: AsyncClient, username: str) -> dict[str, str]:
    response = await client.post("/api/v1/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
async def world(db_session):
    """A job of the owner's on the Lab center, and an editor who manages the
    queue but is no member of Lab: they have their own private center, and
    there is another public one they may not use either."""
    await _set(db_session, "auth_enabled", "true")
    await _set(db_session, "advanced_auth_enabled", "false")
    group = Group(
        name="queue-managers-4026",
        description="t",
        permissions=["queue:create", "queue:read_all", "queue:update_all"],
        is_system=False,
    )
    db_session.add(group)
    await db_session.flush()
    admin = User(username="admin4026", password_hash=get_password_hash(PASSWORD), role="admin", is_active=True)
    owner = User(username="owner4026", password_hash=get_password_hash(PASSWORD), is_active=True)
    editor = User(username="editor4026", password_hash=get_password_hash(PASSWORD), is_active=True, groups=[group])
    db_session.add_all([admin, owner, editor])
    await db_session.flush()
    lab = CostCenter(name="Lab", is_active=True, is_private=False)
    other = CostCenter(name="Other", is_active=True, is_private=False)
    editor_private = CostCenter(name="editor4026", is_active=True, is_private=True, owner_user_id=editor.id)
    owner_private = CostCenter(name="owner4026", is_active=True, is_private=True, owner_user_id=owner.id)
    db_session.add_all([lab, other, editor_private, owner_private])
    await db_session.flush()
    db_session.add(CostCenterMember(cost_center_id=lab.id, user_id=owner.id, can_print=True))
    printer = Printer(
        name="P4026",
        ip_address="192.168.40.26",
        serial_number=f"S4026{uuid4().hex[:10].upper()}",
        access_code="12345678",
        model="X1C",
    )
    archive = PrintArchive(
        filename="widget.gcode.3mf",
        print_name="widget",
        file_path=f"/tmp/q4026_{uuid4().hex}.3mf",  # nosec B108 -- a stored path, never opened
        file_size=1,
        content_hash=uuid4().hex,
        status="completed",
        cost=1.25,
        filament_used_grams=50.0,
    )
    db_session.add_all([printer, archive])
    await db_session.flush()

    def job(center: CostCenter) -> PrintQueueItem:
        return PrintQueueItem(
            printer_id=printer.id,
            archive_id=archive.id,
            status="pending",
            cost_center_id=center.id,
            estimated_cost=1.25,
            created_by_id=owner.id,
        )

    item = job(lab)
    other_item = job(other)
    db_session.add_all([item, other_item])
    await db_session.commit()
    await _set(db_session, "billing_enabled", "true")
    return {
        "admin": admin,
        "editor": editor,
        "item": item,
        "other_item": other_item,
        "lab": lab,
        "other": other,
        "editor_private": editor_private,
        "owner_private": owner_private,
    }


class TestTheSingleEdit:
    async def test_an_edit_without_a_cost_center_keeps_it(self, async_client: AsyncClient, test_engine, world):
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(f"/api/v1/queue/{world['item'].id}", json={"label": "rush"}, headers=editor)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["cost_center_id"], body["cost_center_name"]) == (world["lab"].id, "Lab")
        stored = await _stored(test_engine, world["item"].id)
        assert (stored.label, stored.cost_center_id) == ("rush", world["lab"].id)

    async def test_a_non_member_may_send_the_center_it_is_on(self, async_client: AsyncClient, test_engine, world):
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}",
            json={"label": "rush", "cost_center_id": world["lab"].id},
            headers=editor,
        )

        assert response.status_code == 200, response.text
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["lab"].id

    async def test_the_budget_of_the_center_it_stays_on_still_counts(
        self, async_client: AsyncClient, db_session, test_engine, world
    ):
        lab = await db_session.get(CostCenter, world["lab"].id)
        lab.total_budget = 0.01
        await db_session.commit()
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(f"/api/v1/queue/{world['item'].id}", json={"label": "rush"}, headers=editor)

        assert response.status_code == 400, response.text
        assert "budget" in response.json()["detail"]
        assert (await _stored(test_engine, world["item"].id)).label is None

    async def test_moving_it_to_a_center_the_editor_may_not_use_is_refused(
        self, async_client: AsyncClient, test_engine, world
    ):
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}", json={"cost_center_id": world["other"].id}, headers=editor
        )

        assert response.status_code == 403, response.text
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["lab"].id

    async def test_the_editors_own_job_may_move_to_their_own_center(
        self, async_client: AsyncClient, db_session, test_engine, world
    ):
        item = await db_session.get(PrintQueueItem, world["item"].id)
        item.created_by_id = world["editor"].id
        await db_session.commit()
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}",
            json={"cost_center_id": world["editor_private"].id},
            headers=editor,
        )

        assert response.status_code == 200, response.text
        assert response.json()["cost_center_name"] == "editor4026"
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["editor_private"].id

    async def test_someone_elses_job_may_not_move_to_the_editors_own_center(
        self, async_client: AsyncClient, test_engine, world
    ):
        """The editor may use it, the job's creator may not, and dispatch
        checks the creator."""
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}",
            json={"cost_center_id": world["editor_private"].id},
            headers=editor,
        )

        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "owner4026 created this job and can't print on that cost center"
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["lab"].id

    async def test_an_admin_may_move_it_to_a_center_its_creator_may_use(
        self, async_client: AsyncClient, test_engine, world
    ):
        admin = await _login(async_client, "admin4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}",
            json={"cost_center_id": world["owner_private"].id},
            headers=admin,
        )

        assert response.status_code == 200, response.text
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["owner_private"].id

    @pytest.mark.parametrize("center", ["other", "editor_private"])
    async def test_an_admin_may_not_move_it_to_a_center_its_creator_may_not_use(
        self, async_client: AsyncClient, test_engine, world, center
    ):
        """Dispatch would refuse it later, so the edit refuses it now."""
        admin = await _login(async_client, "admin4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}", json={"cost_center_id": world[center].id}, headers=admin
        )

        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "owner4026 created this job and can't print on that cost center"
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["lab"].id

    async def test_an_admin_may_move_a_job_with_no_creator_anywhere(
        self, async_client: AsyncClient, db_session, test_engine, world
    ):
        item = await db_session.get(PrintQueueItem, world["item"].id)
        item.created_by_id = None
        await db_session.commit()
        admin = await _login(async_client, "admin4026")

        response = await async_client.patch(
            f"/api/v1/queue/{world['item'].id}", json={"cost_center_id": world["other"].id}, headers=admin
        )

        assert response.status_code == 200, response.text
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["other"].id


class TestTheBulkEdit:
    async def test_items_already_on_the_center_are_edited(self, async_client: AsyncClient, test_engine, world):
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(
            "/api/v1/queue/bulk",
            json={"item_ids": [world["item"].id], "cost_center_id": world["lab"].id, "label": "rush"},
            headers=editor,
        )

        assert response.status_code == 200, response.text
        assert response.json()["updated_count"] == 1
        stored = await _stored(test_engine, world["item"].id)
        assert (stored.label, stored.cost_center_id) == ("rush", world["lab"].id)

    async def test_moving_items_to_a_center_the_editor_may_not_use_is_refused(
        self, async_client: AsyncClient, test_engine, world
    ):
        editor = await _login(async_client, "editor4026")

        response = await async_client.patch(
            "/api/v1/queue/bulk",
            json={"item_ids": [world["other_item"].id], "cost_center_id": world["lab"].id},
            headers=editor,
        )

        assert response.status_code == 403, response.text
        assert (await _stored(test_engine, world["other_item"].id)).cost_center_id == world["other"].id

    async def test_an_admin_may_not_move_items_to_a_center_a_creator_may_not_use(
        self, async_client: AsyncClient, db_session, test_engine, world
    ):
        """One item its creator may not bill refuses the whole edit, as the
        editor's own 403 does: nothing is moved."""
        other_item = await db_session.get(PrintQueueItem, world["other_item"].id)
        other_item.created_by_id = world["admin"].id
        await db_session.commit()
        admin = await _login(async_client, "admin4026")

        response = await async_client.patch(
            "/api/v1/queue/bulk",
            json={"item_ids": [world["other_item"].id, world["item"].id], "cost_center_id": world["editor_private"].id},
            headers=admin,
        )

        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "owner4026 created this job and can't print on that cost center"
        assert (await _stored(test_engine, world["item"].id)).cost_center_id == world["lab"].id
        assert (await _stored(test_engine, world["other_item"].id)).cost_center_id == world["other"].id

    async def test_an_admin_may_move_items_to_a_center_their_creators_may_use(
        self, async_client: AsyncClient, test_engine, world
    ):
        admin = await _login(async_client, "admin4026")

        response = await async_client.patch(
            "/api/v1/queue/bulk",
            json={"item_ids": [world["item"].id, world["other_item"].id], "cost_center_id": world["owner_private"].id},
            headers=admin,
        )

        assert response.status_code == 200, response.text
        assert response.json()["updated_count"] == 2
        for key in ("item", "other_item"):
            assert (await _stored(test_engine, world[key].id)).cost_center_id == world["owner_private"].id
