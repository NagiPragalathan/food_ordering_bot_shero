"""Admin Customers page: everyone who has talked to the bot.

Three things sit on top of the list:

- **Verification.** A Zoho id the bot saved is only a claim: the record may
  have been deleted in Zoho, or belong to a CRM the bot has since left. The
  page checks the shown rows' links against Zoho (one call per module) and
  drops the dead ones, so what it says is true and the next push recreates
  the record. With no Zoho connection it says that instead of guessing.
- **Delete** removes a customer and everything the bot stored for them
  (conversation, saved addresses, orders and their slot holds), so the number
  starts from step 1 on its next message. Meant for clearing test data. The
  rows are deleted explicitly rather than by relying on ON DELETE CASCADE,
  because SQLite (the local run) does not enforce foreign keys by default and
  orders are RESTRICT anyway. Nothing is deleted in Zoho.
- **Forget completely** is Delete plus their Zoho Leads and Contacts
  (forget_in_zoho), so the bot no longer knows them at all - for testing the
  first-time welcome on a number that has used the bot before.
- **Push to Zoho** re-sends the record's details and stage, converts a paid
  customer still held as a Lead, files any paid order Zoho does not have
  yet, and brings a filed order's kitchen link and Order Items up to date
  (crm_sync.push_customer).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import (
    Conversation,
    CrmOutbox,
    Customer,
    LeadStage,
    CustomerAddress,
    NudgeLead,
    NudgeSend,
    Order,
    Outlet,
    PartyEvent,
    PartyOrder,
    PaymentStatus,
    SlotHold,
    WelcomeMenuChat,
)
from app.integrations.zoho import crm
from app.integrations.zoho import fields as f
from app.services import addresses, crm_sync, funnel, locations, payments, slots, zoho_connect
from app.services import customers as customer_service

log = get_logger(__name__)

PAGE_SIZE = 100

# What the page knows about a customer's Zoho link.
ZOHO_OK = "ok"                  # the linked record exists
ZOHO_MISSING = "missing"        # it was linked, but Zoho no longer has it (link dropped)
ZOHO_NONE = "none"              # never linked
ZOHO_UNVERIFIED = "unverified"  # linked, but Zoho could not be asked
ZOHO_OFFLINE = "offline"        # Zoho is not connected


@dataclass
class CustomerRow:
    customer: Customer
    step: str | None
    orders: int
    paid_orders: int
    unsynced_orders: int
    addresses: int
    zoho_state: str = ZOHO_UNVERIFIED
    # What they have paid in all (real payments, less refunds) and when last.
    paid_total: Decimal = Decimal(0)
    last_paid_at: datetime | None = None
    state: str | None = None          # their state, from the ZIP / PIN code

    @property
    def repeat_orders(self) -> int:
        """Paid orders after their first paid one."""
        return max(self.paid_orders - 1, 0)

    @property
    def zoho_label(self) -> str | None:
        """What the customer is in Zoho: "Contact" once paid, else "Lead"."""
        if self.customer.zoho_contact_id:
            return "Contact"
        if self.customer.zoho_lead_id:
            return "Lead"
        return None

    @property
    def in_zoho(self) -> bool:
        """The link is confirmed and nothing paid is missing there."""
        return self.zoho_state == ZOHO_OK and not self.unsynced_orders

    @property
    def needs_push(self) -> bool:
        """Push to Zoho would change something."""
        if self.zoho_state in (ZOHO_NONE, ZOHO_MISSING):
            return True
        return self.zoho_state == ZOHO_OK and bool(self.unsynced_orders)


def zoho_connected() -> bool:
    """Credentials and a refresh token are in place."""
    return zoho_connect.is_connected()


# Filters and sorts the Customers page offers (the keys are the URL values).
# The page's tabs: who the list is about. Leads messaged the bot; uploaded
# people came from a list uploaded on this page and are not leads (owner,
# 16 Dec 2026: "uploaded leads also keep a tab").
ORIGINS = {"": "Everyone", "messaged": "Leads (messaged the bot)", "uploaded": "Uploaded"}
ACTIVITY = {"ordered": "Has ordered", "paid": "Has paid", "repeat": "Repeat orders",
            "none": "No orders yet"}
ZOHO_FILTERS = {"linked": "In Zoho", "unlinked": "Not in Zoho"}
# What the page's dates mean (?date=): when they first messaged (the Dashboard's
# "New customers"), when they paid (its "Converted"), or when they were last active.
DATE_BASES = {"came": "Lead came in", "paid": "Paid in these dates",
              "active": "Active in these dates",
              # The Dashboard funnel counted by conversion date: a step opens the
              # leads who reached it in the dates, whenever they came in.
              "step": "Reached the stage in these dates"}
SORTS = {"recent": "Last active", "newest": "Newest first", "oldest": "Oldest first",
         "name": "Name A-Z", "orders": "Most orders"}


def _paid_orders():
    """How many paid orders this customer has (a correlated count)."""
    return (select(func.count()).select_from(Order)
            .where(Order.customer_id == Customer.id,
                   Order.payment_status == str(PaymentStatus.PAID), payments.real_payment())
            .correlate(Customer).scalar_subquery())


def _shown_name():
    """The name the list shows: typed, else the WhatsApp profile's (Customer.shown_name)."""
    return func.coalesce(func.nullif(func.trim(Customer.name), ""),
                         func.nullif(func.trim(Customer.whatsapp_profile_name), ""))


def paid_in(start=None, end=None):
    """A real paid order of this customer, paid inside [start, end) (either
    open). The same order, day and test-payment rule as the Dashboard."""
    paid_on = func.coalesce(Order.paid_at, Order.created_at)
    return select(Order.id).where(
        Order.customer_id == Customer.id, Order.payment_status == str(PaymentStatus.PAID),
        payments.real_payment(),
        *([paid_on >= start] if start is not None else []),
        *([paid_on < end] if end is not None else [])).exists()


def _dated(stmt, start=None, end=None, date: str | None = None, within: list | None = None):
    """The customers the date range keeps, by what the dates mean."""
    if within is not None:
        # Worked out beforehand for these dates: who reached the Stage in them
        # (reached_in), or a Reorder funnel step's people (reorder_funnel).
        return stmt.where(Customer.id.in_(within))
    if start is None and end is None:
        return stmt
    if date == "paid":
        return stmt.where(paid_in(start, end))
    column = Customer.last_seen_at if date == "active" else Customer.created_at
    return stmt.where(*([column >= start] if start is not None else []),
                      *([column < end] if end is not None else []))


def origin_clause(origin: str | None):
    """The tab's condition, or None for everyone."""
    if origin == "messaged":
        return customer_service.messaged_lead()
    if origin == "uploaded":
        return customer_service.uploaded_lead()
    return None


def _filtered(stmt, query: str | None = None, *, stage: str | None = None,
              activity: str | None = None, zoho: str | None = None,
              start=None, end=None, date: str | None = None, origin: str | None = None,
              within: list | None = None):
    """The page's search and filters as WHERE clauses (shared by list and count)."""
    stmt = stmt.where(customer_service.food_customer())     # not SFT's leads (shared number)
    if origin_clause(origin) is not None:
        stmt = stmt.where(origin_clause(origin))
    stmt = _dated(stmt, start, end, date, within)
    if query and query.strip():
        term = f"%{query.strip().lstrip('+')}%"
        stmt = stmt.where(or_(Customer.whatsapp_number.ilike(term),
                              Customer.name.ilike(term),
                              Customer.whatsapp_profile_name.ilike(term),
                              Customer.email.ilike(term)))
    if stage:
        stmt = stmt.where(stage_condition(stage))
    has_order = select(Order.id).where(Order.customer_id == Customer.id)
    if activity == "ordered":
        stmt = stmt.where(has_order.exists())
    elif activity == "paid":
        stmt = stmt.where(has_order.where(
            Order.payment_status == str(PaymentStatus.PAID), payments.real_payment()).exists())
    elif activity == "repeat":
        stmt = stmt.where(_paid_orders() >= 2)

    elif activity == "none":
        stmt = stmt.where(~has_order.exists())
    linked = or_(Customer.zoho_contact_id.is_not(None), Customer.zoho_lead_id.is_not(None))
    if zoho == "linked":
        stmt = stmt.where(linked)
    elif zoho == "unlinked":
        stmt = stmt.where(~linked)
    return stmt


# The Stage filter: a stage alone lists everyone who REACHED it, as the
# Dashboard's funnel counts them (services/funnel), so a funnel
# figure and the list it opens always agree. "now:<stage>" lists those
# sitting at it now (their current stage): the bot moves a customer on from
# some stages at once (Cuisine Selected goes straight to Cart Created), so
# "now" is often empty while hundreds reached it.
NOW_PREFIX = "now:"


def stage_choices() -> set[str]:
    stages = [str(s) for s in LeadStage]
    return {*stages, *(NOW_PREFIX + s for s in stages)}


def stage_filter(stage: str | None, at: str | None) -> str | None:
    """The page's Stage (?stage=) and Count as (?at=reached|now) as one filter
    value; an old "now:<stage>" link still works."""
    stage = (stage or "").strip()
    if stage.startswith(NOW_PREFIX):
        stage, at = stage.removeprefix(NOW_PREFIX), "now"
    if stage not in {str(s) for s in LeadStage}:
        return None
    return NOW_PREFIX + stage if at == "now" else stage


def stage_condition(stage: str):
    if stage.startswith(NOW_PREFIX):
        # Sitting at it now, as the page shows them (a paid customer is
        # Converted whatever step their new order is at: funnel.shown_stage).
        return funnel.shown_stage_sql() == stage.removeprefix(NOW_PREFIX)
    # The Dashboard funnel's own rule (services/funnel): the stamp, sitting at
    # it, or gone past it; Converted is a real paid order.
    return funnel.reached_condition(stage)


async def stage_counts(session: AsyncSession, *, start=None, end=None,
                       date: str | None = None, within: list | None = None) -> dict[str, tuple[int, int]]:
    """Per stage: (reached it, sitting at it now), for the page's dates."""
    rows = (await session.execute(_filtered(
        select(Customer.stage_timestamps, Customer.lead_stage, funnel.has_real_paid_order()),
        start=start, end=end, date=date, within=within))).all()
    out = {}
    for stage in (str(s) for s in LeadStage):
        out[stage] = (sum(1 for times, now, paid in rows
                          if funnel.reached(stage, times, now, bool(paid))),
                      sum(1 for _, now, paid in rows
                          if funnel.shown_stage(now, bool(paid)) == stage))
    return out


def _ordering(sort: str):
    last_active = func.coalesce(Customer.last_seen_at, Customer.created_at)
    return {
        "newest": (Customer.created_at.desc(),),
        "oldest": (Customer.created_at.asc(),),
        # Nameless customers last, then alphabetical.
        "name": (_shown_name().is_(None), func.lower(_shown_name()), last_active.desc()),
        "orders": (_paid_orders().desc(), last_active.desc()),
    }.get(sort, (last_active.desc(),))


async def reached_in(session: AsyncSession, stage: str | None, start=None, end=None) -> list | None:
    """The leads who reached `stage` inside start..end, whenever they came in:
    the Dashboard funnel counted by conversion date (metrics.funnel_counts with
    `happened`), so a step's list is the people its number counted. No stage
    picked: None, and the dates then read as Lead came in."""
    from app.sft import periods

    stage = (stage or "").removeprefix(NOW_PREFIX)
    if not stage:
        return None
    rng = periods.Range("step", "", start, end, None, None, settings.report_timezone)
    rows = (await session.execute(select(Customer.id, Customer.stage_timestamps).where(
        customer_service.food_customer(), customer_service.messaged_lead()))).all()
    return [cid for cid, times in rows
            if rng.has(periods.when(funnel.reached_at(stage, times or {})))]


async def count_customers(session: AsyncSession, query: str | None = None, **filters) -> int:
    """How many customers the search and filters match (for the pager)."""
    stmt = _filtered(select(func.count()).select_from(Customer), query, **filters)
    return int((await session.execute(stmt)).scalar_one())


async def customer_stats(session: AsyncSession, *, since, start=None, end=None,
                         origin: str | None = None) -> dict[str, int]:
    """The numbers above the list. With no dates: everyone, paying, repeat,
    new since `since`, not in Zoho. With dates (`start`/`end`), each counts
    inside them, as the Dashboard does for the same dates: customers who
    first messaged, customers who paid (its "Converted"), customers with 2
    or more paid orders in them, and the new ones not in Zoho."""
    food = customer_service.food_customer()
    tab = [c for c in [origin_clause(origin)] if c is not None]
    count = lambda *where: select(func.count()).select_from(Customer).where(food, *tab, *where)  # noqa: E731
    unlinked = (Customer.zoho_contact_id.is_(None), Customer.zoho_lead_id.is_(None))
    if start is None and end is None:
        cards = {"total": count(), "paying": count(paid_in()),
                 "repeat": count(_paid_orders() >= 2),
                 "new": count(Customer.created_at >= since), "unlinked": count(*unlinked)}
    else:
        came = [*([Customer.created_at >= start] if start is not None else []),
                *([Customer.created_at < end] if end is not None else [])]
        paid_on = func.coalesce(Order.paid_at, Order.created_at)
        in_range = (select(func.count()).select_from(Order)
                    .where(Order.customer_id == Customer.id,
                           Order.payment_status == str(PaymentStatus.PAID), payments.real_payment(),
                           *([paid_on >= start] if start is not None else []),
                           *([paid_on < end] if end is not None else []))
                    .correlate(Customer).scalar_subquery())
        cards = {"total": count(*came), "paying": count(paid_in(start, end)),
                 "repeat": count(in_range >= 2), "new": count(*came),
                 "unlinked": count(*came, *unlinked)}
    results = {}
    for key, stmt in cards.items():
        results[key] = int((await session.execute(stmt)).scalar_one())
    # Shero Food Training's leads who reached this bot on the shared number:
    # left out above, and said so on the page.
    # Each tab's size for the same dates, for the tab labels.
    came_at = [*([Customer.created_at >= start] if start is not None else []),
               *([Customer.created_at < end] if end is not None else [])]
    for key in ("messaged", "uploaded"):
        results["tab_" + key] = int((await session.execute(
            select(func.count()).select_from(Customer)
            .where(food, origin_clause(key), *came_at))).scalar_one())
    results["tab_"] = results["tab_messaged"] + results["tab_uploaded"]
    results["sft_only"] = int((await session.execute(
        select(func.count()).select_from(Customer).where(~food))).scalar_one())
    return results


async def list_customers(session: AsyncSession, query: str | None = None,
                         limit: int = PAGE_SIZE, *, verify: bool = False,
                         offset: int = 0, sort: str = "recent", stage: str | None = None,
                         activity: str | None = None, zoho: str | None = None,
                         start=None, end=None, date: str | None = None, within: list | None = None,
                         origin: str | None = None) -> list[CustomerRow]:
    """One page of customers, with the counts the page shows.

    Four grouped queries, not one per customer. `verify` adds one Zoho call
    per module to confirm the links (see verify_links); it runs before the
    counts, so an order whose Zoho record is gone counts as "to push".
    """
    stmt = _filtered(select(Customer), query, stage=stage, activity=activity, zoho=zoho,
                     start=start, end=end, date=date, origin=origin, within=within)
    customers = list((await session.execute(
        stmt.order_by(*_ordering(sort)).offset(offset).limit(limit)
    )).scalars())
    if not customers:
        return []
    ids = [c.id for c in customers]

    if verify:
        states = await verify_links(session, customers)
    else:
        states = {c.id: ZOHO_UNVERIFIED if (c.zoho_contact_id or c.zoho_lead_id) else ZOHO_NONE
                  for c in customers}

    steps = {cid: step for cid, step in (await session.execute(
        select(Conversation.customer_id, Conversation.step)
        .where(Conversation.customer_id.in_(ids))
    )).all()}
    order_counts = await _counts(session, Order.customer_id, ids)
    # Real payments only, as the popup, the "Repeat" filter and the Paid total
    # count them (a test payment made the list say 3 orders, the popup 2).
    paid = await _counts(session, Order.customer_id, ids,
                         Order.payment_status == str(PaymentStatus.PAID), payments.real_payment())
    unsynced = await _counts(session, Order.customer_id, ids,
                             Order.payment_status == str(PaymentStatus.PAID),
                             Order.zoho_order_id.is_(None))
    address_counts = await _counts(session, CustomerAddress.customer_id, ids)
    money = {cid: (total, last) for cid, total, last in (await session.execute(
        select(Order.customer_id,
               func.coalesce(func.sum(Order.total - func.coalesce(Order.refund_amount, 0)), 0),
               func.max(func.coalesce(Order.paid_at, Order.created_at)))
        .where(Order.customer_id.in_(ids), Order.payment_status == str(PaymentStatus.PAID),
               payments.real_payment())
        .group_by(Order.customer_id))).all()}
    country = locations.country_code()

    return [CustomerRow(customer=c, step=steps.get(c.id),
                        orders=order_counts.get(c.id, 0),
                        paid_orders=paid.get(c.id, 0),
                        unsynced_orders=unsynced.get(c.id, 0),
                        addresses=address_counts.get(c.id, 0),
                        zoho_state=states[c.id],
                        paid_total=Decimal(money.get(c.id, (0, None))[0] or 0),
                        last_paid_at=money.get(c.id, (0, None))[1],
                        state=locations.state_of(c.postal_code, country))
            for c in customers]


async def verify_links(session: AsyncSession,
                       customers: list[Customer]) -> dict[uuid.UUID, str]:
    """Confirm the customers' Zoho links, and their paid orders', really exist.

    A link Zoho no longer has is dropped here, so the badge is honest and the
    next push recreates the record. A Lead somebody converted by hand in Zoho
    drops out too, and the next sync finds the Contact by phone instead.
    """
    if not zoho_connected():
        return {c.id: ZOHO_OFFLINE for c in customers}

    states = {c.id: ZOHO_NONE for c in customers}
    groups = {
        f.CONTACTS: [c for c in customers if c.zoho_contact_id],
        f.LEADS: [c for c in customers if c.zoho_lead_id and not c.zoho_contact_id],
    }
    for module, group in groups.items():
        if not group:
            continue
        attr = "zoho_contact_id" if module == f.CONTACTS else "zoho_lead_id"
        found = await _existing(module, [getattr(c, attr) for c in group])
        for c in group:
            zoho_id = getattr(c, attr)
            if found is None:
                states[c.id] = ZOHO_UNVERIFIED
            elif zoho_id in found:
                states[c.id] = ZOHO_OK
            else:
                states[c.id] = ZOHO_MISSING
                setattr(c, attr, None)
                log.info("zoho_link_dropped", module=module, zoho_id=zoho_id,
                         customer_id=str(c.id))

    orders = list((await session.execute(
        select(Order).where(Order.customer_id.in_([c.id for c in customers]),
                            Order.zoho_order_id.is_not(None))
    )).scalars())
    if orders:
        found = await _existing(settings.zoho_orders_module,
                                [str(o.zoho_order_id) for o in orders])
        for order in orders:
            if found is not None and order.zoho_order_id not in found:
                log.info("zoho_order_link_dropped", order_number=order.order_number,
                         zoho_id=order.zoho_order_id)
                order.zoho_order_id = None
    await session.flush()
    return states


async def forget_zoho_links(session: AsyncSession) -> int:
    """Drop every saved Zoho id: they belong to a CRM the bot has left.

    Returns how many customers were linked. Push to Zoho, or the customer's
    next message, recreates the records in the new CRM.
    """
    result = await session.execute(
        update(Customer)
        .where(or_(Customer.zoho_lead_id.is_not(None), Customer.zoho_contact_id.is_not(None)))
        .values(zoho_lead_id=None, zoho_contact_id=None)
        .execution_options(synchronize_session="fetch")
    )
    await session.execute(
        update(Order).where(Order.zoho_order_id.is_not(None)).values(zoho_order_id=None)
        .execution_options(synchronize_session="fetch")
    )
    await session.flush()
    count = result.rowcount or 0
    log.info("zoho_links_forgotten", customers=count)
    return count


NAME_MAX = 160
# Stages the team may set by hand. Converted is not one: only a real paid
# order makes it (the funnel's rule), so it cannot be typed in or taken away.
EDITABLE_STAGES = [str(s) for s in LeadStage if s != LeadStage.CONVERTED]


def edit_changes(customer: Customer, form) -> tuple[dict, str | None]:
    """What the popup's Edit form changes: ({field: new value}, problem).

    Name, email and stage. A blank box clears the field (the bot then asks
    for it again). Addresses are not here: each carries its map pin, which
    typed text cannot move, so the customer changes them in the chat or
    order page. The stage is applied by the caller (crm_sync.advance_stage,
    so it is stamped and reaches Zoho as the bot's own moves do).
    """
    from app.services.conversation.validators import clean_email

    changes: dict = {}
    if form.get("lead_stage"):
        stage = str(form.get("lead_stage"))
        # Their current stage (Converted included) is kept as it is; any
        # other stage but Converted can be set, for a paid customer too (on a
        # new order, 15 Dec 2026). Their paid orders and is_converted stay.
        if stage == customer.lead_stage:
            pass
        elif stage not in EDITABLE_STAGES:
            return {}, "Pick a stage from the list."
        else:
            changes["lead_stage"] = stage
    if "name" in form:
        name = " ".join(str(form.get("name") or "").split())[:NAME_MAX] or None
        if name != customer.name:
            changes["name"] = name
    if "email" in form:
        raw = str(form.get("email") or "").strip()
        email = clean_email(raw) if raw else None
        if raw and email is None:
            return {}, f"“{raw[:80]}” is not an email address."
        if email != customer.email:
            changes["email"] = email
    return changes, None


def apply_edit(customer: Customer, changes: dict) -> None:
    """Name and email; the stage goes through crm_sync.advance_stage."""
    for field, value in changes.items():
        if field != "lead_stage":
            setattr(customer, field, value)


async def get(session: AsyncSession, customer_id: str) -> Customer | None:
    try:
        return await session.get(Customer, uuid.UUID(str(customer_id)))
    except ValueError:      # not a UUID - a hand-edited URL
        return None


async def delete_customer(session: AsyncSession, customer: Customer) -> dict:
    """Remove the customer and everything stored for them. Returns counts."""
    order_ids = list((await session.execute(
        select(Order.id).where(Order.customer_id == customer.id)
    )).scalars())

    # Give any held or booked delivery window back before the hold goes.
    for order_id in order_ids:
        await slots.release_holds_for_order(session, order_id, reason="deleted",
                                            include_booked=True)
    removed = {"orders": len(order_ids)}
    from app.db.models import LoyaltyAccount, LoyaltyEntry
    await session.execute(delete(LoyaltyEntry).where(LoyaltyEntry.customer_id == customer.id))
    await session.execute(delete(LoyaltyAccount).where(LoyaltyAccount.customer_id == customer.id))
    if order_ids:
        await session.execute(delete(SlotHold).where(SlotHold.order_id.in_(order_ids)))
        await session.execute(delete(Order).where(Order.id.in_(order_ids)))
    removed["addresses"] = (await session.execute(
        delete(CustomerAddress).where(CustomerAddress.customer_id == customer.id)
    )).rowcount or 0
    await session.execute(delete(Conversation).where(Conversation.customer_id == customer.id))
    # SQLite does not apply ON DELETE CASCADE here, so these go by hand: a
    # nudge history left behind would stop the "new lead" nudges, and an
    # outbox row would keep trying to push a customer who is gone.
    await session.execute(delete(NudgeSend).where(NudgeSend.customer_id == customer.id))
    await session.execute(delete(NudgeLead).where(NudgeLead.customer_id == customer.id))
    await session.execute(delete(CrmOutbox).where(CrmOutbox.customer_id == customer.id))
    await session.delete(customer)
    await session.flush()
    log.info("admin_customer_deleted", customer_id=str(customer.id), **removed)
    return removed


# --- Delete a WhatsApp number (Customers page and Party Orders > Customers) -----
def _digits(number: str | None) -> str:
    return "".join(ch for ch in (number or "") if ch.isdigit())


async def paid_party_orders(session: AsyncSession, number: str) -> int:
    """Party orders this number really paid for (not a test payment). They
    stay: the kitchens' payouts and the sales figures are counted from them."""
    return int(await session.scalar(select(func.count(PartyOrder.id)).where(
        PartyOrder.whatsapp_number == _digits(number), PartyOrder.paid_at.is_not(None),
        PartyOrder.test_payment.is_(False))) or 0)


async def can_delete(session: AsyncSession, number: str) -> None:
    """Raises ValueError (the reason, for the admin) when the number must stay.
    Called before anything is changed, Zoho included."""
    paid = await paid_party_orders(session, number)
    if paid:
        raise ValueError(f"+{_digits(number)} has {paid} paid party order"
                         f"{'' if paid == 1 else 's'}. Paid orders stay for the kitchens' "
                         "payouts and the sales figures, so this number can't be deleted.")


async def delete_number(session: AsyncSession, number: str) -> dict:
    """Everything the bots remember about a WhatsApp number, so its next
    message is a brand-new lead: the customer with their chat, orders,
    addresses, points and nudges; their party orders; and the welcome menu's
    note that it was sent (without which "hi" gets no menu for 24 hours).

    Kept: the log of messages that arrived (it stops Gallabox's retries being
    answered twice), Shero Food Training's own record (SFT has its own
    Forget), and Zoho (see forget_in_zoho). Raises ValueError, changing
    nothing, when the number has a paid party order (can_delete)."""
    digits = _digits(number)
    await can_delete(session, digits)
    removed = {"orders": 0, "addresses": 0, "party_orders": 0, "customer": False}
    party_ids = list((await session.execute(
        select(PartyOrder.id).where(PartyOrder.whatsapp_number == digits))).scalars())
    if party_ids:
        await session.execute(delete(PartyEvent).where(PartyEvent.party_id.in_(party_ids)))
        await session.execute(delete(PartyOrder).where(PartyOrder.id.in_(party_ids)))
        removed["party_orders"] = len(party_ids)
    customer = await customer_service.get_customer(session, digits)
    if customer is not None:
        removed.update(await delete_customer(session, customer))
        removed["customer"] = True
    await session.execute(delete(WelcomeMenuChat).where(WelcomeMenuChat.whatsapp_number == digits))
    await session.flush()
    log.info("admin_number_deleted", number_tail=digits[-4:],
             **{k: v for k, v in removed.items() if k != "customer"})
    return removed


async def forget_in_zoho(customer: Customer) -> int:
    """Delete the customer's Leads and Contacts in Zoho; returns how many.

    For Forget completely: Delete alone leaves them in Zoho, and the next
    message finds that record by phone and greets them by name again
    (crm_sync._link). Both the saved links and every record holding the
    number go, so a Lead typed in by hand does not bring them back either.
    Their Orders stay in Zoho - those are the shop's sales history and do not
    decide how the bot greets anyone. Shero Food Training's record for the
    same number is SFT's, not the ordering bot's, and stays (is_sft_record).
    Raises crm_sync.ZOHO_ERRORS; the caller then deletes nothing here, so the
    admin can simply try again.
    """
    targets: set[tuple[str, str]] = set()
    if customer.zoho_contact_id:
        targets.add((f.CONTACTS, customer.zoho_contact_id))
    if customer.zoho_lead_id:
        targets.add((f.LEADS, customer.zoho_lead_id))
    for module in (f.CONTACTS, f.LEADS):
        for record in await crm.find_all_by_phone(module, customer.whatsapp_number):
            targets.add((module, str(record["id"])))

    linked = await crm.existing_ids(f.CONTACTS, [i for m, i in targets if m == f.CONTACTS])
    linked |= await crm.existing_ids(f.LEADS, [i for m, i in targets if m == f.LEADS])
    deleted = 0
    for module, record_id in sorted(targets):
        if record_id not in linked:     # a saved link Zoho had already lost is skipped
            continue
        if await crm.is_sft_record(module, {"id": record_id}):
            continue                    # Shero Food Training's lead: not ours to delete
        await crm.delete_record(module, record_id)
        deleted += 1
    log.info("admin_customer_forgotten_in_zoho", customer_id=str(customer.id), records=deleted)
    return deleted


async def push_to_zoho(session: AsyncSession, customer: Customer) -> list[str]:
    """Send the customer and their paid orders to Zoho; returns the problems."""
    saved = await addresses.list_for(session, customer)
    outlet = (await session.get(Outlet, customer.preferred_outlet_id)
              if customer.preferred_outlet_id else None)
    details = {
        "name": customer.name,
        "email": customer.email,
        "whatsapp_profile_name": customer.whatsapp_profile_name,
        "outlet_name": outlet.name if outlet else None,
        "distance_km": customer.distance_km,
        "cuisine": customer.cuisine_preference,
        # The default address; the older single-address columns otherwise.
        **(addresses.crm_details(saved[0]) if saved else {
            "address": customer.address_line1,
            "apartment_unit": customer.apartment_unit,
            "postal_code": customer.postal_code,
            "latitude": customer.latitude,
            "longitude": customer.longitude,
        }),
    }

    paid = list((await session.execute(
        select(Order).where(Order.customer_id == customer.id,
                            Order.payment_status == str(PaymentStatus.PAID))
        .order_by(Order.created_at)
    )).scalars())
    orders = [(order, await crm_sync.order_context(session, order)) for order in paid]

    problems = await crm_sync.push_customer(customer, details=details, orders=orders)
    await session.flush()       # keep the record / Order ids that were just linked
    log.info("admin_customer_pushed", customer_id=str(customer.id),
             zoho_id=customer.zoho_contact_id or customer.zoho_lead_id,
             problems=len(problems))
    return problems


async def _existing(module: str, ids: list[str]) -> set[str] | None:
    """Ids Zoho still has, or None when it could not be asked."""
    try:
        return await crm.existing_ids(module, ids)
    except crm_sync.ZOHO_ERRORS as exc:
        log.error("zoho_link_check_failed", module=module, error=str(exc))
        return None


async def _counts(session: AsyncSession, column, ids, *conditions) -> dict:
    rows = await session.execute(
        select(column, func.count()).where(column.in_(ids), *conditions).group_by(column)
    )
    return {key: count for key, count in rows.all()}
