import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import create_access_token, get_password_hash
from backend.app.models.business_profile import BusinessProfile
from backend.app.models.calculation import Calculation, CalculationRevision, CalculationVariant
from backend.app.models.customer import Customer
from backend.app.models.group import Group
from backend.app.models.number_sequence import NumberSequence
from backend.app.models.procurement import WarehouseShoppingListDemand
from backend.app.models.settings import Settings
from backend.app.models.small_part import SmallPart, SmallPartLedgerEntry, SmallPartUnit
from backend.app.models.spool import Spool
from backend.app.models.user import User

SHOPPING_LIST = "/api/v1/warehouse-shopping-list"
HANDOFF = f"{SHOPPING_LIST}/handoff"
PURCHASE_ORDERS = "/api/v1/warehouse-purchase-orders"


@pytest.fixture
async def demand_resources(db_session: AsyncSession):
    """A sent offer whose snapshot requires 12 units of a small part and 120 g PETG."""
    profile = BusinessProfile(
        name="Commerce",
        legal_name="Commerce GmbH",
        country_code="DE",
        default_currency="EUR",
        default_tax_rate=Decimal("7.00"),
    )
    db_session.add(profile)
    await db_session.flush()
    db_session.add_all(
        [
            NumberSequence(
                business_profile_id=profile.id,
                key="offer",
                prefix="ANG",
                pattern="{PREFIX}-{YYYY}-{#####}",
                reset_policy="yearly",
            ),
            NumberSequence(
                business_profile_id=profile.id,
                key="order",
                prefix="AUF",
                pattern="{PREFIX}-{YYYY}-{#####}",
                reset_policy="yearly",
            ),
        ]
    )
    db_session.add_all(
        [
            SmallPartUnit(code="C62", label="Stück", decimal_places=0),
            SmallPart(sku="M3", name="M3 screw", unit_code="C62", minimum_stock=Decimal("0")),
        ]
    )
    await db_session.flush()
    part = await db_session.scalar(select(SmallPart).where(SmallPart.sku == "M3"))
    assert part is not None
    db_session.add(
        SmallPartLedgerEntry(
            small_part_id=part.id,
            entry_kind="opening",
            physical_delta=Decimal("10"),
            reserved_delta=Decimal("0"),
            reason="Opening",
            idempotency_key="demand-opening",
        )
    )
    db_session.add(Spool(material="PETG", label_weight=500, weight_used=100))
    customer = Customer(kind="company", display_name="Demand customer")
    db_session.add(customer)
    await db_session.flush()
    calculation = Calculation(
        business_profile_id=profile.id, customer_id=customer.id, title="Mounting set", status="approved"
    )
    calculation.variants.append(CalculationVariant(name="Standard", is_preferred=True, sort_order=0))
    db_session.add(calculation)
    await db_session.flush()
    revision = CalculationRevision(
        calculation_id=calculation.id,
        revision_number=1,
        snapshot={
            "calculation": {
                "id": calculation.id,
                "title": calculation.title,
                "business_profile_id": profile.id,
                "customer_id": customer.id,
                "currency": "EUR",
            },
            "variants": [
                {
                    "name": "Standard",
                    "sort_order": 0,
                    "is_preferred": True,
                    "plates": [
                        {
                            "project_plate_id": 1,
                            "stable_key": "plate-one",
                            "plate_name": "Plate 1",
                            "good_parts": 2,
                            "parts_per_print": 2,
                            "scrap_prints": 0,
                            "material_code": "PETG",
                            "grams_per_print": "120",
                        }
                    ],
                    "small_parts": [
                        {"small_part_id": part.id, "quantity": "12", "unit_code": "C62", "description": "M3 screw"}
                    ],
                }
            ],
        },
        production_cost=Decimal("15"),
        selling_price=Decimal("25"),
        currency="EUR",
    )
    db_session.add(revision)
    await db_session.commit()
    return revision, part


def _q(value: str) -> Decimal:
    return Decimal(value)


async def _create_sent_offer(async_client, revision) -> dict:
    created = await async_client.post("/api/v1/offers", json={"calculation_revision_id": revision.id})
    assert created.status_code == 201, created.text
    offer = created.json()
    offer_id = offer["id"]
    sent = await async_client.post(f"/api/v1/offers/{offer_id}/send", json={"expected_version": 1})
    assert sent.status_code == 200, sent.text
    offer["version"] = sent.json()["version"]
    return offer


async def _reduce_stock(db_session: AsyncSession, part, physical: Decimal, reserved: Decimal, key: str) -> None:
    db_session.add(
        SmallPartLedgerEntry(
            small_part_id=part.id,
            entry_kind="issue",
            physical_delta=-physical,
            reserved_delta=-reserved,
            reason="Consumed elsewhere",
            idempotency_key=key,
        )
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_offer_material_demand_distinguishes_coverage_and_shortage(async_client, demand_resources):
    revision, part = demand_resources
    offer = await _create_sent_offer(async_client, revision)

    report = await async_client.get(f"/api/v1/offers/{offer['id']}/material-demand")
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["origin"] == "offer"
    assert body["origin_id"] == offer["id"]
    assert body["origin_number"] == offer["number"]
    lines = {line["source_key"]: line for line in body["lines"]}
    filament = lines["plate:plate-one"]
    assert (
        _q(filament["required_quantity"]),
        _q(filament["covered_quantity"]),
        _q(filament["shortage_quantity"]),
    ) == (Decimal("120"), Decimal("120"), Decimal("0"))
    assert filament["transferable"] is False
    small_part = lines[f"small-part:{part.id}:0"]
    assert (
        _q(small_part["required_quantity"]),
        _q(small_part["covered_quantity"]),
        _q(small_part["shortage_quantity"]),
    ) == (Decimal("12"), Decimal("10"), Decimal("2"))
    assert small_part["transferable"] is True
    assert small_part["small_part_id"] == part.id


@pytest.mark.asyncio
@pytest.mark.parametrize("test_engine", ["file"], indirect=True)
async def test_offer_handoff_is_idempotent_and_tracks_quantity_changes(async_client, db_session, demand_resources):
    revision, part = demand_resources
    offer = await _create_sent_offer(async_client, revision)

    payload = {"origin": "offer", "origin_id": offer["id"]}
    first, concurrent = await asyncio.gather(
        async_client.post(HANDOFF, json=payload),
        async_client.post(HANDOFF, json=payload),
    )
    assert first.status_code == 200, first.text
    assert concurrent.status_code == 200, concurrent.text
    assert concurrent.json() == first.json()
    first_body = first.json()
    assert len(first_body["items"]) == 1
    item = first_body["items"][0]
    assert _q(item["quantity"]) == Decimal("2")
    assert item["resource_id"] == part.id
    assert len(item["demands"]) == 1
    demand = item["demands"][0]
    assert demand["origin"] == "offer"
    assert demand["origin_number"] == offer["number"]
    assert demand["source_key"] == f"small-part:{part.id}:0"
    assert (
        _q(demand["required_quantity"]),
        _q(demand["covered_quantity"]),
        _q(demand["shortage_quantity"]),
    ) == (Decimal("12"), Decimal("10"), Decimal("2"))
    assert _q(demand["transferred_quantity"]) == Decimal("2")
    assert first_body["demands"] == [demand]
    assert [line["source_key"] for line in first_body["skipped"]] == ["plate:plate-one"]

    repeat = await async_client.post(HANDOFF, json={"origin": "offer", "origin_id": offer["id"]})
    assert repeat.status_code == 200, repeat.text
    assert _q(repeat.json()["items"][0]["quantity"]) == Decimal("2")
    assert await db_session.scalar(select(func.count()).select_from(WarehouseShoppingListDemand)) == 1

    await _reduce_stock(db_session, part, Decimal("3"), Decimal("0"), "demand-consumed-3")
    grown = await async_client.post(HANDOFF, json={"origin": "offer", "origin_id": offer["id"]})
    assert grown.status_code == 200, grown.text
    grown_demand = grown.json()["items"][0]["demands"][0]
    assert _q(grown.json()["items"][0]["quantity"]) == Decimal("5")
    assert _q(grown_demand["shortage_quantity"]) == Decimal("5")
    assert _q(grown_demand["transferred_quantity"]) == Decimal("5")
    assert await db_session.scalar(select(func.count()).select_from(WarehouseShoppingListDemand)) == 1

    listed = await async_client.get(SHOPPING_LIST)
    assert listed.json() == grown.json()["items"]

    db_session.add(
        SmallPartLedgerEntry(
            small_part_id=part.id,
            entry_kind="receipt",
            physical_delta=Decimal("3"),
            reserved_delta=Decimal("0"),
            reason="Top up",
            idempotency_key="demand-top-up-3",
        )
    )
    await db_session.commit()
    reduced = await async_client.post(HANDOFF, json=payload)
    assert reduced.status_code == 200, reduced.text
    assert _q(reduced.json()["demands"][0]["shortage_quantity"]) == Decimal("2")

    await _reduce_stock(db_session, part, Decimal("3"), Decimal("0"), "demand-consumed-again-3")
    restored = await async_client.post(HANDOFF, json=payload)
    assert restored.status_code == 200, restored.text
    assert _q(restored.json()["demands"][0]["shortage_quantity"]) == Decimal("5")
    assert _q(restored.json()["items"][0]["quantity"]) == Decimal("5")


@pytest.mark.asyncio
async def test_handoff_without_purchasable_shortage_conflicts(async_client, demand_resources):
    revision, part = demand_resources
    offer = await _create_sent_offer(async_client, revision)

    fully_covered = await async_client.post(
        HANDOFF,
        json={"origin": "offer", "origin_id": offer["id"], "source_keys": ["plate:plate-one"]},
    )
    assert fully_covered.status_code == 409
    assert fully_covered.json()["detail"]["code"] == "no_purchasable_shortage"
    assert (await async_client.get(SHOPPING_LIST)).json() == []

    missing = await async_client.post(HANDOFF, json={"origin": "offer", "origin_id": 999})
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_order_demand_handoff_keeps_origin_through_purchase_order_and_receipts(
    async_client, db_session, demand_resources
):
    revision, part = demand_resources
    db_session.add(
        SmallPartLedgerEntry(
            small_part_id=part.id,
            entry_kind="receipt",
            physical_delta=Decimal("5"),
            reserved_delta=Decimal("0"),
            reason="Top up",
            idempotency_key="demand-top-up",
        )
    )
    await db_session.commit()
    offer = await _create_sent_offer(async_client, revision)
    accepted = await async_client.post(
        f"/api/v1/offers/{offer['id']}/accept",
        json={"expected_version": offer["version"], "idempotency_key": "accept-demand-order-1"},
    )
    assert accepted.status_code == 200, accepted.text
    order = accepted.json()["order"]

    covered = await async_client.get(f"/api/v1/orders/{order['id']}/material-demand")
    assert covered.status_code == 200, covered.text
    covered_lines = {line["source_key"]: line for line in covered.json()["lines"]}
    assert _q(covered_lines[f"small-part:{part.id}:0"]["shortage_quantity"]) == Decimal("0")
    assert covered_lines[f"small-part:{part.id}:0"]["transferable"] is False
    assert covered.json()["origin_number"] == order["number"]

    # Consume the reserved pool and most of the physical stock elsewhere while
    # keeping the ledger invariant (reserved <= physical) intact.
    await _reduce_stock(db_session, part, Decimal("14"), Decimal("12"), "order-consumed-14")
    short = await async_client.get(f"/api/v1/orders/{order['id']}/material-demand")
    short_line = {line["source_key"]: line for line in short.json()["lines"]}[f"small-part:{part.id}:0"]
    assert (
        _q(short_line["required_quantity"]),
        _q(short_line["covered_quantity"]),
        _q(short_line["shortage_quantity"]),
    ) == (Decimal("12"), Decimal("1"), Decimal("11"))
    assert short_line["transferable"] is True

    handoff = await async_client.post(HANDOFF, json={"origin": "order", "origin_id": order["id"]})
    assert handoff.status_code == 200, handoff.text
    item = handoff.json()["items"][0]
    assert _q(item["quantity"]) == Decimal("11")
    assert item["demands"][0]["origin"] == "order"
    assert item["demands"][0]["origin_number"] == order["number"]

    draft = await async_client.post(f"{SHOPPING_LIST}/{item['id']}/purchase-order")
    assert draft.status_code == 201, draft.text
    purchase_order = draft.json()
    assert purchase_order["origin_label"] == f"order:{order['number']}"
    assert _q(purchase_order["quantity"]) == Decimal("11")

    receipts = f"{PURCHASE_ORDERS}/{purchase_order['id']}/receipts"
    partial = await async_client.post(receipts, json={"quantity": "4", "idempotency_key": "demand-receipt-partial"})
    assert partial.status_code == 201, partial.text
    assert partial.json()["order"]["shopping_item_id"] == item["id"]
    assert _q((await async_client.get(SHOPPING_LIST)).json()[0]["quantity"]) == Decimal("11")

    payload = {"origin": "order", "origin_id": order["id"]}
    repeat = await async_client.post(HANDOFF, json=payload)
    assert repeat.status_code == 200, repeat.text
    assert _q(repeat.json()["items"][0]["quantity"]) == Decimal("11")
    assert _q(repeat.json()["demands"][0]["shortage_quantity"]) == Decimal("7")

    await _reduce_stock(db_session, part, Decimal("1"), Decimal("0"), "order-consumed-after-partial")
    extra = await async_client.post(HANDOFF, json=payload)
    assert extra.status_code == 200, extra.text
    assert _q(extra.json()["items"][0]["quantity"]) == Decimal("12")
    assert _q(extra.json()["demands"][0]["shortage_quantity"]) == Decimal("8")

    final = await async_client.post(receipts, json={"quantity": "7", "idempotency_key": "demand-receipt-final"})
    assert final.status_code == 201, final.text
    assert final.json()["order"]["shopping_item_id"] is None
    assert final.json()["order"]["origin_label"] == f"order:{order['number']}"

    remainder = (await async_client.get(SHOPPING_LIST)).json()
    assert len(remainder) == 1
    assert _q(remainder[0]["quantity"]) == Decimal("1")
    assert remainder[0]["demands"][0]["origin_number"] == order["number"]
    retry = await async_client.post(receipts, json={"quantity": "7", "idempotency_key": "demand-receipt-final"})
    assert retry.status_code == 201, retry.text
    assert (await async_client.get(SHOPPING_LIST)).json() == remainder

    next_draft = await async_client.post(f"{SHOPPING_LIST}/{item['id']}/purchase-order")
    assert next_draft.status_code == 201, next_draft.text
    assert _q(next_draft.json()["quantity"]) == Decimal("1")
    assert next_draft.json()["origin_label"] == f"order:{order['number']}"

    history = await async_client.get(f"{PURCHASE_ORDERS}/{purchase_order['id']}/receipts")
    assert history.status_code == 200
    assert [Decimal(row["quantity"]) for row in history.json()] == [Decimal("4"), Decimal("7")]
    retained = [row for row in (await async_client.get(PURCHASE_ORDERS)).json() if row["id"] == purchase_order["id"]]
    assert retained == [final.json()["order"]]


@pytest.mark.asyncio
async def test_handoff_route_enforces_inventory_update_permission(async_client, db_session, demand_resources):
    revision, part = demand_resources
    offer = await _create_sent_offer(async_client, revision)
    db_session.add(Settings(key="auth_enabled", value="true"))
    for role, permissions in {
        "read": ["inventory:read", "commercial_documents:read"],
        "warehouse_only": ["inventory:update"],
        "update": ["inventory:update", "commercial_documents:read"],
    }.items():
        user = User(username=f"handoff_{role}", password_hash=get_password_hash("password"), is_active=True)
        user.groups.append(Group(name=f"Handoff {role}", permissions=permissions))
        db_session.add(user)
    await db_session.commit()

    def auth(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    reader = auth(create_access_token({"sub": "handoff_read"}))
    warehouse_only = auth(create_access_token({"sub": "handoff_warehouse_only"}))
    updater = auth(create_access_token({"sub": "handoff_update"}))
    payload = {"origin": "offer", "origin_id": offer["id"]}
    assert (await async_client.post(HANDOFF, json=payload)).status_code == 401
    assert (await async_client.post(HANDOFF, json=payload, headers=reader)).status_code == 403
    assert (await async_client.post(HANDOFF, json=payload, headers=warehouse_only)).status_code == 403
    assert (await async_client.post(HANDOFF, json=payload, headers=updater)).status_code == 200
