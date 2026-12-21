"""Checking what the Shero POS sends, as agreed in the channel document.

Each check returns what it could read and a list of problems, one per
resource, in the shape the POS shows its admins:

    {"type": "item", "resourceId": "ITM1001", "reason": "price must be a number of 0 or more"}

Nothing here touches the database.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

FOOD_TYPES = ("veg", "non veg", "egg", "vegan")
DAYS = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu",
        "friday": "fri", "saturday": "sat", "sunday": "sun"}
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ORDER_STATUSES = ("RESTAURANT_ACCEPTED", "FOOD_READY", "RESTAURANT_CANCELLED")
NAME_MIN, NAME_MAX = 3, 75
DEFAULT_PREP_MINUTES = 30


def problem(kind: str, resource, reason: str) -> dict:
    return {"type": kind, "resourceId": str(resource), "reason": reason}


def text(value, limit: int = 300) -> str:
    """A value as tidy text: spaces collapsed, cut to `limit`."""
    if value is None or isinstance(value, (dict, list)):
        return ""
    return " ".join(str(value).split())[:limit]


def ident(value, limit: int = 120) -> str:
    """An id or code: a string or a whole number, never a boolean."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()[:limit]
    return ""


def number(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def whole(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def ids(value) -> list[str] | None:
    """A list of ids, or None when it is not a list."""
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    return [ident(v) for v in value if ident(v)]


# --- hours ---------------------------------------------------------------------------------
def hours(days, where: str = "timings") -> tuple[dict[str, list[list[str]]], list[dict]]:
    """A week of {"day": "Monday", "slots": [{"startTime", "endTime"}]} as our
    {"mon": [["11:00", "15:00"]], ...}. A day left out is closed."""
    week: dict[str, list[list[str]]] = {short: [] for short in DAYS.values()}
    errors: list[dict] = []
    if not isinstance(days, list):
        return week, [problem("timing", where, "days must be a list")]
    seen: set[str] = set()
    for entry in days:
        if not isinstance(entry, dict):
            errors.append(problem("timing", where, "each day must be an object"))
            continue
        name = text(entry.get("day"), 20)
        short = DAYS.get(name.lower())
        if short is None:
            errors.append(problem("timing", name or where, "day must be Monday to Sunday"))
            continue
        if short in seen:
            errors.append(problem("timing", name, "this day appears twice"))
            continue
        seen.add(short)
        slots = entry.get("slots")
        if slots is None:
            slots = []
        if not isinstance(slots, list):
            errors.append(problem("timing", name, "slots must be a list"))
            continue
        for slot in slots:
            start = text(slot.get("startTime"), 10) if isinstance(slot, dict) else ""
            end = text(slot.get("endTime"), 10) if isinstance(slot, dict) else ""
            if not (TIME.match(start) and TIME.match(end)):
                errors.append(problem("timing", name, "startTime and endTime must be HH:mm, "
                                                      f"24-hour (got {start or '?'}-{end or '?'})"))
            elif end <= start:
                errors.append(problem("timing", name, f"the slot {start}-{end} does not end "
                                                      "after it starts"))
            else:
                week[short].append([start, end])
        week[short].sort()
    return week, errors


# --- the menu push --------------------------------------------------------------------------
def _list(body: dict, key: str, errors: list[dict]) -> list:
    value = body.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(problem("menu", key, f"{key} must be a list"))
        return []
    return value


def menu(body: dict) -> tuple[dict, list[dict], list[dict]]:
    """A store's full menu: (what we keep, problems, items accepted but not offered).

    Any problem rejects the whole push; "not offered" ones do not."""
    errors: list[dict] = []
    restaurant = body.get("restaurant") if isinstance(body.get("restaurant"), dict) else {}

    prep = restaurant.get("minPrepTime", DEFAULT_PREP_MINUTES)
    prep_minutes = whole(prep)
    if prep_minutes is None or prep_minutes < 0:
        errors.append(problem("restaurant", ident(restaurant.get("id")) or "restaurant",
                              "minPrepTime must be a whole number of minutes, 0 or more"))

    # Taxes and charges, which items point to.
    bill = body.get("billComponents")
    if bill is None:
        bill = {}
    if not isinstance(bill, dict):
        errors.append(problem("menu", "billComponents", "billComponents must be an object"))
        bill = {}
    taxes, charges = {}, {}
    for tax in _list(bill, "taxes", errors):
        tid = ident(tax.get("id"), 60) if isinstance(tax, dict) else ""
        rate = number(tax.get("value")) if isinstance(tax, dict) else None
        if not tid:
            errors.append(problem("tax", "?", "id is missing"))
        elif tid in taxes:
            errors.append(problem("tax", tid, "this id appears twice"))
        elif rate is None or not 0 <= rate <= 100:
            errors.append(problem("tax", tid, "value must be a rate in percent, 0 to 100"))
        else:
            taxes[tid] = {"id": tid, "name": text(tax.get("name"), 60) or tid, "value": str(rate)}
    for charge in _list(bill, "charges", errors):
        cid = ident(charge.get("id"), 60) if isinstance(charge, dict) else ""
        amount = number(charge.get("value")) if isinstance(charge, dict) else None
        kind = text(charge.get("type"), 20).upper() if isinstance(charge, dict) else ""
        if not cid:
            errors.append(problem("charge", "?", "id is missing"))
        elif cid in charges:
            errors.append(problem("charge", cid, "this id appears twice"))
        elif kind != "FIXED":
            errors.append(problem("charge", cid, "type must be FIXED"))
        elif amount is None or amount < 0:
            errors.append(problem("charge", cid, "value must be an amount in INR, 0 or more"))
        else:
            charges[cid] = {"id": cid, "name": text(charge.get("name"), 60) or cid,
                            "value": str(amount), "type": kind,
                            "taxes": ids(charge.get("taxes")) or []}

    categories: dict[str, dict] = {}
    for index, category in enumerate(_list(body, "categories", errors), start=1):
        cid = ident(category.get("id"), 60) if isinstance(category, dict) else ""
        name = text(category.get("name"), 120) if isinstance(category, dict) else ""
        if not cid:
            errors.append(problem("category", f"#{index}", "id is missing"))
        elif cid in categories:
            errors.append(problem("category", cid, "this id appears twice"))
        elif not name:
            errors.append(problem("category", cid, "name is missing"))
        else:
            categories[cid] = {"id": cid, "name": name,
                               "sortOrder": whole(category.get("sortOrder")) or 0}

    # Add-on groups: kept only to know which items need one.
    needs: dict[str, int] = {}
    for group in _list(body, "addonGroups", errors):
        gid = ident(group.get("id"), 60) if isinstance(group, dict) else ""
        if not gid:
            errors.append(problem("addonGroup", "?", "id is missing"))
            continue
        minimum = whole(group.get("minimumNeeded", 0))
        if minimum is None or minimum < 0:
            errors.append(problem("addonGroup", gid, "minimumNeeded must be a whole number, 0 or more"))
            continue
        needs[gid] = minimum

    # The store's hours: the timings entry the restaurant points to.
    week, wanted = None, ident(restaurant.get("timings"), 60)
    timings = _list(body, "timings", errors)
    for entry in timings:
        if not isinstance(entry, dict):
            continue
        if ident(entry.get("id"), 60) == wanted or (not wanted and len(timings) == 1):
            week, problems = hours(entry.get("days"), wanted or "timings")
            errors.extend(problems)
            break
    else:
        if wanted:
            errors.append(problem("restaurant", ident(restaurant.get("id")) or "restaurant",
                                  f"timings is {wanted}, which is not in timings[]"))

    items, skipped, seen = [], [], set()
    for index, item in enumerate(_list(body, "items", errors), start=1):
        if not isinstance(item, dict):
            errors.append(problem("item", f"#{index}", "each item must be an object"))
            continue
        code = ident(item.get("id"))
        if not code:
            errors.append(problem("item", f"#{index}", "id is missing"))
            continue
        if code.lower() in seen:
            errors.append(problem("item", code, "this id appears twice"))
            continue
        seen.add(code.lower())
        bad = []
        name = text(item.get("name"), 200)
        if not NAME_MIN <= len(name) <= NAME_MAX:
            bad.append(f"name must be {NAME_MIN} to {NAME_MAX} characters")
        price = number(item.get("price"))
        if price is None or price < 0:
            bad.append("price must be a number of 0 or more")
        if not isinstance(item.get("inStock"), bool):
            bad.append("inStock must be true or false")
        food = text(item.get("foodType"), 20).lower()
        if food not in FOOD_TYPES:
            bad.append("foodType must be veg, non veg, egg or vegan")
        category = ident(item.get("categoryId"), 60)
        if category not in categories:
            bad.append(f"categoryId {category or '(missing)'} is not in categories[]")
        groups = ids(item.get("addOnGroupIds"))
        if groups is None:
            bad.append("addOnGroupIds must be a list")
            groups = []
        bad += [f"add-on group {g} is not in addonGroups[]" for g in groups if g not in needs]
        parts = item.get("billComponents") if isinstance(item.get("billComponents"), dict) else {}
        tax_ids, charge_ids = ids(parts.get("taxIds")), ids(parts.get("charges"))
        if tax_ids is None or charge_ids is None:
            bad.append("billComponents.taxIds and .charges must be lists")
            tax_ids, charge_ids = tax_ids or [], charge_ids or []
        bad += [f"tax {t} is not in billComponents.taxes" for t in tax_ids if t not in taxes]
        bad += [f"charge {c} is not in billComponents.charges" for c in charge_ids if c not in charges]
        if bad:
            errors += [problem("item", code, reason) for reason in bad]
            continue
        modes = item.get("fulfillmentModes")
        for_delivery = modes is None or (isinstance(modes, list)
                                         and "delivery" in [text(m).lower() for m in modes])
        reason = None
        if any(needs.get(g, 0) > 0 for g in groups):
            reason = "not offered: needs an add-on"
        elif not for_delivery:
            reason = "not offered: not for delivery"
        if reason:
            skipped.append(problem("item", code, reason))
        image = text(item.get("imageUrl"), 500)
        items.append({"code": code, "name": name, "price": price.quantize(Decimal("0.01")),
                      "in_stock": item["inStock"], "food_type": food, "category_id": category,
                      "tax_ids": tax_ids, "charge_ids": charge_ids, "offered": reason is None,
                      "not_offered_reason": reason, "sort_order": whole(item.get("sortOrder")) or 0,
                      "description": text(item.get("description"), 500) or None,
                      # Only a secure link: the ordering page is served over https.
                      "image_url": image if image.lower().startswith("https://") else None})

    kept = {"cuisine": text(restaurant.get("cuisine"), 60) or None,
            "min_prep_minutes": prep_minutes,
            "categories": sorted(categories.values(), key=lambda c: (c["sortOrder"], c["name"])),
            "bill_components": {"taxes": list(taxes.values()), "charges": list(charges.values())},
            "hours": week, "items": items}
    return kept, errors, skipped
