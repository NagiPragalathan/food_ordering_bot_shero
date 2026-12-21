"""The values a nudge fills in, from the customer's own cart and orders at the
moment it is sent: the first name, and for SMO India's stage follow-ups the
dish, delivery slot, payment link, hold time or area, and for SMO USA's the
payment link (nudges/messages.VALUES, VALUES_US).

A value that can't be filled truthfully means the message is skipped, never
sent with a guess (runner.Run._send): an empty cart, a slot already past, a
slot hold that has run out, an area no kitchen serves yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (Category, Conversation, Cuisine, Customer, MenuItem, Order, OrderStage,
                           PaymentStatus)
from app.services import cart
from app.services.nudges.config import Message, fields_of

# A payment link this close to running out is not offered: the customer
# would land on an expired page.
LINK_MARGIN = timedelta(minutes=5)
# An unpaid order older than this is not "their order" any more.
RECENT = timedelta(days=7)
UNPAID = (PaymentStatus.NOT_STARTED, PaymentStatus.LINK_SENT, PaymentStatus.FAILED,
          PaymentStatus.EXPIRED)

# Why a message was skipped, for the Leads page ("Skipped smo_x: ...").
MISSING = {
    "dish": "no dish from their cart or last order is on the menu now",
    "slot": "they have no delivery slot still to come",
    "link": "they have no cart or unpaid order to pay for",
    "time": "their slot hold and payment link have run out",
    "area": "no kitchen delivers to their saved location yet",
}


@dataclass
class Filled:
    values: tuple[str, ...] = ()
    missing: str | None = None      # why it can't be sent


async def values(session: AsyncSession, message: Message, customer: Customer,
                 conversation: Conversation | None, now: datetime, zone: str) -> Filled:
    """The message's values in order ({{1}}, {{2}}...), or why one is missing."""
    facts = _Facts(session, customer, conversation, now, ZoneInfo(zone))
    found: list[str] = []
    for field in fields_of(message.text):
        value = await getattr(facts, field)()
        if not value:
            return Filled(missing=MISSING.get(field, f"no {field}"))
        found.append(value)
    return Filled(tuple(found))


class _Facts:
    def __init__(self, session, customer, conversation, now, zone):
        self.session, self.customer, self.conversation = session, customer, conversation
        self.now, self.zone = now, zone
        self._orders: list[Order] | None = None

    async def name(self) -> str:
        from app.services.nudges.messages import first_name
        return first_name(self.customer)

    async def dish(self) -> str | None:
        """A dish in their cart, else in their latest order, that is still on
        the menu - by its menu name now."""
        lines = cart.read(self.conversation) if self.conversation else []
        latest = await self._latest()
        if latest is not None:
            lines += list(latest.items or [])
        wanted = [str(line.get("retailer_id")) for line in lines if line.get("retailer_id")]
        if not wanted:
            return None
        on_menu = dict((await self.session.execute(
            select(MenuItem.retailer_id, MenuItem.name)
            .join(Category, Category.id == MenuItem.category_id)
            .join(Cuisine, Cuisine.id == Category.cuisine_id)
            .where(MenuItem.retailer_id.in_(wanted), MenuItem.is_available.is_(True),
                   Category.is_active.is_(True), Cuisine.is_active.is_(True)))).all())
        return next((on_menu[r] for r in wanted if r in on_menu), None)

    async def slot(self) -> str | None:
        """The delivery slot they chose, while it is still to come."""
        ctx = (self.conversation.context or {}) if self.conversation else {}
        starts = _when(ctx.get("slot_starts_at"))
        if ctx.get("slot_label") and starts and starts > self.now:
            return str(ctx["slot_label"])
        order = await self._unpaid()
        starts = _aware(order.slot_starts_at) if order else None
        if order and order.slot_label and starts and starts > self.now:
            return order.slot_label
        return None

    async def link(self) -> str | None:
        """Their payment link while it is open; once it has run out, their
        ordering page (their dishes are back in the cart, and paying there
        makes a new link)."""
        from app.services import order_link, payments
        order = await self._open_link()
        if order is not None:
            return payments.payment_short_url(order.order_number)
        lines = cart.read(self.conversation) if self.conversation else []
        if lines or await self._unpaid() is not None:
            return order_link.build_url(self.customer.id)
        return None

    async def time(self) -> str | None:
        """When their slot hold ends: it lasts as long as their payment link."""
        order = await self._open_link()
        if order is None or order.payment_status != PaymentStatus.LINK_SENT:
            return None
        ends = _aware(order.payment_link_expires_at).astimezone(self.zone)
        text = ends.strftime("%I:%M %p").lstrip("0")
        if ends.date() != self.now.astimezone(self.zone).date():
            text += f" on {ends.day} {ends.strftime('%b')}"
        return text

    async def area(self) -> str | None:
        """Their pin code, once a kitchen delivers to their saved pin."""
        from app.services import kitchen
        c = self.customer
        if c.latitude is None or c.longitude is None or not (c.postal_code or "").strip():
            return None
        # With the pin code given, no geocoding: the saved pin is used as is.
        point = await kitchen.resolve_location(latitude=c.latitude, longitude=c.longitude,
                                               postal_code=c.postal_code)
        check = await kitchen.check_service(self.session, point, postal_code=c.postal_code)
        return c.postal_code.strip() if check.is_serviceable else None

    # -- their orders ----------------------------------------------------------------
    async def _recent(self) -> list[Order]:
        if self._orders is None:
            self._orders = list((await self.session.execute(
                select(Order).where(Order.customer_id == self.customer.id,
                                    Order.created_at >= self.now - RECENT)
                .order_by(Order.created_at.desc()).limit(5))).scalars())
        return self._orders

    async def _latest(self) -> Order | None:
        """Their latest order of all, paid or not, for a dish they liked."""
        return (await self.session.execute(
            select(Order).where(Order.customer_id == self.customer.id)
            .order_by(Order.created_at.desc()).limit(1))).scalar_one_or_none()

    async def _unpaid(self) -> Order | None:
        return next((o for o in await self._recent()
                     if o.payment_status in UNPAID and o.stage != OrderStage.CANCELLED), None)

    async def _open_link(self) -> Order | None:
        """Their unpaid order whose payment link is still open."""
        order = await self._unpaid()
        if order is None or order.payment_status not in (PaymentStatus.LINK_SENT,
                                                         PaymentStatus.FAILED):
            return None
        expires = _aware(order.payment_link_expires_at)
        return order if expires and expires > self.now + LINK_MARGIN else None


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)   # SQLite: naive UTC


def _when(stamp) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(stamp))) if stamp else None
    except ValueError:
        return None
