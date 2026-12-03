"""Post-delivery rating (step 19), then one optional comment.

The rating is a tap on Great / Good / Poor. The bot then invites a comment:
the next typed message is kept as the order's `feedback_comment`. The usual
keywords still work at that point ("hi", "menu", "agent" are not comments),
and a message more than COMMENT_WINDOW after the rating is a new conversation,
not a comment. Both the rating and the comment go out on the status webhook
(order.feedback).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.core.logging import get_logger
from app.db.models import ConversationStep, Order
from app.schemas.inbound import InboundKind
from app.services import dst_crm, ops_webhooks
from app.services.conversation import prompts as p
from app.services.conversation.context import FlowContext
from app.services.orders import get_by_number, get_latest_for_customer

log = get_logger(__name__)

# The feedback_request template offers exactly these three quick replies.
VALID_RATINGS = {"great": "Great", "good": "Good", "poor": "Poor"}

COMMENT_WINDOW = timedelta(hours=24)
COMMENT_MAX = 1000
RATED_ORDER = "feedback_order"            # the conversation data key


async def handle_feedback(ctx: FlowContext) -> None:
    """Record the rating against the customer's most recent order, then
    invite a comment."""
    rating = _extract_rating(ctx.choice)
    if rating is None:
        await ctx.reply_text(p.FALLBACK)
        return

    order = await get_latest_for_customer(ctx.session, ctx.customer.id)
    if order is None:
        log.warning("feedback_without_order", customer_id=str(ctx.customer.id))
        await ctx.reply_text(p.FEEDBACK_THANKS)
        ctx.goto(ConversationStep.COMPLETED)
        return

    order.feedback_rating = rating
    order.feedback_received_at = datetime.now(timezone.utc)
    await ctx.session.flush()
    await dst_crm.record_feedback(ctx.customer, order, rating)   # DST India's CRM only
    ops_webhooks.feedback(ctx.session, order)
    log.info("feedback_recorded", order_number=order.order_number, rating=rating)

    await ctx.reply_text(p.FEEDBACK_ASK_COMMENT)
    ctx.put(**{RATED_ORDER: order.order_number})
    ctx.goto(ConversationStep.AWAIT_FEEDBACK_COMMENT)


async def handle_comment(ctx: FlowContext) -> None:
    """The message after the rating: a comment, a changed rating, or (late) a
    fresh start."""
    from app.services.conversation.handlers import onboarding

    order = await _rated_order(ctx)
    late = order is None or order.feedback_received_at is None or (
        datetime.now(timezone.utc) - _aware(order.feedback_received_at) > COMMENT_WINDOW)
    if late:
        ctx.drop(RATED_ORDER)
        ctx.goto(ConversationStep.COMPLETED)
        await onboarding.start(ctx)
        return

    # A rating button tapped again: the customer changed their mind.
    if ctx.event.reply_id and _extract_rating(ctx.choice):
        await handle_feedback(ctx)
        return

    comment = " ".join((ctx.text or "").split())[:COMMENT_MAX]
    if ctx.event.kind is not InboundKind.TEXT or not comment:
        await ctx.reply_text(p.TYPE_YOUR_ANSWER)
        return

    order.feedback_comment = comment
    await ctx.session.flush()
    ops_webhooks.feedback(ctx.session, order)
    log.info("feedback_comment_recorded", order_number=order.order_number, length=len(comment))
    await ctx.reply_text(p.FEEDBACK_COMMENT_THANKS)
    ctx.drop(RATED_ORDER)
    ctx.goto(ConversationStep.COMPLETED)


async def _rated_order(ctx: FlowContext) -> Order | None:
    number = ctx.get(RATED_ORDER)
    if number:
        return await get_by_number(ctx.session, str(number))
    return await get_latest_for_customer(ctx.session, ctx.customer.id)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _extract_rating(choice: str) -> str | None:
    """Accept the quick-reply payload or the plain word the customer typed."""
    value = (choice or "").strip().lower()
    if value.startswith(p.RATING_PREFIX):
        value = value[len(p.RATING_PREFIX):]
    return VALID_RATINGS.get(value)
