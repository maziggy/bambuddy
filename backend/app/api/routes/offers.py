from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import RequirePermissionIfAuthEnabled
from backend.app.core.database import DB_SESSION
from backend.app.core.permissions import Permission
from backend.app.models.commerce import Offer
from backend.app.models.commercial_document import CommercialDocument
from backend.app.models.user import User
from backend.app.schemas.commerce import (
    AcceptanceRead,
    OfferAccept,
    OfferCreate,
    OfferDetailRead,
    OfferListItemRead,
    OfferPageQuery,
    OfferPageRead,
    OfferQuotationRead,
    OfferRead,
    OrderRead,
    VersionedTransition,
)
from backend.app.schemas.procurement import MaterialDemandRead
from backend.app.services import offers as offer_service, warehouse_demand
from backend.app.services.document_recipients import document_recipient, resolve_recipient_names
from backend.app.services.offer_listing import list_offer_page
from backend.app.services.order_errors import OrderDomainError, ResourceNotFoundError, VersionConflictError
from backend.app.services.stock_availability import InsufficientStock
from backend.app.services.warehouse_articles import WarehouseError

router = APIRouter(prefix="/offers", tags=["offers"])


def _demand_error(error: WarehouseError) -> HTTPException:
    return HTTPException(error.status, detail={"code": error.code, "message": str(error)})


@router.get("/{offer_id}/material-demand", response_model=MaterialDemandRead)
async def get_offer_material_demand(
    offer_id: int,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_READ),
) -> MaterialDemandRead:
    try:
        return await warehouse_demand.demand_report(db, origin="offer", origin_id=offer_id)
    except WarehouseError as exc:
        raise _demand_error(exc) from exc


def _http_error(error: Exception) -> HTTPException:
    if isinstance(error, ResourceNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, detail={"code": "not_found", "message": str(error)})
    if isinstance(error, VersionConflictError):
        return HTTPException(status.HTTP_409_CONFLICT, detail={"code": "version_conflict", "message": str(error)})
    if isinstance(error, InsufficientStock):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "reservation_blocked",
                "message": str(error),
                "shortages": [
                    {
                        "source_key": line.requirement.source_key,
                        "description": line.requirement.description,
                        "required": str(line.requirement.quantity),
                        "available": str(line.available),
                        "shortage": str(line.shortage),
                    }
                    for line in error.lines
                ],
            },
        )
    return HTTPException(status.HTTP_409_CONFLICT, detail={"code": "invalid_offer_state", "message": str(error)})


@router.get("", response_model=list[OfferListItemRead])
async def list_offers(
    offer_status: str | None = Query(default=None, alias="status"),
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_READ),
) -> list[OfferListItemRead]:
    offers = await offer_service.list_offers(db, offer_status)
    names = await _offer_recipient_names(db, offers)
    return [
        OfferListItemRead.model_validate(offer).model_copy(update={"customer_display_name": names[offer.id]})
        for offer in offers
    ]


@router.post("", response_model=OfferRead, status_code=status.HTTP_201_CREATED)
async def create_offer(
    data: OfferCreate,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_DRAFT),
) -> OfferRead:
    try:
        offer = await offer_service.create_offer(db, data.calculation_revision_id)
        await db.commit()
    except (OrderDomainError, ValueError) as exc:
        await db.rollback()
        raise _http_error(exc)
    return OfferRead.model_validate(offer)


def _offer_quotation(offer: Offer) -> CommercialDocument | None:
    document = offer.commercial_document
    return document if document is not None and document.document_type == "quotation" else None


def _offer_recipient(offer: Offer) -> str | int | None:
    quotation = _offer_quotation(offer)
    return document_recipient(quotation) if quotation is not None else offer.customer_id


@router.get("/page", response_model=OfferPageRead)
async def get_offer_page(
    query: Annotated[OfferPageQuery, Query()],
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_READ),
) -> OfferPageRead:
    return await list_offer_page(db, query)


async def _offer_recipient_names(db: AsyncSession, offers: list[Offer]) -> dict[int, str | None]:
    return await resolve_recipient_names(
        db,
        {offer.id: _offer_recipient(offer) for offer in offers},
        known_names={offer.customer.id: offer.customer.display_name for offer in offers if offer.customer is not None},
    )


@router.get("/{offer_id}", response_model=OfferDetailRead)
async def get_offer(
    offer_id: int,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_READ),
) -> OfferDetailRead:
    try:
        offer = await offer_service.get_offer(db, offer_id)
    except OrderDomainError as exc:
        raise _http_error(exc)
    quotation = _offer_quotation(offer)
    names = await _offer_recipient_names(db, [offer])
    return OfferDetailRead(
        **OfferRead.model_validate(offer).model_dump(),
        customer_display_name=names[offer.id],
        quotation=OfferQuotationRead.model_validate(quotation) if quotation is not None else None,
    )


async def _transition(db: AsyncSession, offer_id: int, data: VersionedTransition, target: str) -> OfferRead:
    try:
        offer = await offer_service.transition_offer(db, offer_id, target, data.expected_version)
        await db.commit()
    except OrderDomainError as exc:
        await db.rollback()
        raise _http_error(exc)
    return OfferRead.model_validate(offer)


@router.post("/{offer_id}/send", response_model=OfferRead)
async def send_offer(
    offer_id: int,
    data: VersionedTransition,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_ISSUE),
) -> OfferRead:
    return await _transition(db, offer_id, data, "sent")


@router.post("/{offer_id}/reject", response_model=OfferRead)
async def reject_offer(
    offer_id: int,
    data: VersionedTransition,
    db: AsyncSession = DB_SESSION,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_CORRECT),
) -> OfferRead:
    return await _transition(db, offer_id, data, "rejected")


@router.post("/{offer_id}/accept", response_model=AcceptanceRead)
async def accept_offer(
    offer_id: int,
    data: OfferAccept,
    db: AsyncSession = DB_SESSION,
    user: User | None = RequirePermissionIfAuthEnabled(Permission.COMMERCIAL_DOCUMENTS_APPROVE),
) -> AcceptanceRead:
    try:
        result = await offer_service.accept_offer(
            db,
            offer_id=offer_id,
            expected_version=data.expected_version,
            idempotency_key=data.idempotency_key,
            actor_id=user.id if user else None,
        )
        await db.commit()
    except (OrderDomainError, InsufficientStock, ValueError) as exc:
        await db.rollback()
        raise _http_error(exc)
    return AcceptanceRead(
        offer=OfferRead.model_validate(result.offer),
        order=OrderRead.model_validate(result.order),
        project_id=result.project.id,
    )
