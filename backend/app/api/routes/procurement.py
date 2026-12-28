from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled, require_permission_if_auth_enabled, security
from backend.app.core.database import DB_SESSION
from backend.app.core.permissions import Permission
from backend.app.models.procurement import WarehouseShoppingListItem
from backend.app.models.user import User
from backend.app.schemas.procurement import (
    FilamentResource,
    MaterialResource,
    ProcurementOfferRead,
    ProcurementOffersReplace,
    ShoppingListHandoffCreate,
    ShoppingListHandoffResult,
    SupplierCreate,
    SupplierListResponse,
    SupplierRead,
    SupplierUpdate,
    WarehousePurchaseOrderRead,
    WarehousePurchaseOrderReceiptCreate,
    WarehousePurchaseOrderReceiptHistoryRow,
    WarehousePurchaseOrderReceiptRead,
    WarehouseShoppingItemRead,
    WarehouseShoppingResource,
)
from backend.app.services import procurement as service, warehouse_demand, warehouse_shopping_list
from backend.app.services.order_errors import ResourceInUseError
from backend.app.services.warehouse_articles import WarehouseError

router = APIRouter(tags=["procurement"])


def _conflict(message: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, detail={"code": "conflict", "message": message})


@router.get("/suppliers", response_model=SupplierListResponse)
async def list_suppliers(
    q: str = "",
    active: bool | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> SupplierListResponse:
    page = await service.list_suppliers(db, q=q, active=active, limit=limit, offset=offset)
    return SupplierListResponse(
        items=[SupplierRead.model_validate(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("/suppliers", response_model=SupplierRead, status_code=status.HTTP_201_CREATED)
async def create_supplier(
    data: SupplierCreate,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_CREATE),
) -> SupplierRead:
    try:
        supplier = await service.create_supplier(db, data)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _conflict("Supplier name is already in use") from exc
    await db.refresh(supplier)
    return SupplierRead.model_validate(supplier)


@router.get("/suppliers/{supplier_id}", response_model=SupplierRead)
async def get_supplier(
    supplier_id: int,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> SupplierRead:
    supplier = await service.get_supplier(db, supplier_id)
    if supplier is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Supplier not found")
    return SupplierRead.model_validate(supplier)


@router.patch("/suppliers/{supplier_id}", response_model=SupplierRead)
async def update_supplier(
    supplier_id: int,
    data: SupplierUpdate,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> SupplierRead:
    try:
        supplier = await service.update_supplier(db, supplier_id, data)
        if supplier is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Supplier not found")
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise _conflict("Supplier name is already in use") from exc
    await db.refresh(supplier)
    return SupplierRead.model_validate(supplier)


@router.delete("/suppliers/{supplier_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_supplier(
    supplier_id: int,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_DELETE),
) -> Response:
    try:
        deleted = await service.delete_supplier(db, supplier_id)
        if not deleted:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Supplier not found")
        await db.commit()
    except ResourceInUseError as exc:
        await db.rollback()
        raise _conflict(str(exc)) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise _conflict("Supplier is referenced by procurement offers") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _resource_from_query(
    *,
    kind: Literal["material", "filament"],
    small_part_id: int | None,
    material: str | None,
    subtype: str | None,
    brand: str | None,
    color_name: str | None,
) -> MaterialResource | FilamentResource:
    if kind == "material":
        if small_part_id is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="small_part_id is required")
        return MaterialResource(kind="material", small_part_id=small_part_id)
    if material is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="material is required")
    return FilamentResource(
        kind="filament",
        material=material,
        subtype=subtype,
        brand=brand,
        color_name=color_name,
    )


def _offer_read(result: service.ProcurementOfferResult) -> ProcurementOfferRead:
    offer = result.offer
    return ProcurementOfferRead(
        **{column.name: getattr(offer, column.name) for column in offer.__table__.columns},
        supplier=SupplierRead.model_validate(result.supplier),
    )


@router.get("/procurement-offers", response_model=list[ProcurementOfferRead])
async def list_procurement_offers(
    kind: Literal["material", "filament"],
    small_part_id: int | None = Query(default=None, gt=0),
    material: str | None = Query(default=None, min_length=1, max_length=50),
    subtype: str | None = Query(default=None, max_length=50),
    brand: str | None = Query(default=None, max_length=100),
    color_name: str | None = Query(default=None, max_length=100),
    active: bool = True,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[ProcurementOfferRead]:
    resource = _resource_from_query(
        kind=kind,
        small_part_id=small_part_id,
        material=material,
        subtype=subtype,
        brand=brand,
        color_name=color_name,
    )
    try:
        results = await service.list_offers(db, resource, active=active)
    except service.ProcurementResourceNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return [_offer_read(result) for result in results]


@router.put("/procurement-offers/resource", response_model=list[ProcurementOfferRead])
async def replace_procurement_offers(
    data: ProcurementOffersReplace,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> list[ProcurementOfferRead]:
    try:
        results = await service.replace_offers(db, data.resource, data.offers)
        await db.commit()
    except service.ProcurementResourceNotFound as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.InvalidProcurementReplacement as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "procurement_offer_conflict",
                "message": "Procurement offers conflict with current database state",
            },
        ) from exc
    return [_offer_read(result) for result in results]


@router.delete(
    "/procurement-offers/{offer_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_procurement_offer(
    offer_id: int,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_DELETE),
) -> Response:
    if not await service.deactivate_offer(db, offer_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Procurement offer not found")
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/warehouse-shopping-list", response_model=list[WarehouseShoppingItemRead])
async def list_warehouse_shopping_items(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[WarehouseShoppingItemRead]:
    items = await db.scalars(
        select(WarehouseShoppingListItem)
        .where(WarehouseShoppingListItem.small_part_id.is_not(None))
        .order_by(WarehouseShoppingListItem.id)
    )
    return [await warehouse_shopping_list.read_item(db, item) for item in items]


@router.put("/warehouse-shopping-list/{kind}/{resource_id}", response_model=WarehouseShoppingItemRead)
async def add_warehouse_shopping_item(
    kind: WarehouseShoppingResource,
    resource_id: int = Path(gt=0, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> WarehouseShoppingItemRead:
    if kind == "warehouse":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "warehouse_article_not_purchasable",
                "message": "Only materials can be added to the shopping list.",
            },
        )
    try:
        item = await warehouse_shopping_list.add_item(db, resource_id)
        result = await warehouse_shopping_list.read_item(db, item)
        await db.commit()
    except WarehouseError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc
    return result


@router.post("/warehouse-shopping-list/handoff", response_model=ShoppingListHandoffResult)
async def handoff_demand_to_shopping_list(
    payload: ShoppingListHandoffCreate,
    request: Request,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> ShoppingListHandoffResult:
    source_permission = Permission.COMMERCIAL_DOCUMENTS_READ if payload.origin == "offer" else Permission.ORDERS_READ
    await require_permission_if_auth_enabled(source_permission)(
        credentials=await security(request), x_api_key=request.headers.get("X-API-Key")
    )
    try:
        result = await warehouse_demand.handoff(db, payload)
        await db.commit()
    except WarehouseError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "handoff_conflict", "message": "The demand was handed off concurrently"},
        ) from exc
    return result


@router.get("/warehouse-purchase-orders", response_model=list[WarehousePurchaseOrderRead])
async def list_warehouse_purchase_orders(
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[WarehousePurchaseOrderRead]:
    return await warehouse_shopping_list.list_purchase_orders(db)


@router.post(
    "/warehouse-shopping-list/{item_id}/purchase-order",
    response_model=WarehousePurchaseOrderRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_warehouse_purchase_order(
    item_id: int = Path(gt=0, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> WarehousePurchaseOrderRead:
    try:
        order = await warehouse_shopping_list.create_purchase_order(db, item_id)
        result = (await warehouse_shopping_list.list_purchase_orders(db, order_id=order.id))[0]
        await db.commit()
        return result
    except WarehouseError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get(
    "/warehouse-purchase-orders/{order_id}/receipts", response_model=list[WarehousePurchaseOrderReceiptHistoryRow]
)
async def list_warehouse_purchase_order_receipts(
    order_id: int = Path(gt=0, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_READ),
) -> list[WarehousePurchaseOrderReceiptHistoryRow]:
    try:
        return await warehouse_shopping_list.list_order_receipts(db, order_id)
    except WarehouseError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post(
    "/warehouse-purchase-orders/{order_id}/receipts",
    response_model=WarehousePurchaseOrderReceiptRead,
    status_code=status.HTTP_201_CREATED,
)
async def receive_warehouse_purchase_order(
    data: WarehousePurchaseOrderReceiptCreate,
    order_id: int = Path(gt=0, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
    user: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> WarehousePurchaseOrderReceiptRead:
    try:
        result = await warehouse_shopping_list.receive_purchase_order(
            db, order_id, data, actor_id=user.id if user else None
        )
        await db.commit()
        return result
    except WarehouseError as exc:
        await db.rollback()
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.delete("/warehouse-shopping-list/{item_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def remove_warehouse_shopping_item(
    item_id: int = Path(gt=0, le=2_147_483_647),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.INVENTORY_UPDATE),
) -> Response:
    await warehouse_shopping_list.remove_items(db, [item_id])
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
