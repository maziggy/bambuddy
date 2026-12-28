"""Issue browser sessions for scoped kiosk API keys."""

from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.auth import get_api_key, settings
from backend.app.core.browser_sessions import browser_login_mode, start_browser_session
from backend.app.core.database import DB_SESSION
from backend.app.models.api_key import APIKey
from backend.app.schemas.auth import LoginResponse

router = APIRouter()


def kiosk_expiry(key: APIKey) -> datetime:
    deadline = datetime.now(timezone.utc) + timedelta(hours=settings.session_absolute_max_hours)
    if key.expires_at is None:
        return deadline
    expires = key.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return min(deadline, expires)


@router.post("/browser-session", response_model=LoginResponse)
async def login_kiosk(
    request: Request,
    response: Response,
    credential: Annotated[str, Header(alias="X-API-Key")],
    key: Annotated[APIKey, Depends(get_api_key)],
    db: AsyncSession = DB_SESSION,
):
    mode = browser_login_mode(request)
    if mode != "persistent":
        raise HTTPException(400, "A persistent browser session is required")
    return LoginResponse(
        **await start_browser_session(db, request, response, credential, mode, expires_at=kiosk_expiry(key))
    )
