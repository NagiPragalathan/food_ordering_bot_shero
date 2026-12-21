"""Location and serviceability (steps 9-10).

The spec's step 11 ("pick a nearby outlet") is done for the customer: the
customer's location is measured against every kitchen, and the nearest one
that delivers there is chosen (services/kitchen.check_service).
"""

from __future__ import annotations

from app.core import locale
from app.core.logging import get_logger
from app.db.models import ConversationStep, LeadStage
from app.services import kitchen as kitchen_service
from app.services.conversation import prompts as p
from app.services.conversation.context import FlowContext
from app.services.conversation.validators import clean_postal_code
from app.services.crm_sync import push_details

log = get_logger(__name__)


PIN_SHARED = "pin_shared"   # this conversation's point came from a shared WhatsApp pin


def _has_exact_pin(ctx: FlowContext) -> bool:
    return ctx.event.latitude is not None and ctx.event.longitude is not None


async def request_or_resume(ctx: FlowContext) -> None:
    """Step 9: ask for a location, unless Check Availability already got one.

    DST India (locale.map_pin_required) reuses only a shared pin: a typed PIN
    code checked availability, but its point is the area's centre, not the
    door the rider must find.
    """
    exact_needed = locale.map_pin_required()
    if (ctx.customer.latitude is not None and ctx.customer.longitude is not None
            and (not exact_needed or ctx.get(PIN_SHARED))):
        log.info("location_reused_from_availability_check",
                 customer_id=str(ctx.customer.id))
        await confirm_service(ctx)
        return

    await ctx.request_location(p.ASK_EXACT_PIN if exact_needed else p.ASK_LOCATION)
    ctx.goto(ConversationStep.AWAIT_LOCATION)


async def handle_location(ctx: FlowContext) -> None:
    """Parse the pin or ZIP, re-asking if it cannot be read."""
    if locale.map_pin_required() and not _has_exact_pin(ctx):
        await ctx.request_location(p.ASK_EXACT_PIN)
        return
    ctx.put(**{PIN_SHARED: _has_exact_pin(ctx)})
    postal_code = clean_postal_code(ctx.text)
    point = await kitchen_service.resolve_location(
        latitude=ctx.event.latitude,
        longitude=ctx.event.longitude,
        postal_code=postal_code,
    )
    if point is None:
        await ctx.reply_text(p.LOCATION_UNREADABLE)
        return

    ctx.customer.latitude = point.latitude
    ctx.customer.longitude = point.longitude
    if point.postal_code:
        ctx.customer.postal_code = point.postal_code
    ctx.put(postal_code=point.postal_code, city=point.city, state=point.state)

    await confirm_service(ctx)


async def confirm_service(ctx: FlowContext) -> None:
    """Step 10: serviceable or not. Serviceable moves straight to step 12."""
    from app.services.conversation.handlers import delivery

    point = await kitchen_service.resolve_location(
        latitude=ctx.customer.latitude, longitude=ctx.customer.longitude
    )
    check = await kitchen_service.check_service(
        ctx.session, point, require_capacity=True, postal_code=ctx.customer.postal_code
    )

    if not check.is_serviceable:
        log.info("not_serviceable", reason=check.reason)
        await ctx.reply_text(check.reason if not check.kitchen_name else p.NOT_SERVICEABLE)
        if check.kitchen_name:
            await ctx.set_stage(LeadStage.NOT_SERVICEABLE)
        ctx.goto(ConversationStep.COMPLETED)
        return

    kitchen = check.kitchen
    if kitchen is None:
        await ctx.reply_text(p.NO_KITCHEN)
        ctx.goto(ConversationStep.COMPLETED)
        return

    ctx.customer.preferred_outlet_id = kitchen.id
    if check.distance_km is not None:
        ctx.customer.distance_km = check.distance_km
    ctx.put(outlet_id=str(kitchen.id), outlet_name=kitchen.name,
            distance_km=check.distance_km)

    # The spec's "Outlet Selected" stage: the nearest kitchen is locked in.
    await ctx.set_stage(LeadStage.OUTLET_SELECTED)
    await push_details(ctx.customer, outlet_name=kitchen.name,
                       distance_km=check.distance_km)

    await ctx.reply_text(p.SERVICEABLE_CONFIRMED)

    # Reset the question cursor so every order collects fresh details.
    delivery.start_details(ctx)
    await delivery.ask_next_detail(ctx)
