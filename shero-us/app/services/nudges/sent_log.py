"""Nudges > Sent messages: every WhatsApp message the nudges sent, in a date
range, for everyone or only the customers uploaded from a CSV (Customers >
Upload CSV), with what WhatsApp reported for each.

Asked for on 15 Dec 2026, after 829 uploaded leads were due their first
message: the Leads tab listed only the latest 100 sends, with no way to pick
out an upload. A send's status is read as the Leads tab's badge reads it:
Failed (the send itself), Read, Delivered, Not delivered (WhatsApp's report),
else Sent (no report yet). Read counts as delivered too.
"""

from __future__ import annotations

from sqlalchemy import Select, and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, NudgeSend
from app.services.customers import food_customer
from app.sft.periods import Range

# Customers > Upload CSV gives "Upload" or "Upload: <source>" (customer_import.SOURCE).
UPLOADED = Customer.lead_source.like("Upload%")
WHO = {"all": "Everyone", "uploaded": "Uploaded leads"}
STATUSES = {"": "Any status", "sent": "Sent, no report yet", "delivered": "Delivered",
            "read": "Read", "not_delivered": "Not delivered", "failed": "Failed",
            "replied": "Replied"}
# What the dates read (?by=): when the message was sent, or when its customer
# first messaged (owner, 16 Dec 2026: every dated page offers Lead came in).
BASES = {"sent": "Sent", "lead": "Lead came in"}
COLUMNS = ["When", "Customer", "WhatsApp", "Source", "For", "Message", "Status", "Reply", "Error"]

_FAILED = NudgeSend.status == "failed"
_READ = and_(~_FAILED, NudgeSend.delivery_status == "read")
_DELIVERED = and_(~_FAILED, NudgeSend.delivery_status.in_(("delivered", "read")))
_NOT_DELIVERED = and_(~_FAILED, NudgeSend.delivery_status == "failed")
_NO_REPORT = and_(~_FAILED, or_(NudgeSend.delivery_status.is_(None),
                                ~NudgeSend.delivery_status.in_(("delivered", "read", "failed"))))
_BY_STATUS = {"sent": _NO_REPORT, "delivered": _DELIVERED, "read": _READ,
              "not_delivered": _NOT_DELIVERED, "failed": _FAILED,
              "replied": NudgeSend.reply.is_not(None)}


def status_of(send: NudgeSend) -> str:
    """One send's status, as a key of STATUSES (never "replied")."""
    if send.status == "failed":
        return "failed"
    return {"read": "read", "delivered": "delivered",
            "failed": "not_delivered"}.get(send.delivery_status or "", "sent")


def clean(who: str | None, status: str | None) -> tuple[str, str]:
    return (who if who in WHO else "all", status if status in STATUSES else "")


def basis(by: str | None) -> str:
    return by if by in BASES else "sent"


def _filtered(query: Select, rng: Range, who: str, status: str = "", by: str = "sent") -> Select:
    query = query.where(*rng.where(Customer.created_at if by == "lead" else NudgeSend.sent_at))
    if who == "uploaded":
        query = query.where(UPLOADED)
    if status:
        query = query.where(_BY_STATUS[status])
    return query


def _base() -> Select:
    return select(NudgeSend, Customer).join(Customer, Customer.id == NudgeSend.customer_id)


async def summary(session: AsyncSession, rng: Range, who: str, by: str = "sent") -> dict[str, int]:
    """Counts for the range and who (the status filter left out, so the
    cards always add up to the whole)."""
    row = (await session.execute(_filtered(select(
        func.count(NudgeSend.id),
        func.count(case((_DELIVERED, 1))),
        func.count(case((_READ, 1))),
        func.count(case((_NOT_DELIVERED, 1))),
        func.count(case((_FAILED, 1))),
        func.count(case((NudgeSend.reply.is_not(None), 1))),
        func.count(func.distinct(NudgeSend.customer_id)),
    ).select_from(NudgeSend).join(Customer, Customer.id == NudgeSend.customer_id), rng, who,
        by=by))).one()
    keys = ("total", "delivered", "read", "not_delivered", "failed", "replied", "customers")
    return dict(zip(keys, (int(v or 0) for v in row)))


async def uploaded_progress(session: AsyncSession) -> dict[str, int]:
    """Uploaded customers these nudges work on, and how many have had one sent
    (any date). An uploaded number that is a Shero Food Training lead with no
    food order is SFT's (services/customers.food_customer): kept out here as
    on the Customers page and from the food nudges, and counted apart as
    `sft` (15 Dec 2026: the page said 1,301 uploaded, 0 messaged, when 977
    of them were SFT's and followed up by SFT)."""
    sent = exists().where(NudgeSend.customer_id == Customer.id)
    row = (await session.execute(select(
        func.count(Customer.id), func.count(case((sent, 1))),
    ).where(UPLOADED, food_customer()))).one()
    every = (await session.execute(select(func.count(Customer.id)).where(UPLOADED))).scalar_one()
    return {"uploaded": int(row[0] or 0), "messaged": int(row[1] or 0),
            "waiting": int((row[0] or 0) - (row[1] or 0)),
            "sft": int((every or 0) - (row[0] or 0))}


async def count(session: AsyncSession, rng: Range, who: str, status: str,
                by: str = "sent") -> int:
    query = _filtered(select(func.count(NudgeSend.id)).select_from(NudgeSend)
                      .join(Customer, Customer.id == NudgeSend.customer_id), rng, who, status, by)
    return int((await session.execute(query)).scalar_one() or 0)


async def rows(session: AsyncSession, rng: Range, who: str, status: str, *,
               offset: int = 0, limit: int | None = None, by: str = "sent") -> list[tuple[NudgeSend, Customer]]:
    """Newest first."""
    query = _filtered(_base(), rng, who, status, by).order_by(NudgeSend.sent_at.desc(), NudgeSend.id)
    if limit is not None:
        query = query.offset(offset).limit(limit)
    return list((await session.execute(query)).all())
