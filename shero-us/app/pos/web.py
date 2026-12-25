"""The five endpoints the Shero POS calls (app/pos/__init__.py).

Each one: SMO India only, the `key` header, a JSON body, an answer in the
POS's envelope, and a line in the sync log (pos_calls). What the POS says is
always checked and recorded. With POS mode on (Settings page, app/pos/live.py)
it also runs live ordering: the menu, stock, stores and hours are read from
what is recorded here, a menu push adds the dishes we did not have, and the
kitchen's order statuses act on the order. Off, nothing else happens, except
that with the Settings page's "Kitchens open and close with the POS" on, a
store's toggle switches its kitchen on or off (app/pos/stores.py).

A store code is our kitchen code or the kitchen's Shero id ("1A" for
"... SKID-IND-1 A"), see app/pos/stores.py.
"""

from __future__ import annotations

import asyncio
import weakref
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import MenuItem, Order, OrderStage, Outlet, PaymentStatus
from app.db.models.pos import PosCall, PosStore, PosStoreItem
from app.db.session import get_session
from app.pos import checks, keys, live, stores

log = get_logger(__name__)
router = APIRouter(prefix="/pos/api/v1", tags=["pos"], include_in_schema=False)

MAX_LISTED = 500
CANCELLED_STAGES = (OrderStage.CANCELLED, OrderStage.REFUNDED)
GONE_STAGES = (OrderStage.OUT_FOR_DELIVERY, OrderStage.DELIVERED)

# One change at a time per store: a menu push replaces the store's dishes, and
# two at once would trip over each other. In this process by a lock, committed
# before the next one reads.
_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


def _lock(store_code: str) -> asyncio.Lock:
    key = store_code.upper()
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


class Answer:
    """What we reply, and what the sync log keeps of it."""

    def __init__(self, status: int, message: str, *, data: list | None = None,
                 store: str | None = None, order: str | None = None, order_status: str | None = None,
                 details: dict | None = None):
        self.status, self.message, self.data = status, message, data
        self.store, self.order, self.order_status = store, order, order_status
        self.details = details or {}

    def body(self) -> dict:
        body = {"success": 200 <= self.status < 300, "message": self.message}
        if self.data:
            body["data"] = self.data[:MAX_LISTED]
        return body


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _record(session: AsyncSession, endpoint: str, answer: Answer) -> None:
    details = dict(answer.details)
    if answer.data:
        details["listed"] = len(answer.data)
        details["first"] = answer.data[:5]
    session.add(PosCall(at=_now(), endpoint=endpoint, store_code=(answer.store or None),
                        order_number=answer.order, status=answer.order_status,
                        http_status=answer.status, message=answer.message[:300], details=details))
    await session.flush()


async def _serve(request: Request, session: AsyncSession, endpoint: str, work,
                 *, retry: bool = False) -> JSONResponse:
    """Check, run and record one POS call.

    `retry`: the call only changes our own tables (no message, no outside
    call), so a "database is locked" from SQLite is rolled back and run again
    a few times, rather than answering the POS a 500 (it shows each one as a
    failed toggle). Order statuses can message the customer: never retried.
    """
    if not tenants.current().uses_pos:
        return JSONResponse({"success": False, "message": "Not found"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = None
    tries = LOCK_RETRIES if retry else 1
    for attempt in range(1, tries + 1):
        try:
            answer = await _run(request, session, endpoint, work, body)
            if retry:
                await session.commit()
            break
        except OperationalError as exc:
            if attempt == tries or not _locked(exc):
                raise
            await session.rollback()
            log.warning("pos_db_busy_retrying", endpoint=endpoint, attempt=attempt)
            await asyncio.sleep(LOCK_BACKOFF_SECONDS * attempt)
    log.info("pos_call", endpoint=endpoint, status=answer.status, store=answer.store,
             order=answer.order)
    return JSONResponse(answer.body(), status_code=answer.status)


LOCK_RETRIES = 4
LOCK_BACKOFF_SECONDS = 0.5


def _locked(exc: OperationalError) -> bool:
    return "database is locked" in str(exc) or "database is busy" in str(exc)


async def _run(request: Request, session: AsyncSession, endpoint: str, work,
               body) -> Answer:
    state = await keys.load(session)
    if not state.on:
        answer = Answer(503, "The Shero POS channel is not switched on yet.")
    elif not keys.matches(state, request.headers.get("key")):
        answer = Answer(401, "Invalid key")
    elif not isinstance(body, dict):
        answer = Answer(400, "The body must be a JSON object.")
    else:
        answer = await work(session, body)
    if answer.status != 503:
        await _record(session, endpoint, answer)
    return answer


async def _outlet(session: AsyncSession, code: str) -> Outlet | None:
    """The kitchen a store code names: our kitchen code or its Shero id, "1A"
    (app/pos/stores.py)."""
    return await stores.outlet_for(session, code)


async def _store(session: AsyncSession, outlet: Outlet, code: str) -> PosStore:
    store = (await session.execute(select(PosStore).where(
        PosStore.outlet_id == outlet.id))).scalar_one_or_none()
    if store is None:
        store = PosStore(outlet_id=outlet.id, store_code=code, categories=[], bill_components={})
        session.add(store)
        await session.flush()
    store.store_code = code
    return store


def _unknown_store(code: str) -> Answer:
    return Answer(404, f"Unknown store: {code}", store=code)


# --- 2.1 menu push --------------------------------------------------------------------------
@router.post("/menu")
async def menu_push(request: Request, session: AsyncSession = Depends(get_session)):
    return await _serve(request, session, "menu", _menu, retry=True)


async def _menu(session: AsyncSession, body: dict) -> Answer:
    restaurant = body.get("restaurant")
    code = checks.ident(restaurant.get("id"), 60) if isinstance(restaurant, dict) else ""
    if not code:
        return Answer(400, "restaurant.id is missing.")
    outlet = await _outlet(session, code)
    if outlet is None:
        return _unknown_store(code)
    kept, errors, skipped = checks.menu(body)
    if errors:
        return Answer(422, f"Menu rejected: {len(errors)} problem(s)", data=errors, store=code,
                      details={"items": len(body.get("items") or [])
                               if isinstance(body.get("items"), list) else None})
    async with _lock(code):
        store = await _store(session, outlet, code)
        await session.execute(delete(PosStoreItem).where(PosStoreItem.store_id == store.id))
        ours = await _our_dishes(session, [item["code"] for item in kept["items"]])
        for item in kept["items"]:
            session.add(PosStoreItem(store_id=store.id, code_key=item["code"].lower(),
                                     menu_item_id=ours.get(item["code"].lower()), **item))
        store.cuisine = kept["cuisine"]
        store.min_prep_minutes = kept["min_prep_minutes"]
        store.categories = kept["categories"]
        store.bill_components = kept["bill_components"]
        store.menu_pushed_at = _now()
        if kept["hours"] is not None:
            store.operating_hours, store.hours_at = kept["hours"], _now()
        await session.flush()
        # POS mode: a dish the POS sells that we do not have joins our menu.
        added = await live.adopt(session, store) if live.enabled() else 0
        await session.commit()
    items = kept["items"]
    return Answer(200, "Menu updated", data=skipped, store=code, details={
        "items": len(items), "offered": sum(1 for i in items if i["offered"]),
        "in_stock": sum(1 for i in items if i["offered"] and i["in_stock"]),
        "matched": sum(1 for i in items if i["code"].lower() in ours),
        "added": added, "categories": len(kept["categories"])})


async def _our_dishes(session: AsyncSession, codes: list[str]) -> dict:
    """Our own dish id for each code we also have (our codes are lowercase)."""
    wanted = {c.lower() for c in codes}
    found = {}
    chunk = sorted(wanted)
    for start in range(0, len(chunk), 400):
        rows = await session.execute(select(MenuItem.id, MenuItem.retailer_id).where(
            func.lower(MenuItem.retailer_id).in_(chunk[start:start + 400])))
        found.update({retailer_id.lower(): item_id for item_id, retailer_id in rows})
    return found


# --- 2.2 item toggle ------------------------------------------------------------------------
@router.post("/item-status")
async def item_status(request: Request, session: AsyncSession = Depends(get_session)):
    return await _serve(request, session, "item-status", _items, retry=True)


async def _items(session: AsyncSession, body: dict) -> Answer:
    code = checks.ident(body.get("restId"), 60)
    if not code:
        return Answer(400, "restId is missing.")
    codes, addons = checks.ids(body.get("items")), checks.ids(body.get("addOns"))
    if codes is None or addons is None:
        return Answer(400, "items and addOns must be lists of item codes.", store=code)
    in_stock = body.get("inStock")
    if not isinstance(in_stock, bool):
        return Answer(400, "inStock must be true or false.", store=code)
    wanted = codes + addons
    if not wanted:
        return Answer(400, "No item codes were given.", store=code)
    outlet = await _outlet(session, code)
    if outlet is None:
        return _unknown_store(code)
    async with _lock(code):
        store = await _store(session, outlet, code)
        rows = {row.code_key: row for row in (await session.execute(select(PosStoreItem).where(
            PosStoreItem.store_id == store.id,
            PosStoreItem.code_key.in_({c.lower() for c in wanted})))).scalars()}
        unknown = []
        for item_code in wanted:
            row = rows.get(item_code.lower())
            if row is None:
                unknown.append(checks.problem("item", item_code, "not in this store's menu"))
            else:
                row.in_stock = in_stock
        await session.commit()
    return Answer(200, "Item status updated", data=unknown, store=code, details={
        "in_stock": in_stock, "changed": len(wanted) - len(unknown), "unknown": len(unknown)})


# --- 2.3 store toggle -----------------------------------------------------------------------
@router.post("/store-status")
async def store_status(request: Request, session: AsyncSession = Depends(get_session)):
    return await _serve(request, session, "store-status", _store_status, retry=True)


async def _store_status(session: AsyncSession, body: dict) -> Answer:
    code = checks.ident(body.get("restId"), 60)
    if not code:
        return Answer(400, "restId is missing.")
    enabled = body.get("orderingEnabled")
    if not isinstance(enabled, bool):
        return Answer(400, "orderingEnabled must be true or false.", store=code)
    outlet = await _outlet(session, code)
    if outlet is None:
        return _unknown_store(code)
    store = await _store(session, outlet, code)
    store.ordering_enabled, store.status_at = enabled, _now()
    details = {"ordering_enabled": enabled}
    if settings.pos_kitchen_sync_on:
        # Kitchens follow the POS (Settings page): on or off, as the Kitchens page's switch.
        details["kitchen"] = await stores.follow_store(session, outlet, enabled)
    return Answer(200, "Store status updated", store=code, details=details)


# --- 2.4 operating hours --------------------------------------------------------------------
@router.post("/store-operating-hours")
async def operating_hours(request: Request, session: AsyncSession = Depends(get_session)):
    return await _serve(request, session, "store-operating-hours", _hours, retry=True)


async def _hours(session: AsyncSession, body: dict) -> Answer:
    code = checks.ident(body.get("storeId") or body.get("restId"), 60)
    if not code:
        return Answer(400, "storeId is missing.")
    timings = body.get("timings")
    if not isinstance(timings, dict):
        return Answer(400, "timings must be an object with days.", store=code)
    outlet = await _outlet(session, code)
    if outlet is None:
        return _unknown_store(code)
    week, errors = checks.hours(timings.get("days"))
    if errors:
        return Answer(422, f"Operating hours rejected: {len(errors)} problem(s)", data=errors,
                      store=code)
    store = await _store(session, outlet, code)
    store.operating_hours, store.hours_at = week, _now()
    return Answer(200, "Operating hours updated", store=code,
                  details={"open_days": sum(1 for slots in week.values() if slots)})


# --- 2.5 order status, restaurant side ------------------------------------------------------
@router.post("/order-status")
async def order_status(request: Request, session: AsyncSession = Depends(get_session)):
    return await _serve(request, session, "order-status", _order_status)


async def _order_status(session: AsyncSession, body: dict) -> Answer:
    number = checks.ident(body.get("orderId"), 40).upper()
    code = checks.ident(body.get("restId"), 60)
    status = checks.text(body.get("status"), 40).upper()
    if not number or not code:
        return Answer(400, "orderId and restId are required.", store=code or None,
                      order=number or None)
    if status not in checks.ORDER_STATUSES:
        return Answer(400, "status must be one of " + ", ".join(checks.ORDER_STATUSES) + ".",
                      store=code, order=number)
    reason = checks.text(body.get("reason"), 300) or None
    order = (await session.execute(select(Order).where(
        func.upper(Order.order_number) == number))).scalar_one_or_none()
    if order is None or order.payment_status != PaymentStatus.PAID:
        return Answer(404, f"Unknown order: {number}", store=code, order=number)
    outlet = await session.get(Outlet, order.outlet_id) if order.outlet_id else None
    if outlet is None or not stores.names(outlet, code):
        return Answer(404, f"Order {number} is not an order of store {code}", store=code,
                      order=number)

    def answer(http: int, message: str) -> Answer:
        return Answer(http, message, store=code, order=number, order_status=status,
                      details={"reason": reason, "our_stage": order.stage} if reason
                      else {"our_stage": order.stage})

    last = await _last_status(session, number)
    if order.stage in CANCELLED_STAGES or last == "RESTAURANT_CANCELLED":
        if status == "RESTAURANT_CANCELLED":
            return answer(200, "Order status already up to date")
        return answer(409, f"{number} is cancelled")
    if order.stage in GONE_STAGES:
        if status == "RESTAURANT_CANCELLED":
            where = "delivered" if order.stage == OrderStage.DELIVERED else "out for delivery"
            return answer(409, f"{number} is {where}: it cannot be cancelled now")
        return answer(200, "Order status already up to date")
    if status == last or (status == "RESTAURANT_ACCEPTED" and last == "FOOD_READY"):
        return answer(200, "Order status already up to date")
    if not live.enabled():
        return answer(200, "Order status recorded")
    return await _apply(session, order, status, reason, answer)


async def _apply(session: AsyncSession, order: Order, status: str, reason: str | None,
                 answer) -> Answer:
    """POS mode: the kitchen's status acts on the order, as our own buttons do.

        RESTAURANT_ACCEPTED   recorded: the kitchen is preparing it
        FOOD_READY            Mark ready: a Shiprocket rider is booked and the
                              customer told the food is ready
        RESTAURANT_CANCELLED  cancelled, any rider released, the customer told
                              and refunded in full

    What the POS sent is not sent back to it (live.from_pos)."""
    from app.services import order_updates
    from app.services import orders as order_service

    order.pos_status, order.pos_status_at = status, _now()
    done = "recorded"
    with live.from_pos():
        if status in ("RESTAURANT_ACCEPTED", "FOOD_READY") and order.stage == OrderStage.PAID_SLOT_BOOKED:
            order_service.set_stage(order, OrderStage.SENT_TO_KITCHEN)
        if status == "FOOD_READY":
            done = (await order_updates.mark_ready(session, order)).message
        elif status == "RESTAURANT_CANCELLED":
            done = await live.cancel_by_restaurant(session, order, reason)
    await session.flush()
    result = answer(200, "Order status updated")
    result.details["done"] = done[:300]
    log.info("pos_order_status_applied", order_number=order.order_number, status=status, done=done)
    return result


async def _last_status(session: AsyncSession, number: str) -> str | None:
    """The last order status the POS sent for this order that we took."""
    return (await session.execute(
        select(PosCall.status).where(PosCall.endpoint == "order-status",
                                     PosCall.order_number == number,
                                     PosCall.http_status == 200,
                                     PosCall.status.is_not(None))
        .order_by(PosCall.at.desc()).limit(1))).scalar_one_or_none()
