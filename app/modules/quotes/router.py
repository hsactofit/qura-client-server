"""Quotes shared by the advisor.

GET  /quotes                     the client's shared quotations with each insurer's quote
POST /quotes/{request_id}/choose { offer_id, note? }  pick one (CSRF); the advisor is told
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.envelope import success
from app.core.security import CurrentUser, enforce_csrf, require_authenticated
from app.db.session import get_session
from app.modules.quotes import service

router = APIRouter(prefix="/quotes", tags=["quotes"])


class ChooseRequest(BaseModel):
    offer_id: str = Field(min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=500)


@router.get("")
async def list_quotes(
    user: CurrentUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return success(await service.list_quotes(session, user.id))


@router.post("/{request_id}/choose")
async def choose_quote(
    request_id: str,
    body: ChooseRequest,
    _csrf: None = Depends(enforce_csrf),
    user: CurrentUser = Depends(require_authenticated),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await service.choose(session, user.id, request_id, body.offer_id, body.note)
    return success(await service.list_quotes(session, user.id), "Your advisor has been told")
