"""Sweet & Snacks' money and dates.

Money: a snack box is priced from the menu (pack price x quantity). A cycle
is the box once per delivery, less the subscription discount (never on a
one-time order), less a coupon and loyalty points, plus the delivery fee per
delivery (free when the box reaches free_delivery_above). Menu prices
include tax.

Dates: a subscription comes in chosen weeks of the month ([1, 3]: the 1st
and 3rd week) on the business's delivery weekday. A cycle is the next
deliveries_per_cycle of those days; the next cycle starts after the last
one. Each cycle's review reminder and cutoff count back from its first day.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from app.party.rules import money, show  # noqa: F401 - the same ₹ formatting as Party Orders
from app.snacks import content as c
from app.snacks.config import SnacksConfig
from app.snacks.menu import SnackMenu

ZERO = Decimal("0.00")
QUANTITY_MAX = 50
LINES_MAX = 40


# --- the box ------------------------------------------------------------------------
def price_items(menu: SnackMenu, raw: list[dict]) -> tuple[list[dict], list[str]]:
    """The box as the browser sent it ([{product_id, pack, quantity}]) priced
    from the menu: [{product_id, pack, name, pack_label, category, quantity,
    unit_price, ppp}], and what was left out (no longer on the menu)."""
    lines: dict[tuple[str, str], dict] = {}
    gone: list[str] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        product = menu.product(str(item.get("product_id") or ""))
        pack = product.pack(str(item.get("pack") or "")) if product else None
        try:
            quantity = int(item.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        if quantity <= 0:
            continue
        if product is None or pack is None or not product.on_menu:
            gone.append(str(item.get("name") or item.get("product_id") or "an item"))
            continue
        key = (product.id, pack.id)
        line = lines.get(key) or {
            "product_id": product.id, "pack": pack.id, "name": product.name,
            "pack_label": pack.label, "category": product.category, "quantity": 0,
            "unit_price": str(money(pack.price)), "ppp": str(money(pack.ppp))}
        line["quantity"] = min(QUANTITY_MAX, line["quantity"] + quantity)
        lines[key] = line
        if len(lines) >= LINES_MAX:
            break
    return list(lines.values()), gone


def box_total(items: list[dict]) -> Decimal:
    return money(sum(money(i.get("unit_price")) * int(i.get("quantity") or 0)
                     for i in items or []))


def kitchen_total(items: list[dict]) -> Decimal:
    return money(sum(money(i.get("ppp")) * int(i.get("quantity") or 0) for i in items or []))


def line_text(item: dict) -> str:
    total = money(item.get("unit_price")) * int(item.get("quantity") or 0)
    return f"{item['name']} {item.get('pack_label') or ''} × {item['quantity']} - {show(total)}"


def box_text(items: list[dict]) -> str:
    if not items:
        return "Your snack box is empty."
    return "\n".join("• " + line_text(i) for i in items)


# --- the bill ------------------------------------------------------------------------
@dataclass
class Bill:
    box_total: Decimal = ZERO
    deliveries: int = 1
    subtotal: Decimal = ZERO
    plan_discount: Decimal = ZERO
    plan_percent: Decimal = ZERO
    discount: Decimal = ZERO
    promo_code: str | None = None
    promo_title: str | None = None
    points_used: int = 0
    points_value: Decimal = ZERO
    fee_each: Decimal = ZERO
    delivery_fee: Decimal = ZERO
    total: Decimal = ZERO
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"box_total": show(self.box_total), "deliveries": self.deliveries,
                "subtotal": show(self.subtotal), "plan_discount": show(self.plan_discount),
                "plan_percent": str(self.plan_percent.normalize()) if self.plan_percent else "",
                "has_plan_discount": self.plan_discount > 0,
                "discount": show(self.discount), "has_discount": self.discount > 0,
                "promo_code": self.promo_code or "", "promo_title": self.promo_title or "",
                "points_used": self.points_used, "points_value": show(self.points_value),
                "fee_each": show(self.fee_each), "delivery_fee": show(self.delivery_fee),
                "free_delivery": self.delivery_fee == 0, "total": show(self.total),
                "total_raw": str(self.total), "problems": self.problems}


def bill(cfg: SnacksConfig, kind: str | None, items: list[dict], deliveries: int, *,
         coupon: Decimal = ZERO, free_delivery: bool = False, promo_code: str | None = None,
         promo_title: str | None = None, points_used: int = 0,
         points_value: Decimal = ZERO) -> Bill:
    """A cycle's bill (one delivery for a one-time order)."""
    deliveries = max(1, int(deliveries or 1))
    box = box_total(items)
    subtotal = money(box * deliveries)
    percent = cfg.subscription_discount_percent if kind == c.SUBSCRIPTION else ZERO
    plan_discount = money(subtotal * percent / 100) if percent else ZERO
    after = subtotal - plan_discount
    coupon = min(money(coupon), after)
    points_value = min(money(points_value), after - coupon)
    fee_each = ZERO if free_delivery or (
        cfg.free_delivery_above and box >= cfg.free_delivery_above) else money(cfg.delivery_fee)
    fee = money(fee_each * deliveries)
    total = money(after - coupon - points_value + fee)
    problems = []
    if not items:
        problems.append("Add at least one snack to your box.")
    elif cfg.min_box_value and box < cfg.min_box_value:
        problems.append(f"The snack box needs at least {show(cfg.min_box_value)} of snacks "
                        f"(now {show(box)}).")
    return Bill(box_total=box, deliveries=deliveries, subtotal=subtotal,
                plan_discount=plan_discount, plan_percent=percent, discount=coupon,
                promo_code=promo_code if coupon > 0 or free_delivery else None,
                promo_title=promo_title if coupon > 0 or free_delivery else None,
                points_used=points_used if points_value > 0 else 0,
                points_value=points_value, fee_each=fee_each, delivery_fee=fee, total=total,
                problems=problems)


def summary(items: list[dict], b: Bill, *, kind: str | None) -> str:
    """The bill in a WhatsApp message."""
    rows = [box_text(items)]
    if kind == c.SUBSCRIPTION and b.deliveries > 1:
        rows.append(f"\nBox: {show(b.box_total)} × {b.deliveries} deliveries = {show(b.subtotal)}")
    else:
        rows.append(f"\nSnacks: {show(b.subtotal)}")
    if b.plan_discount > 0:
        rows.append(f"Subscription discount ({b.plan_percent.normalize()}%): "
                    f"-{show(b.plan_discount)}")
    if b.discount > 0:
        rows.append(f"Coupon {b.promo_code or ''}: -{show(b.discount)}".replace("  ", " "))
    if b.points_value > 0:
        rows.append(f"Points ({b.points_used}): -{show(b.points_value)}")
    rows.append("Delivery fee: " + ("Free" if b.delivery_fee == 0 else show(b.delivery_fee)))
    return "\n".join(rows)


# --- the dates -----------------------------------------------------------------------
def nth_weekday(year: int, month: int, week: int, weekday: int) -> date:
    """The `week`th `weekday` of the month: week 1 is the first one."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (week - 1))


def delivery_days(weeks: list[int], weekday: int, after: date, count: int) -> list[date]:
    """The next `count` delivery days on or after `after`."""
    weeks = sorted({int(w) for w in weeks if 1 <= int(w) <= 4}) or [1]
    found: list[date] = []
    year, month = after.year, after.month
    for _ in range(24):
        for week in weeks:
            day = nth_weekday(year, month, week, weekday)
            if day >= after:
                found.append(day)
                if len(found) >= count:
                    return found
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return found


def default_weeks(deliveries: int) -> list[int]:
    return {1: [1], 2: [1, 3], 3: [1, 2, 3]}.get(deliveries, [1, 2, 3, 4])


def first_day(cfg: SnacksConfig, today: date) -> date:
    return today + timedelta(days=cfg.min_lead_days)


def review_on(cfg: SnacksConfig, starts: date) -> date:
    return starts - timedelta(days=cfg.review_days_before)


def cutoff_on(cfg: SnacksConfig, starts: date) -> date:
    return starts - timedelta(days=cfg.cutoff_days_before)


def one_time_days(cfg: SnacksConfig, today: date) -> list[date]:
    start = first_day(cfg, today)
    return [start + timedelta(days=i) for i in range(cfg.one_time_days)]


def day(value: date | str | None) -> str:
    """"Sat 3 Jan"."""
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value[:10])
        except ValueError:
            return value
    return value.strftime("%a %d %b").replace(" 0", " ") if value else ""


def long_day(value: date | None) -> str:
    return value.strftime("%a %d %b %Y").replace(" 0", " ") if value else ""


def schedule_text(weeks: list[int], weekday: int | None, slot: str | None) -> str:
    """"1st & 3rd week, Saturday · Evening 6 - 9 PM"."""
    names = [c.WEEK_NAMES.get(int(w), "") for w in sorted(weeks or [])]
    short = [n.replace(" week", "") for n in names if n]
    named = (", ".join(short[:-1]) + " & " + short[-1]) if len(short) > 1 else "".join(short)
    text = (f"{named} week" if named else "")
    if weekday is not None:
        text += (", " if text else "") + c.WEEKDAYS[int(weekday) % 7]
    if slot:
        text += f" · {slot}"
    return text
