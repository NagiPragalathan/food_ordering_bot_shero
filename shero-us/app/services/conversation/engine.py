"""The conversation dispatcher.

One entry point, `handle_event`, which every inbound WhatsApp message goes
through:

    dedupe -> load customer/conversation -> global intents -> step handler

Routing is a table rather than a chain of ifs, so the flow in
`docs/conversation-flow.md` can be read straight off `STEP_HANDLERS`.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BotFlowError, IntegrationError
from app.core.logging import get_logger
from app.db.models import ConversationStep, InboundMessage, PaymentStatus
from app.schemas.inbound import InboundEvent, InboundKind
from app.services import capi
from app.services.conversation import prompts as p
from app.services.conversation.context import FlowContext
from app.services.conversation.handlers import (
    checkout,
    coupons,
    delivery,
    feedback,
    location,
    menu,
    onboarding,
    order_changes,
)
from app.services import crm_sync, customers, ops_webhooks, orders, promotions
from app.services.customers import get_or_create_conversation, get_or_create_customer

log = get_logger(__name__)


# Steps whose answer is free text, where a word like "hi" or "help" is data,
# not a command. Global keyword intents are suppressed here so a customer
# living on "Help Street" can still give their address.
FREE_TEXT_STEPS = {
    ConversationStep.AWAIT_NAME,
    ConversationStep.AWAIT_EMAIL,
    ConversationStep.AWAIT_ADDRESS,
    ConversationStep.AWAIT_APARTMENT,
    ConversationStep.AWAIT_INSTRUCTIONS,
    ConversationStep.AWAIT_CONTACT_NUMBER,
    ConversationStep.AWAIT_LOCATION,
    ConversationStep.AWAIT_AVAILABILITY_LOCATION,
    # A bare number, where "no" or "start" would be a mis-read.
    ConversationStep.AWAIT_QUANTITY,
}

STEP_HANDLERS = {
    ConversationStep.START: onboarding.start,
    ConversationStep.AWAIT_NAME: onboarding.handle_name,
    ConversationStep.AWAIT_EMAIL: onboarding.handle_email,
    ConversationStep.MAIN_MENU: onboarding.handle_main_menu,
    ConversationStep.CUISINE_MENU: menu.handle_cuisine_menu,
    ConversationStep.AWAIT_FOOD_TYPE: menu.handle_food_type,
    ConversationStep.AWAIT_AVAILABILITY_LOCATION: menu.handle_availability_location,
    ConversationStep.BROWSING_CATEGORIES: menu.handle_categories,
    ConversationStep.BROWSING_ITEMS: menu.handle_items,
    ConversationStep.AWAIT_QUANTITY: menu.handle_quantity,
    ConversationStep.CART_REVIEW: menu.handle_cart_review,
    ConversationStep.AWAIT_LOCATION: location.handle_location,
    ConversationStep.AWAIT_ADDRESS: delivery.handle_address,
    ConversationStep.AWAIT_APARTMENT: delivery.handle_apartment,
    ConversationStep.AWAIT_INSTRUCTIONS: delivery.handle_instructions,
    ConversationStep.AWAIT_CONTACT_NUMBER: delivery.handle_contact_number,
    ConversationStep.AWAIT_SLOT_CHOICE: delivery.handle_slot_choice,
    ConversationStep.AWAIT_SUMMARY_CONFIRM: checkout.handle_summary_choice,
    ConversationStep.AWAIT_FEEDBACK: feedback.handle_feedback,
    ConversationStep.AWAIT_FEEDBACK_COMMENT: feedback.handle_comment,
}


async def handle_event(session: AsyncSession, event: InboundEvent, *,
                       fresh_start: bool = False, reply: str = "",
                       claimed: bool = False) -> bool:
    """Process one inbound message. Returns False if it was ignored.

    `fresh_start`: the message is a trigger keyword (services/reply_triggers)
    on a chat the bot is not in the middle of, so it starts from the welcome
    rather than being read as the answer to an old question.

    `reply`: which welcome messages that trigger asked for (reply_triggers.
    REPLIES). Kept on the chat, so it still applies after a new customer
    gives their name and email.

    `claimed`: the webhook already recorded the message id (claim_message).
    """
    if not event.is_actionable:
        log.info("inbound_ignored", reason="not actionable",
                 kind=str(event.kind), raw_keys=list(event.raw)[:8])
        return False

    if not claimed and not await claim_message(session, event):
        return False

    # The message that carried the ad, when it is not this one: Gallabox's
    # own bot answered the click and this is the tap on its menu.
    click = event if event.referral else (await earlier_ad_click(session, event) or event)
    customer, _created = await get_or_create_customer(
        session,
        event.whatsapp_number,
        ad_id=click.ad_id or None,
        campaign_id=click.campaign_id or None,
        referral_payload=click.referral,
    )
    # The WhatsApp profile name is deliberately not used as the customer's
    # name: many people leave it as a nickname, an emoji or a business name
    # ("Nagipragalathan :)"). Taking it also made the bot skip the name
    # question. The name is always the one the customer types at step 3.
    # The profile name is kept in a field of its own, and in Zoho.
    await _note_profile_name(customer, event.contact_name, is_new=_created)
    # Meta Conversions API (services/capi.py): a message from an ad carries
    # the click id. Kept with the customer; their first is a lead.
    clid = capi.note_click(customer, click.referral)
    # A new customer, or one just matched to the ad they came from
    # (customers.attribute_ad). Recorded once per customer (the event id).
    if clid and (_created or customer.lead_source == "Meta Ad" and customer.ad_id == (click.ad_id or None)):
        await capi.record(session, capi.LEAD, f"lead:{customer.id}", clid)
    ops_webhooks.customer_event(session, customer, ops_webhooks.MESSAGE_RECEIVED, {
        "message_id": event.message_id or None, "type": str(event.kind),
        "body": event.text or event.reply_title or None, "button_id": event.reply_id or None,
        "latitude": event.latitude, "longitude": event.longitude})

    conversation = await get_or_create_conversation(session, customer)
    if reply:
        conversation.set(welcome_reply=reply)
    ctx = FlowContext(session=session, customer=customer,
                      conversation=conversation, event=event)

    try:
        await _dispatch(ctx, fresh_start=fresh_start)
        await _never_silent(ctx)
    except BotFlowError as exc:
        # Expected flow failures carry a message written for the customer.
        log.info("flow_error", step=ctx.step, error=str(exc))
        await _safe_reply(ctx, exc.customer_message)
    except IntegrationError as exc:
        log.error("integration_error", step=ctx.step, service=exc.service,
                  error=str(exc))
        await _safe_reply(ctx, p.GENERIC_ERROR)
    except Exception:
        # Unexpected: log with a stack trace, but still say something rather
        # than leaving the customer staring at silence.
        log.exception("unhandled_flow_error", step=ctx.step)
        await _safe_reply(ctx, p.GENERIC_ERROR)

    return True


async def _dispatch(ctx: FlowContext, *, fresh_start: bool = False) -> None:
    """Route one event to the right handler."""
    # A native catalogue cart can still arrive if the Meta catalogue is ever
    # wired up alongside this menu; treat it as a checkout request.
    if ctx.event.kind is InboundKind.CART and ctx.event.cart_lines:
        await _adopt_native_cart(ctx)
        return

    if await _handle_global_intent(ctx):
        return

    if fresh_start:
        await onboarding.start(ctx)
        return

    step = _current_step(ctx)

    # A conversation already handed to a human stays with the human.
    if step is ConversationStep.HANDED_OVER:
        log.info("message_while_handed_over", customer_id=str(ctx.customer.id))
        return

    # A finished conversation restarts on the next message.
    if step in (ConversationStep.COMPLETED, ConversationStep.AWAIT_PAYMENT):
        await _resume(ctx, step)
        return

    # A voice note or photo mid-flow: nothing a step handler could read, so
    # say so and point back at the question. At START the welcome goes out
    # as usual - any first message deserves it.
    if ctx.event.kind is InboundKind.MEDIA and step is not ConversationStep.START:
        await ctx.reply_text(f"{p.MEDIA_NOT_SUPPORTED}\n\n{_hint(step)}")
        return

    handler = STEP_HANDLERS.get(step)
    if handler is None:
        log.warning("no_handler_for_step", step=str(step))
        await onboarding.start(ctx)
        return

    await handler(ctx)


async def _handle_global_intent(ctx: FlowContext) -> bool:
    """Keywords that work from anywhere. Returns True if one fired.

    Reads `choice` rather than `text` so a template's quick-reply button
    counts too: tapping "Order Now" arrives as a button payload, not as typed
    text, and would otherwise fall through to the step handler.
    """
    tapped = bool(ctx.event.reply_id)

    # Later / No / STOP in answer to a nudge (services/nudges/replies.py).
    # Never mid-order, where "no" answers the bot.
    from app.services.nudges import replies
    if await replies.handle(ctx):
        return True

    # Typed words are ambiguous while capturing free text - somebody living on
    # "Help Street" must be able to give their address. A tapped button is not
    # ambiguous, so it still works there.
    if not tapped and _current_step(ctx) in FREE_TEXT_STEPS:
        return False

    text = ctx.choice.lower().strip()
    if not text:
        return False

    if text in {"points", "rewards", "loyalty"}:
        from app.services import loyalty
        info = await loyalty.overview(ctx.session, ctx.customer.id)
        if not info["enabled"]:
            await ctx.reply_text("The loyalty program is currently paused.")
        else:
            await ctx.reply_text(f"{info['name']}: {info['balance']} available points. "
                                 f"{info['tier']}, {info['eligible_orders']} eligible orders. "
                                 f"One point is worth {info['currency']} {info['point_value']}. "
                                 "Use points on the ordering page, or type redeem 100 before choosing your delivery slot. Type redeem 0 to remove points.")
        return True
    if text.startswith("redeem "):
        value = text[7:].strip()
        if not value.isdigit() or int(value) > 1000000:
            await ctx.reply_text("Type redeem followed by a whole number of points, for example redeem 100.")
        elif ctx.step not in {str(ConversationStep.CART_REVIEW), str(ConversationStep.AWAIT_SLOT_CHOICE), str(ConversationStep.CUISINE_MENU), str(ConversationStep.BROWSING_CATEGORIES), str(ConversationStep.BROWSING_ITEMS)}:
            await ctx.reply_text("Choose points before selecting your delivery slot. For an existing payment link, use Change menu to release it first.")
        elif (int(value) and (code := promotions.stored_code(ctx.conversation))
              and not await coupons.stacks_with_points(ctx)):
            await ctx.reply_text(p.COUPON_NOT_WITH_POINTS.format(code=code, points=int(value)))
        else:
            ctx.put(loyalty_points=int(value))
            await ctx.reply_text(f"Requested {int(value)} loyalty points. Your balance and the reward rules will be checked in the order summary.")
        return True

    if text in p.AGENT_KEYWORDS:
        await onboarding.hand_over(ctx)
        return True

    # The order_summary template's buttons. Only for someone who has
    # details: the buttons only ever reach a customer who placed an order.
    if ctx.customer.has_details and text in p.CHANGE_MENU_KEYWORDS:
        await order_changes.change_menu(ctx)
        return True
    if ctx.customer.has_details and text in p.UPDATE_LOCATION_KEYWORDS:
        await order_changes.update_location(ctx)
        return True

    # "Get new link" button, or the expired page's prefilled message. Goes
    # through show_cuisines so ORDER_MODE still decides link vs chat menu.
    if text == p.NEW_LINK or text in p.NEW_LINK_KEYWORDS:
        if ctx.customer.has_details:
            await menu.show_cuisines(ctx)
        else:
            await onboarding.start(ctx)
        return True

    # The welcome's Continue on WhatsApp button, tapped from an older message:
    # straight on to ordering, as from the main menu.
    if text in p.CONTINUE_KEYWORDS:
        if ctx.customer.has_details:
            await menu.show_cuisines(ctx)
        else:
            await onboarding.start(ctx)
        return True

    if text in p.RESTART_KEYWORDS:
        # start() greets a known customer by name ("Welcome back, Asha!")
        # before the menu, and asks a new one for their name. Jumping
        # straight to the menu read as a cold reply to a "hi".
        await onboarding.start(ctx)
        return True

    # Last, so a built-in keyword always wins over a coupon of the same name.
    if not tapped and await coupons.handle(ctx, text):
        return True

    return False


async def _never_silent(ctx: FlowContext) -> None:
    """Catch-all: a message that got no reply at all gets a nudge.

    Every handler is meant to answer, but a stale button or an input a step
    did not anticipate can slip through every branch. The customer cannot
    tell that apart from a broken bot, so rather than trust each branch, the
    engine checks the one thing that matters - did we say anything?

    The one deliberate silence is a chat handed to a human: the agent answers
    there, and the bot talking over them would be worse.
    """
    step = _current_step(ctx)
    if ctx.sent or step is ConversationStep.HANDED_OVER:
        return

    log.warning("handler_sent_nothing", step=str(step), kind=str(ctx.event.kind),
                reply_id=ctx.event.reply_id)
    await ctx.reply_text(
        p.UNMATCHED_FREE_TEXT if step in FREE_TEXT_STEPS else p.FALLBACK)


def _hint(step: ConversationStep) -> str:
    """What to do instead, phrased for the step the customer is at."""
    if step in FREE_TEXT_STEPS or step is ConversationStep.AWAIT_FEEDBACK_COMMENT:
        return p.TYPE_YOUR_ANSWER
    return p.MEDIA_HINT


async def _resume(ctx: FlowContext, step: ConversationStep) -> None:
    """Handle a message that arrives after the flow has parked.

    While waiting on payment the customer may still want a human, or may be
    ready to start a new order; either way the bot should respond.
    """
    if step is ConversationStep.AWAIT_PAYMENT and await _latest_order_paid(ctx):
        # Paid, but the chat was never moved on (a payment from before that
        # was fixed): treat it as a finished order, not an open link.
        customers.advance(ctx.conversation, ConversationStep.COMPLETED)
        step = ConversationStep.COMPLETED
    if step is ConversationStep.AWAIT_PAYMENT:
        # Nudge rather than restart: their payment link is still live.
        await ctx.reply_text(
            "Your payment link is still open - tap Pay Now in the message above "
            "to finish your order, or type 'agent' if you need help."
        )
        return

    await onboarding.start(ctx)


async def _note_profile_name(customer, profile_name: str, *, is_new: bool) -> None:
    """Store the WhatsApp profile name; tell Zoho when it changed.

    A new customer's Lead is created with it, so only a change on an existing
    customer costs a Zoho call.
    """
    cleaned = " ".join((profile_name or "").split())[:120]
    if not cleaned or cleaned == customer.whatsapp_profile_name:
        return
    customer.whatsapp_profile_name = cleaned
    if not is_new and (customer.zoho_lead_id or customer.zoho_contact_id):
        await crm_sync.push_details(customer, whatsapp_profile_name=cleaned)


async def _latest_order_paid(ctx: FlowContext) -> bool:
    order = await orders.get_latest_for_customer(ctx.session, ctx.customer.id)
    return order is not None and order.payment_status == str(PaymentStatus.PAID)


def _current_step(ctx: FlowContext) -> ConversationStep:
    try:
        return ConversationStep(ctx.conversation.step)
    except ValueError:
        log.warning("unknown_step_value", step=ctx.conversation.step)
        return ConversationStep.START


EARLIER_LOOKBACK = 20


async def earlier_ad_click(session: AsyncSession, event: InboundEvent) -> InboundEvent | None:
    """This number's ad click, kept in the last day (customers.AD_GRACE),
    when the message in hand carries none. Gallabox's own bot can answer the
    click: the bot first hears of the chat at the tap on that bot's menu,
    which has no ad in it, so the lead was made "WhatsApp" (SMO US, 1-9 Dec
    2026: 54 of 70 such leads had come from an ad). The webhook keeps the
    click (remember_ad_click) for this."""
    if event.referral or not event.whatsapp_number:
        return None
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.schemas.inbound import parse_inbound

    since = datetime.now(timezone.utc) - customers.AD_GRACE
    rows = (await session.execute(
        select(InboundMessage.provider_message_id, InboundMessage.payload, InboundMessage.created_at)
        .where(InboundMessage.whatsapp_number == event.whatsapp_number)
        .order_by(InboundMessage.created_at.desc()).limit(EARLIER_LOOKBACK))).all()
    for message_id, payload, created in rows:
        if message_id == event.message_id or not isinstance(payload, dict):
            continue
        if created is not None and (created if created.tzinfo else
                                    created.replace(tzinfo=timezone.utc)) < since:
            break
        earlier = parse_inbound(payload)
        if earlier.referral and earlier.ad_id:
            return earlier
    return None


async def remember_ad_click(session: AsyncSession, event: InboundEvent) -> None:
    """Keep an ad click the bot does not answer (Gallabox's bot does), so the
    lead it turns into is still the ad's (earlier_ad_click). Never in the way
    of the message: a failure is logged."""
    if not (event.referral and event.ad_id and event.message_id and event.whatsapp_number):
        return
    try:
        await claim_message(session, event)
    except Exception:  # noqa: BLE001 - attribution must never break the webhook
        log.exception("ad_click_not_kept", ad_id=event.ad_id)


async def claim_message(session: AsyncSession, event: InboundEvent) -> bool:
    """Record the provider message id, or report a replay.

    Gallabox retries on any non-2xx, so without this a transient failure
    halfway through a step would re-run the earlier half on every retry.
    """
    if not event.message_id:
        # Nothing to dedupe on: process it, but say so in the logs.
        log.info("inbound_without_message_id", number=event.whatsapp_number[-4:])
        return True

    record = InboundMessage(
        provider_message_id=event.message_id,
        whatsapp_number=event.whatsapp_number,
        payload=event.raw,
    )
    try:
        # A savepoint: a replay is dropped without undoing anything else
        # this request already did.
        async with session.begin_nested():
            session.add(record)
            await session.flush()
    except IntegrityError:
        log.info("inbound_duplicate_ignored", message_id=event.message_id)
        return False
    return True


async def _safe_reply(ctx: FlowContext, body: str) -> None:
    """Send an error message, swallowing a further failure.

    If WhatsApp itself is the thing that is broken, there is nothing useful
    left to do but log it.
    """
    try:
        await ctx.reply_text(body)
    except Exception as exc:  # noqa: BLE001
        log.error("error_reply_failed", error=str(exc))


async def _adopt_native_cart(ctx: FlowContext) -> None:
    """Accept a cart sent from a Meta catalogue message.

    The bot normally builds the cart itself, but if the client later enables
    the native WhatsApp catalogue the incoming lines are merged in and the
    customer goes straight to the cart review.
    """
    from app.services import menu as menu_service

    retailer_ids = [line.retailer_id for line in ctx.event.cart_lines]
    known = await menu_service.get_by_retailer_ids(ctx.session, retailer_ids)

    lines = []
    for line in ctx.event.cart_lines:
        item = known.get(line.retailer_id)
        if item is None:
            continue
        lines.append({
            "retailer_id": item.retailer_id,
            "name": item.name,
            "quantity": max(int(line.quantity or 1), 1),
            "unit_price": str(item.price),
        })

    if not lines:
        log.info("native_cart_had_no_known_items")
        await menu.show_cuisines(ctx)
        return

    ctx.put(cart=lines)
    await menu.show_cart(ctx)
