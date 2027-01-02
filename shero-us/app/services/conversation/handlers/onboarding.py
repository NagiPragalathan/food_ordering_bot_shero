"""Entry, returning-customer check, name, email and main menu (steps 2-5)."""

from __future__ import annotations

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import ConversationStep, LeadStage
from app.integrations.gallabox import templates as tpl
from app.integrations.gallabox.messages import Button
from app.services.conversation import prompts as p
from app.services.conversation.context import FlowContext
from app.services.conversation import validators
from app.services.conversation.validators import clean_email, clean_name
from app.services import dst_crm, ops_webhooks, reply_triggers
from app.services.crm_sync import ensure_record, push_details

log = get_logger(__name__)

# In the conversation context while the customer is changing the name they gave.
CHANGING_NAME = "changing_name"


async def start(ctx: FlowContext) -> None:
    """Steps 2-3: greet by name if we know them, otherwise ask for it.

    The spec's returning-customer rule: if a Contact exists, greet by name and
    skip straight to the main menu.
    """
    await ensure_record(ctx.customer)
    await dst_crm.record_new_enquiry(ctx.customer)     # DST India's own CRM, once
    # A new start asks Veg or Non-veg again before the menu (Shero US).
    ctx.drop("food_choice")

    if ctx.customer.has_details:
        await show_main_menu(ctx, returning=True)
        return

    await ctx.reply_text(p.welcome_ask_name())
    ctx.goto(ConversationStep.AWAIT_NAME)


async def handle_name(ctx: FlowContext) -> None:
    """Step 3: capture the name, re-asking if it is empty or nonsense."""
    if ctx.customer.has_details and not ctx.get(CHANGING_NAME):
        # Asked once, never answered, and the name came in later (their
        # WhatsApp profile, a party order, an import): a customer coming back
        # to order is greeted by name, not asked for it again (client, 29 Dec
        # 2026). "Change name" asks on purpose, so it still gets the question.
        log.info("name_known_not_asked_again", customer_id=str(ctx.customer.id))
        await start(ctx)
        return
    name = clean_name(ctx.text)
    if name is None:
        await _not_a_name(ctx)
        return

    ctx.customer.name = name
    ctx.drop(CHANGING_NAME)
    ops_webhooks.customer_event(ctx.session, ctx.customer, ops_webhooks.CUSTOMER_NAME_CAPTURED,
                                {"name": name})
    if not settings.asks_customer_email:
        # Switched off on the Bot replies page: the name is all we ask.
        await _details_captured(ctx)
        return
    question = p.ASK_EMAIL_OPTIONAL if settings.email_skippable else p.ASK_EMAIL
    await _ask_email(ctx, question.format(name=name))
    ctx.goto(ConversationStep.AWAIT_EMAIL)


async def _not_a_name(ctx: FlowContext) -> None:
    """Asked for their name, they wrote something else. A "hi" gets the
    welcome again - or the welcome menu, where this business sends one, so
    they can pick Party Orders instead - a question gets a kind answer, "not
    interested" a polite one; only the rest "Sorry, I did not catch that"
    (SMO India, 19 Dec 2026)."""
    kind = validators.not_a_name(ctx.text)
    if kind == validators.GREETING:
        from app.services import welcome_menu

        if await welcome_menu.offer(ctx.session, ctx.customer.whatsapp_number):
            ctx.sent += 1
            return
        await ctx.reply_text(p.welcome_ask_name())
    elif kind == validators.QUESTION:
        await ctx.reply_text(p.NAME_FIRST)
    elif kind == validators.NOT_NOW:
        await ctx.reply_text(p.NAME_NOT_NOW)
    else:
        await ctx.reply_text(p.NAME_REASK)


async def _ask_email(ctx: FlowContext, question: str) -> None:
    """The email question, always with a way back to fix the name.

    The name is echoed in the question ("Thanks Asha!"), which is exactly when
    somebody notices it is wrong - so the button sits right there, and again on
    a re-ask, rather than only on the first try. With the email optional,
    Skip sits beside it.
    """
    buttons = [Button(p.CHANGE_NAME, p.BTN_CHANGE_NAME)]
    if settings.email_skippable:
        buttons.append(Button(p.SKIP_EMAIL, p.BTN_SKIP_EMAIL))
    await ctx.reply_buttons(question, buttons)


async def handle_email(ctx: FlowContext) -> None:
    """Step 4: capture the email, re-asking if the format is invalid."""
    # Checked on the tapped id, not the text: typing "change name" here is a
    # (bad) email address, and must be treated as one.
    if ctx.event.reply_id == p.CHANGE_NAME:
        await ctx.reply_text(p.ASK_NAME_AGAIN)
        ctx.put(**{CHANGING_NAME: True})
        ctx.goto(ConversationStep.AWAIT_NAME)
        return

    if settings.email_skippable and _skipped(ctx):
        log.info("email_skipped", customer_id=str(ctx.customer.id))
        await _details_captured(ctx)
        return

    email = clean_email(ctx.text)
    if email is None and settings.asks_customer_email:
        await _ask_email(ctx, p.EMAIL_REASK)
        return

    # Asked before the email question was switched off: an email they type
    # is still kept, and anything else moves them on without asking again.
    ctx.customer.email = email or ctx.customer.email
    await _details_captured(ctx)


def _skipped(ctx: FlowContext) -> bool:
    """Skip tapped, or typed ("skip", "no", "later")."""
    if ctx.event.reply_id == p.SKIP_EMAIL:
        return True
    return (ctx.text or "").strip().lower().rstrip(".!") in p.SKIP_WORDS


async def _details_captured(ctx: FlowContext) -> None:
    """The details are in hand (spec stage "Details Captured"): tell Zoho and
    show the main menu."""
    await ctx.set_stage(LeadStage.DETAILS_CAPTURED)
    await push_details(ctx.customer, name=ctx.customer.name, email=ctx.customer.email)
    await show_main_menu(ctx)


async def show_main_menu(ctx: FlowContext, *, returning: bool = False) -> None:
    """Step 5: the greeting, with the two ways to order.

    Order Now opens the shop's website; Continue on WhatsApp carries on here.
    One WhatsApp message cannot hold a link button and a reply button, and a
    template that could was filed by Meta as Marketing - which Meta does not
    deliver to US numbers. So it is two ordinary messages, sent back to back:
    the greeting with the Order Now link button, then the reply button.

    Stale ids from older buttons (`menu:order`, `menu:talk`) are still
    honoured by `handle_main_menu`, so nobody who tapped one is left without
    an answer.

    The trigger keyword that started the chat may ask for only one of them
    (Bot replies page, services/reply_triggers.REPLIES): the website alone,
    or WhatsApp alone. WhatsApp alone (a welcome-menu button such as Single
    Meal Order, or a trigger set to Only WhatsApp) is a choice already made:
    the greeting, then the menu itself - no Continue on WhatsApp to tap first.
    """
    # Imported here rather than at module level to avoid an import cycle
    # between the onboarding and menu handlers, which call into each other.
    from app.services.conversation.handlers import menu

    if settings.straight_to_menu:
        # DST India: no greeting and no choice of two buttons - the menu
        # itself, exactly what Continue on WhatsApp would have opened.
        await menu.show_cuisines(ctx)
        return

    name = ctx.customer.greeting_name
    greeting = (p.WELCOME_BACK if returning else p.WELCOME_READY).format(name=name)
    reply = reply_triggers.welcome_reply(ctx.conversation.get("welcome_reply"))
    if reply == reply_triggers.WHATSAPP:
        # They already picked ordering on WhatsApp: the menu, not a button
        # that opens it (Shero US's flow change, 2026-12-17).
        await ctx.reply_text(greeting)
        await menu.show_cuisines(ctx)
        return

    await ctx.reply_cta_url(greeting, url=tpl.SHERO_WEBSITE, display_text=p.BTN_ORDER_NOW)
    if reply == reply_triggers.BOTH:
        await ctx.reply_buttons(p.CONTINUE_PROMPT,
                                [Button(tpl.CONTINUE_ON_WHATSAPP, tpl.CONTINUE_ON_WHATSAPP)])
    ctx.goto(ConversationStep.MAIN_MENU)


async def handle_main_menu(ctx: FlowContext) -> None:
    """Route the main-menu choice."""
    # Imported here rather than at module level to avoid an import cycle
    # between the onboarding and menu handlers, which call into each other.
    from app.services.conversation.handlers import menu

    choice = ctx.choice.lower()
    if choice == p.MENU_TALK or choice in p.AGENT_KEYWORDS:
        await hand_over(ctx)
        return

    if choice == p.MENU_ORDER or "order" in choice or choice in p.CONTINUE_KEYWORDS:
        await menu.show_cuisines(ctx)
        return

    await ctx.reply_text(p.FALLBACK)
    await show_main_menu(ctx)


async def hand_over(ctx: FlowContext) -> None:
    """'Talk to Us' - stop the bot and pass the thread to a Gallabox agent."""
    was = str(ctx.step)
    await ctx.reply_text(p.HANDOVER)
    await ctx.handover(note=f"Requested at step {was}")
    ctx.goto(ConversationStep.HANDED_OVER)
    # Rings the team's bell (core/alerts.py): Gallabox has no hand-over API.
    log.info("handed_over_to_agent", customer_id=str(ctx.customer.id), key=was)
