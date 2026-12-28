"""Bot replies: who the bot answers, which messages start it, and whether
new customers are asked for an email (ASK_CUSTOMER_EMAIL).

Two independent settings, each saved from its own form:

  * Who: everyone, or only whitelisted WhatsApp numbers (BOT_REPLY_MODE,
    BOT_ALLOWED_NUMBERS; checked by services/allowlist.permits).
  * What: reply to any message, or only start on a trigger keyword
    (BOT_REPLY_TRIGGER, BOT_TRIGGER_KEYWORDS; services/reply_triggers.decide).

Both take effect at once (services/settings_store.py) and are checked on
every incoming WhatsApp message.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.deps import redirect, render, require_admin
from app.core import tenants
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import AdminUser, AppSetting
from app.db.session import get_session
from app.services import allowlist, reply_triggers, welcome_menu
from app.services.settings_store import save_many

log = get_logger(__name__)
router = APIRouter(prefix="/bot-replies", tags=["admin"])


@router.get("", name="admin_bot_replies")
async def bot_replies_page(
    request: Request,
    check: str = "",
    message: str = "",
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    last = (await session.execute(
        select(AppSetting).where(AppSetting.key == "BOT_REPLY_MODE"))).scalar_one_or_none()
    return render(request, "admin/bot_replies.html", {
        "current_user": current_user,
        "mode": allowlist.mode(),
        # "Off" is offered where the number also runs a Gallabox bot flow
        # (DST India), or where it is already off.
        "offer_off": not tenants.current().is_default or allowlist.is_off(),
        "entries": allowlist.entries(),
        "last": last,
        "check": _check(check) if check.strip() else None,
        "check_query": check,
        "trigger_mode": reply_triggers.mode(),
        # The saved list even while switched off, so switching back keeps it.
        "triggers": reply_triggers.triggers(),
        "matches": reply_triggers.MATCHES,
        "replies": reply_triggers.REPLIES,
        "active_hours": reply_triggers.ACTIVE_HOURS,
        "message_check": _message_check(message) if message.strip() else None,
        "message_query": message,
        "asks_email": settings.asks_customer_email,
        "email_mode": ("optional" if settings.email_skippable else
                       "on" if settings.asks_customer_email else "off"),
        "welcome": welcome_menu.load(),
        "goes_to": welcome_menu.goes_to_options(),
        "sent_by": welcome_menu.SENT_BY,
        "label_limit": welcome_menu.OPTION_LIMIT,
        "text_limit": welcome_menu.TEXT_LIMIT,
    })


@router.post("/welcome-menu", name="admin_welcome_menu_save")
async def save_welcome_menu(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """The menu a new chat gets first, and where each button goes (services/welcome_menu)."""
    url = str(request.url_for("admin_bot_replies"))
    form = await request.form()
    buttons = tuple(welcome_menu.MenuButton(welcome_menu.clean_label(str(label)), str(goes_to))
                    for label, goes_to in zip(form.getlist("label"), form.getlist("goes_to"))
                    if str(label).strip())
    menu = welcome_menu.Menu(enabled=form.get("enabled") == "1",
                             text=str(form.get("text") or "").replace("\r\n", "\n").strip(),
                             buttons=buttons,
                             sent_by=str(form.get("sent_by") or welcome_menu.BOT_SENDS),
                             numbers=welcome_menu.clean_numbers(str(form.get("numbers") or "")))
    found = welcome_menu.problems(menu)
    if found:
        return redirect(url, flash=("error", " ".join(found)))

    changed = await save_many(session, {"BOT_WELCOME_MENU": welcome_menu.dump(menu)},
                              updated_by=current_user.email, allow_blank={"BOT_WELCOME_MENU"})
    log.info("welcome_menu_saved", enabled=menu.enabled, buttons=len(menu.buttons),
             changed=changed, by=current_user.email)
    if not menu.enabled:
        return redirect(url, flash=("success", "Welcome menu off."))
    if not reply_triggers.is_keyword_mode() and menu.we_send:
        return redirect(url, flash=("success", "Welcome menu on: a new chat gets it when it has "
                                               "two or more options; the bot still answers "
                                               "every other message."))
    if not reply_triggers.is_keyword_mode():
        return redirect(url, flash=("success", "Welcome menu saved. It is used once Reply to "
                                               "any message is switched off."))
    if not menu.we_send:
        return redirect(url, flash=("success", "Welcome menu on: the Gallabox flow sends it; "
                                               "the bot answers only its ordering options."))
    return redirect(url, flash=("success", "Welcome menu on: a new chat gets it first."))


@router.post("/email", name="admin_bot_email_save")
async def save_email_question(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    """Ask new customers for their email: required, optional (a Skip button)
    or not at all (onboarding.handle_name)."""
    chosen = (await request.form()).get("ask_email", "")
    mode = {"1": "on"}.get(chosen, chosen)   # "1": the old checkbox
    if mode not in EMAIL_MODES:
        mode = "off"
    await save_many(session, {"ASK_CUSTOMER_EMAIL": mode},
                    updated_by=current_user.email, allow_blank={"ASK_CUSTOMER_EMAIL"})
    log.info("ask_email_saved", mode=mode, by=current_user.email)
    return redirect(str(request.url_for("admin_bot_replies")),
                    flash=("success", EMAIL_MODES[mode]))


EMAIL_MODES = {
    "on": "The bot now asks new customers for their email before the menu.",
    "optional": "The bot now asks for the email with a Skip button: skipping goes to the menu.",
    "off": "The bot no longer asks for an email: new customers go from their name to the menu.",
}


@router.post("", name="admin_bot_replies_save")
async def save_bot_replies(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    url = str(request.url_for("admin_bot_replies"))
    form = await request.form()
    mode = str(form.get("mode") or "")
    if mode not in allowlist.MODES:
        return redirect(url, flash=("error", "Choose who the bot replies to."))

    rows = [(str(n).strip(), str(name)) for n, name
            in zip(form.getlist("number"), form.getlist("name"))]
    invalid = [n for n, _ in rows if n and not allowlist.is_valid(n)]
    if invalid:
        return redirect(url, flash=("error", "Not a full WhatsApp number (10 to 15 digits, "
                                             "with country code): " + ", ".join(invalid)))
    listed = allowlist.parse_entries(",".join(
        f"{n}|{allowlist.clean_name(name)}" for n, name in rows if n))
    if mode == allowlist.ALLOWLIST and not listed:
        # An empty whitelist would silence the bot for everyone.
        return redirect(url, flash=("error", "Add at least one WhatsApp number to the "
                                             "whitelist, or choose Reply to everyone"
                                             + (" or Off." if not tenants.current().is_default
                                                else ".")))

    values = {"BOT_REPLY_MODE": mode}
    if mode == allowlist.OFF:
        changed = await save_many(session, values, updated_by=current_user.email,
                                  allow_blank=set(values))
        log.info("bot_replies_saved", mode=mode, changed=changed, by=current_user.email)
        return redirect(url, flash=("success", f"Off: the bot answers nobody on the "
                                               f"{tenants.current().name} number. Every "
                                               "message goes to your team in Gallabox."))
    if listed:      # an empty list is never stored: switching back keeps the old one
        values["BOT_ALLOWED_NUMBERS"] = allowlist.format_entries(listed)
    # Stored even when equal to .env, so this page alone decides from now on.
    changed = await save_many(session, values, updated_by=current_user.email,
                              allow_blank=set(values))

    log.info("bot_replies_saved", mode=mode, numbers=len(listed), changed=changed,
             by=current_user.email)
    if mode == allowlist.ALL:
        return redirect(url, flash=("success", "Live: the bot now replies to everyone."))
    return redirect(url, flash=("success", f"Test mode: the bot now replies only to "
                                           f"{len(listed)} whitelisted number(s)."))


@router.post("/triggers", name="admin_bot_triggers_save")
async def save_triggers(
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user: AdminUser = Depends(require_admin),
):
    url = str(request.url_for("admin_bot_replies"))
    form = await request.form()
    any_message = form.get("any_message") == "1"
    replies = form.getlist("reply") or [reply_triggers.BOTH] * len(form.getlist("keyword"))
    rows = [reply_triggers.Trigger(reply_triggers.clean_keyword(str(k)), str(match), str(reply))
            for k, match, reply in zip(form.getlist("keyword"), form.getlist("match"), replies)
            if str(k).strip()]
    if any(t.match not in reply_triggers.MATCHES for t in rows):
        return redirect(url, flash=("error", "Choose how each keyword should match."))
    if any(t.reply not in reply_triggers.REPLIES for t in rows):
        return redirect(url, flash=("error", "Choose what the bot replies to each keyword."))
    if len(rows) > reply_triggers.MAX_KEYWORDS:
        return redirect(url, flash=("error", f"At most {reply_triggers.MAX_KEYWORDS} keywords."))
    blank = [t.keyword for t in rows if not reply_triggers.normalise(t.keyword)]
    if blank:
        return redirect(url, flash=("error", "A keyword needs at least one letter or number: "
                                             + ", ".join(blank)))
    listed = reply_triggers.parse(reply_triggers.dump(rows))     # drops repeats
    if not any_message and not listed:
        # No trigger at all would mean the bot never starts for anyone.
        return redirect(url, flash=("error", "Add at least one trigger keyword, or switch "
                                             "Reply to any message back on."))

    values = {"BOT_REPLY_TRIGGER": reply_triggers.ANY if any_message else reply_triggers.KEYWORDS}
    if listed:      # an empty list is never stored: switching back on keeps the old one
        values["BOT_TRIGGER_KEYWORDS"] = reply_triggers.dump(listed)
    changed = await save_many(session, values, updated_by=current_user.email,
                              allow_blank=set(values))

    log.info("bot_triggers_saved", any_message=any_message, keywords=len(listed),
             changed=changed, by=current_user.email)
    if any_message:
        return redirect(url, flash=("success", "The bot now replies to any message."))
    return redirect(url, flash=("success", f"The bot now starts only on "
                                           f"{len(listed)} trigger keyword(s)."))


def _message_check(message: str) -> dict:
    """Would this message start the bot for a new customer, and why."""
    trigger = reply_triggers.matching(message)
    menu = welcome_menu.active()
    button = menu.button(message) if menu else None
    return {"any": reply_triggers.mode() == reply_triggers.ANY, "trigger": trigger,
            "menu_button": button,
            "menu_goes_to": welcome_menu.GOES_TO.get(button.goes_to, "") if button else "",
            "built_in": reply_triggers.normalise(message) in reply_triggers.BUILT_IN,
            "match_label": reply_triggers.MATCHES.get(trigger.match, "") if trigger else "",
            "reply_label": reply_triggers.REPLIES.get(trigger.reply, "") if trigger else ""}


def _check(number: str) -> dict:
    """Would the bot answer this number right now, and why."""
    if not allowlist.is_valid(number):
        return {"error": "Enter a full WhatsApp number, 10 to 15 digits with country code."}
    return {"number": "".join(ch for ch in number if ch.isdigit()),
            "replies": allowlist.permits(number), "entry": allowlist.match(number),
            "everyone": allowlist.mode() == allowlist.ALL, "off": allowlist.is_off()}
