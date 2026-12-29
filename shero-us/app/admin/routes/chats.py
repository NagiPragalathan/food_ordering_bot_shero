"""The Conversations page: every customer's WhatsApp chat and the follow-ups
they were sent, together (services/chats.py). Reading only."""

from __future__ import annotations

from functools import partial

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import listing
from app.admin.deps import render, require_admin
from app.core.config import settings
from app.db.models import AdminUser
from app.db.session import get_session
from app.party.chats import Ask
from app.services import chats
from app.sft import periods

router = APIRouter(prefix="/chats", tags=["admin"])


@router.get("", name="admin_chats")
async def chats_page(request: Request, session: AsyncSession = Depends(get_session),
                     current_user: AdminUser = Depends(require_admin)):
    ask = Ask.of(request)
    rng = periods.resolve(ask.range, ask.first, ask.last, tz=settings.report_timezone, default="all")
    view = await chats.smo(session, rng, ask, link=lambda customer_id: (
        f"{request.url_for('admin_customers')}?customer={customer_id}"),
        more=f"{request.url_for('admin_nudges')}?tab=sent")
    return render(request, "admin/chats.html", {
        "current_user": current_user, "chats": view, "url_with": partial(listing.url_with, request)})
