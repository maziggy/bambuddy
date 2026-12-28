from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from sqlalchemy import false, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.commerce import CustomerOrder, Offer
from backend.app.models.procurement import (
    PURCHASE_ORDER_REFERENCE,
    WarehousePurchaseOrder,
    WarehouseShoppingListDemand,
    WarehouseShoppingListItem,
)
from backend.app.models.small_part import SmallPart, SmallPartLedgerEntry, SmallPartUnit
from backend.app.schemas.procurement import (
    MaterialDemandLineRead,
    MaterialDemandRead,
    ShoppingListDemandRead,
    ShoppingListHandoffCreate,
    ShoppingListHandoffResult,
    WarehouseShoppingItemRead,
)
from backend.app.services import small_parts
from backend.app.services.stock_availability import check_availability, requirements_from_snapshot
from backend.app.services.warehouse_articles import MAX_QUANTITY, WarehouseError

DemandOrigin = Literal["offer", "order"]

ORIGIN_LABEL_SEPARATOR = "|"


@dataclass(frozen=True)
class DemandLine:
    source_key: str
    description: str | None
    resource_kind: Literal["filament", "small_part"]
    small_part_id: int | None
    unit_code: str
    required: Decimal
    covered: Decimal
    shortage: Decimal
    transferable: bool = False


def _zero(value: Decimal) -> Decimal:
    return max(Decimal("0"), value)


async def offer_demand(session: AsyncSession, offer: Offer) -> list[DemandLine]:
    requirements = requirements_from_snapshot(offer.snapshot, offer.preferred_variant_sort_order)
    report = await check_availability(session, requirements)
    lines: list[DemandLine] = []
    for line in report.lines:
        required = line.requirement.quantity
        transferable = False
        part_id = line.requirement.small_part_id
        if line.requirement.resource_kind == "small_part" and part_id is not None and line.status != "unmapped":
            part = await session.get(SmallPart, part_id)
            transferable = part is not None and part.is_active and line.shortage > 0
        lines.append(
            DemandLine(
                source_key=line.requirement.source_key,
                description=line.requirement.description,
                resource_kind=line.requirement.resource_kind,
                small_part_id=part_id,
                unit_code=line.requirement.unit_code,
                required=required,
                covered=_zero(required - line.shortage),
                shortage=_zero(line.shortage),
                transferable=transferable,
            )
        )
    return lines


async def order_demand(session: AsyncSession, order: CustomerOrder) -> list[DemandLine]:
    lines: list[DemandLine] = []
    active = sorted(
        (reservation for reservation in order.reservations if reservation.status == "active"),
        key=lambda reservation: reservation.id,
    )
    own_open = defaultdict[int, Decimal](Decimal)
    for reservation in active:
        for allocation in reservation.allocations:
            if allocation.small_part_id is not None:
                own_open[allocation.small_part_id] += allocation.allocated_quantity - allocation.consumed_quantity
    remaining_stock: dict[int, Decimal] = {}
    for reservation in active:
        consumed = sum((allocation.consumed_quantity for allocation in reservation.allocations), Decimal("0"))
        required = _zero(reservation.requested_quantity - consumed)
        if reservation.resource_kind != "small_part":
            lines.append(
                DemandLine(
                    source_key=reservation.source_key,
                    description=reservation.material_code,
                    resource_kind="filament",
                    small_part_id=None,
                    unit_code=reservation.unit_code,
                    required=required,
                    covered=required,
                    shortage=Decimal("0"),
                    transferable=False,
                )
            )
            continue
        part_id = next(
            (allocation.small_part_id for allocation in reservation.allocations if allocation.small_part_id),
            None,
        )
        part = await session.get(SmallPart, part_id) if part_id is not None else None
        if part is None or not part.is_active:
            lines.append(
                DemandLine(
                    source_key=reservation.source_key,
                    description=part.name if part is not None else None,
                    resource_kind="small_part",
                    small_part_id=part_id,
                    unit_code=reservation.unit_code,
                    required=required,
                    covered=Decimal("0"),
                    shortage=required,
                    transferable=False,
                )
            )
            continue
        if part.id not in remaining_stock:
            balance = await small_parts.get_balance(session, part.id)
            remaining_stock[part.id] = _zero(balance.physical - _zero(balance.reserved - own_open[part.id]))
        covered = min(required, remaining_stock[part.id])
        remaining_stock[part.id] -= covered
        shortage = _zero(required - covered)
        lines.append(
            DemandLine(
                source_key=reservation.source_key,
                description=part.name,
                resource_kind="small_part",
                small_part_id=part.id,
                unit_code=reservation.unit_code,
                required=required,
                covered=covered,
                shortage=shortage,
                transferable=shortage > 0,
            )
        )
    return lines


async def demand_report(session: AsyncSession, *, origin: DemandOrigin, origin_id: int) -> MaterialDemandRead:
    if origin == "offer":
        offer = await session.get(Offer, origin_id)
        if offer is None:
            raise WarehouseError("not_found", "Offer not found", 404)
        try:
            lines = await offer_demand(session, offer)
        except ValueError as exc:
            raise WarehouseError("invalid_snapshot", str(exc), 409) from exc
        return MaterialDemandRead(
            origin="offer",
            origin_id=offer.id,
            origin_number=offer.number,
            checked_at=datetime.now(timezone.utc),
            lines=[_demand_line_read(line) for line in lines],
        )
    order = await session.get(CustomerOrder, origin_id)
    if order is None:
        raise WarehouseError("not_found", "Order not found", 404)
    lines = await order_demand(session, order)
    return MaterialDemandRead(
        origin="order",
        origin_id=order.id,
        origin_number=order.number,
        checked_at=datetime.now(timezone.utc),
        lines=[_demand_line_read(line) for line in lines],
    )


def _demand_line_read(line: DemandLine) -> MaterialDemandLineRead:
    return MaterialDemandLineRead(
        source_key=line.source_key,
        description=line.description,
        resource_kind=line.resource_kind,
        small_part_id=line.small_part_id,
        unit_code=line.unit_code,
        required_quantity=line.required,
        covered_quantity=line.covered,
        shortage_quantity=line.shortage,
        transferable=line.transferable,
    )


def _origin_filter(data: ShoppingListHandoffCreate):
    if data.origin == "offer":
        return WarehouseShoppingListDemand.offer_id == data.origin_id
    return WarehouseShoppingListDemand.order_id == data.origin_id


async def _received_by_demand(session: AsyncSession, item_id: int) -> dict[int, Decimal]:
    # Apply the partial receipts to demand already included in the draft, in handoff order.
    received = await session.scalar(
        select(func.sum(SmallPartLedgerEntry.physical_delta))
        .join(WarehousePurchaseOrder, WarehousePurchaseOrder.id == SmallPartLedgerEntry.reference_id)
        .where(
            WarehousePurchaseOrder.shopping_item_id == item_id,
            SmallPartLedgerEntry.reference_type == PURCHASE_ORDER_REFERENCE,
            SmallPartLedgerEntry.entry_kind == "receipt",
        )
    )
    if not received:
        return {}
    demand = WarehouseShoppingListDemand
    ordered = await session.scalars(
        select(demand).where(demand.shopping_list_item_id == item_id, demand.ordered_quantity > 0).order_by(demand.id)
    )
    received_by_demand: dict[int, Decimal] = {}
    for row in ordered:
        amount = min(received, row.ordered_quantity)
        received_by_demand[row.id] = amount
        received -= amount
    return received_by_demand


async def handoff(session: AsyncSession, data: ShoppingListHandoffCreate) -> ShoppingListHandoffResult:
    # Take the shopping-list write lock before reading availability. The handoff can
    # add absent keys, so a lock on existing rows alone cannot serialize these writes.
    if session.get_bind().dialect.name == "sqlite":
        item_model = WarehouseShoppingListItem
        await session.execute(update(item_model).where(false()).values(id=item_model.id))
    else:
        await session.execute(text("LOCK TABLE warehouse_shopping_list_items IN SHARE ROW EXCLUSIVE MODE"))

    if data.origin == "offer":
        offer = await session.get(Offer, data.origin_id)
        if offer is None:
            raise WarehouseError("not_found", "Offer not found", 404)
        try:
            lines = await offer_demand(session, offer)
        except ValueError as exc:
            raise WarehouseError("invalid_snapshot", str(exc), 409) from exc
        origin_number = offer.number
        origin_offer_id: int | None = offer.id
        origin_order_id: int | None = None
    else:
        order = await session.get(CustomerOrder, data.origin_id)
        if order is None:
            raise WarehouseError("not_found", "Order not found", 404)
        lines = await order_demand(session, order)
        origin_number = order.number
        origin_offer_id = None
        origin_order_id = order.id

    short = [line for line in lines if line.transferable and line.shortage > 0]
    if data.source_keys is None:
        chosen = short
    else:
        wanted = set(data.source_keys)
        chosen = [line for line in short if line.source_key in wanted]
    if not chosen:
        raise WarehouseError("no_purchasable_shortage", "No purchasable shortage matches the handoff", 409)

    items: dict[int, WarehouseShoppingListItem] = {}
    demand_reads: list[ShoppingListDemandRead] = []
    received_by_item: dict[int, dict[int, Decimal]] = {}
    for line in chosen:
        part = await session.get(SmallPart, line.small_part_id)
        if part is None or not part.is_active:
            raise WarehouseError("not_found", "Active material not found", 404)
        unit = await session.get(SmallPartUnit, part.unit_code)
        if unit is None:
            raise WarehouseError("stock_unit_missing", "Stock unit not found")
        item = await session.scalar(
            select(WarehouseShoppingListItem).where(WarehouseShoppingListItem.small_part_id == part.id)
        )
        demand = await session.scalar(
            select(WarehouseShoppingListDemand).where(
                _origin_filter(data), WarehouseShoppingListDemand.source_key == line.source_key
            )
        )
        pending = Decimal("0")
        if demand is not None:
            item_id = demand.shopping_list_item_id
            if item_id not in received_by_item:
                received_by_item[item_id] = await _received_by_demand(session, item_id)
            pending = demand.transferred_quantity - received_by_item[item_id].get(demand.id, Decimal("0"))
        delta = _zero(line.shortage - pending)
        new_quantity = delta if item is None else item.quantity + delta
        if new_quantity <= 0 or new_quantity > MAX_QUANTITY:
            raise WarehouseError("quantity_exceeded", "Shopping list quantity exceeds the maximum")
        if item is None:
            item = WarehouseShoppingListItem(
                small_part_id=part.id,
                sku=part.sku,
                name=part.name,
                quantity=new_quantity,
                unit_code=unit.code,
                unit_label=unit.label,
            )
            session.add(item)
            await session.flush()
        else:
            item.quantity = new_quantity
        if demand is None:
            demand = WarehouseShoppingListDemand(
                shopping_list_item_id=item.id,
                small_part_id=part.id,
                offer_id=origin_offer_id,
                order_id=origin_order_id,
                source_key=line.source_key,
                required_quantity=line.required,
                covered_quantity=line.covered,
                shortage_quantity=line.shortage,
                transferred_quantity=delta,
            )
            session.add(demand)
        else:
            demand.required_quantity = line.required
            demand.covered_quantity = line.covered
            demand.shortage_quantity = line.shortage
            demand.transferred_quantity = demand.transferred_quantity + delta
        await session.flush()
        await session.refresh(item)
        await session.refresh(demand)
        items[item.id] = item
        demand_reads.append(
            ShoppingListDemandRead(
                id=demand.id,
                origin=data.origin,
                origin_id=data.origin_id,
                origin_number=origin_number,
                source_key=demand.source_key,
                required_quantity=demand.required_quantity,
                covered_quantity=demand.covered_quantity,
                shortage_quantity=demand.shortage_quantity,
                transferred_quantity=demand.transferred_quantity,
            )
        )

    skipped = [_demand_line_read(line) for line in lines if line not in chosen]
    return ShoppingListHandoffResult(
        items=[await read_item(session, item) for item in items.values()],
        demands=demand_reads,
        skipped=skipped,
    )


async def _demand_rows(session: AsyncSession, item_id: int):
    return list(
        await session.execute(
            select(WarehouseShoppingListDemand, Offer.number, CustomerOrder.number)
            .outerjoin(Offer, Offer.id == WarehouseShoppingListDemand.offer_id)
            .outerjoin(CustomerOrder, CustomerOrder.id == WarehouseShoppingListDemand.order_id)
            .where(WarehouseShoppingListDemand.shopping_list_item_id == item_id)
            .order_by(WarehouseShoppingListDemand.id)
        )
    )


async def demand_reads(session: AsyncSession, item_id: int) -> list[ShoppingListDemandRead]:
    rows = await _demand_rows(session, item_id)
    return [
        ShoppingListDemandRead(
            id=demand.id,
            origin="offer" if demand.offer_id is not None else "order",
            origin_id=demand.offer_id if demand.offer_id is not None else demand.order_id,
            origin_number=offer_number or order_number or "",
            source_key=demand.source_key,
            required_quantity=demand.required_quantity,
            covered_quantity=demand.covered_quantity,
            shortage_quantity=demand.shortage_quantity,
            transferred_quantity=demand.transferred_quantity,
        )
        for demand, offer_number, order_number in rows
    ]


async def origin_label(session: AsyncSession, item_id: int) -> str | None:
    """Language-neutral provenance for a purchase order, e.g. ``offer:ANG-2026-0001``."""
    rows = await _demand_rows(session, item_id)
    labels = dict.fromkeys(
        f"{'offer' if demand.offer_id is not None else 'order'}:{offer_number or order_number}"
        for demand, offer_number, order_number in rows
    )
    return ORIGIN_LABEL_SEPARATOR.join(labels) or None


async def read_item(session: AsyncSession, item: WarehouseShoppingListItem) -> WarehouseShoppingItemRead:
    assert item.small_part_id is not None
    return WarehouseShoppingItemRead(
        id=item.id,
        resource_kind="material",
        resource_id=item.small_part_id,
        sku=item.sku,
        name=item.name,
        quantity=item.quantity,
        unit_code=item.unit_code,
        unit_label=item.unit_label,
        demands=await demand_reads(session, item.id),
    )
