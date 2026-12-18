"""Sweet & Snacks' stages, buttons and every message the bot says.

The flow is the client's "Shero Sweet & Snacks - Gallabox WhatsApp Flow,
Family Snack Subscription" (kept for India: rupees, PIN codes, Razorpay).
The wording here is the default; the admin page can replace any message
(SnacksConfig.texts). Buttons keep their ids: the bot reads taps by them.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings

# --- The drop-off funnel (flow image, G): where each lead is -------------------------
START, DETAILS, PLAN, BROWSE, CART, DELIVERY, PAYMENT, ACTIVE = (
    "SNS_START", "SNS_DETAILS", "SNS_PLAN", "SNS_BROWSE", "SNS_CART", "SNS_DELIVERY",
    "SNS_PAYMENT", "SNS_ACTIVE")
# (stage: (step name, what it records)), in the order a customer passes them.
STAGES: dict[str, tuple[str, str]] = {
    START: ("Start", "New lead"),
    DETAILS: ("Details", "Name / PIN code"),
    PLAN: ("Plan", "Duration"),
    BROWSE: ("Browse", "Products"),
    CART: ("Cart", "Cart value"),
    DELIVERY: ("Delivery", "Address / slot"),
    PAYMENT: ("Payment", "Payment pending"),
    ACTIVE: ("Confirm", "Subscription active"),
}
FUNNEL = tuple(STAGES)


def stage_name(stage: str) -> str:
    name, _ = STAGES.get(stage, (stage, ""))
    return name


# --- The plan ---------------------------------------------------------------------
SUBSCRIPTION, ONE_TIME = "subscription", "one_time"
KINDS = {SUBSCRIPTION: "Subscription", ONE_TIME: "One-time order"}
FORTNIGHTLY, MONTHLY = "fortnightly", "monthly"
PLANS = {FORTNIGHTLY: "Every 15 Days", MONTHLY: "Monthly Plan"}
BOX_MODES = {"saved": "Save a Snack Box (edit anytime)",
             "choose": "Choose snacks every cycle",
             "saved_edit": "Saved box, edit when needed (recommended)"}
BILLING = {"link": "Payment link each cycle", "auto": "Automatic (saved payment)"}
STATUSES = {"lead": "Signing up", "active": "Active", "paused": "Paused",
            "cancelled": "Cancelled", "completed": "Delivered", "closed": "Closed"}
CYCLE_STATUSES = {"draft": "Being planned", "review": "Waiting for review",
                  "confirmed": "Waiting for payment", "paid": "Paid", "skipped": "Skipped",
                  "cancelled": "Cancelled"}
# A delivery's steps (flow image, 18), in order.
DELIVERY_STATUSES = {"confirmed": "Order confirmed", "preparing": "Being prepared",
                     "out": "Out for delivery", "delivered": "Delivered",
                     "cancelled": "Cancelled"}
WEEK_NAMES = {1: "1st week", 2: "2nd week", 3: "3rd week", 4: "4th week"}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# --- What the bot is waiting for on WhatsApp ----------------------------------------------
IDLE, WELCOME, ASK_NAME, ASK_PIN, LOCATION, DURATION, BOX_PREF = (
    "idle", "welcome", "ask_name", "ask_pin", "location", "duration", "box_pref")
BROWSING, ON_PAGE, PAY, ACTIVE_STEP, REVIEW, MANAGE = (
    "browsing", "on_page", "pay", "active", "review", "manage")
CONFIRM_PAUSE, CONFIRM_CANCEL, ONE_TIME_MENU, GIFTS, BULK = (
    "confirm_pause", "confirm_cancel", "one_time_menu", "gifts", "bulk")
DONE = "done"
STEP_LABELS = {IDLE: "nothing", WELCOME: "Start Subscription / One-Time Order",
               ASK_NAME: "their name", ASK_PIN: "their PIN code",
               LOCATION: "Yes, Continue / Change PIN Code", DURATION: "the plan",
               BOX_PREF: "the snack box preference", BROWSING: "a category",
               ON_PAGE: "the snack shop page", PAY: "the payment",
               ACTIVE_STEP: "nothing (active)", REVIEW: "this cycle's review",
               MANAGE: "Manage subscription", CONFIRM_PAUSE: "pause: yes or no",
               CONFIRM_CANCEL: "cancel: yes or no", ONE_TIME_MENU: "One-time order menu",
               GIFTS: "Gift / bulk menu", BULK: "their bulk / corporate request",
               DONE: "nothing"}
# Steps where what they type is an answer, not a command.
TYPING_STEPS = (ASK_NAME, ASK_PIN, BULK)

# --- Buttons ----------------------------------------------------------------------------
PREFIX = "sns:"


@dataclass(frozen=True)
class Button:
    id: str
    title: str
    description: str = ""


B_SUBSCRIBE = Button("sns:sub", "Start Subscription")
B_ONE_TIME = Button("sns:one", "One-Time Order")
B_SUPPORT = Button("sns:support", "Talk to Support")
B_CONTACT = Button("sns:support", "Contact Support")
B_LOC_YES = Button("sns:loc_yes", "Yes, Continue")
B_LOC_CHANGE = Button("sns:loc_change", "Change PIN Code")
PLAN_ROWS = (Button("sns:plan:fortnightly", "Every 15 Days", "2 deliveries a month"),
             Button("sns:plan:monthly", "Monthly Plan", "3-4 deliveries a month"),
             Button("sns:plan:one", "One-Time Order", "A single delivery"))
BOX_ROWS = (Button("sns:box:saved", "Save a Snack Box", "Edit anytime"),
            Button("sns:box:choose", "Choose Every Cycle", "Pick your snacks each cycle"),
            Button("sns:box:saved_edit", "Recommended: Saved Box",
                   "Saved box - edit when needed"))
CATEGORY = "sns:cat:"
B_ALL = Button("sns:cat:all", "View All Products", "Every sweet and snack")
B_VIEW = Button("sns:view", "View My Subscription")
B_KEEP = Button("sns:keep", "Keep Snack Box")
B_EDIT = Button("sns:edit", "Edit Snacks")
B_EDIT_ITEMS = Button("sns:edit", "Edit Items")
B_CHOOSE = Button("sns:edit", "Choose Snacks")             # "Choose Every Cycle" plans
B_SAME = Button("sns:keep", "Same as Last Time")
B_DATES = Button("sns:dates", "Change Dates")
B_CONFIRM = Button("sns:confirm", "Confirm & Continue")
B_PAY_NOW = Button("sns:paynow", "Pay Now")
B_AUTO = Button("sns:auto", "Use Saved Payment")
MANAGE_ROWS = (Button("sns:m:box", "Change Snack Box", "Edit the box for your next cycle"),
               Button("sns:m:schedule", "Change Delivery Schedule", "Weeks and time slot"),
               Button("sns:m:pause", "Pause Subscription", "From your next cycle"),
               Button("sns:m:cancel", "Cancel Subscription", "Stop future deliveries"),
               Button("sns:m:details", "View Details", "Your plan, box and dates"))
B_RESUME = Button("sns:m:resume", "Resume Subscription", "Start your deliveries again")
B_PAUSE_YES = Button("sns:pause_yes", "Yes, Pause")
B_CANCEL_YES = Button("sns:cancel_yes", "Yes, Cancel")
B_KEEP_PLAN = Button("sns:keep_plan", "Keep My Plan")
ONE_TIME_ROWS = (Button("sns:cat:all", "Browse Snacks", "Every sweet and snack"),
                 Button("sns:cat:festival", "Festival Specials", "For the season"),
                 Button("sns:cat:gift", "Gift Boxes", "Ready to gift"),
                 Button("sns:gifts", "Gifts & Bulk Orders", "Festival, bulk, corporate"),
                 Button("sns:sub", "Back to Subscription", "Snacks every month instead"))
GIFT_ROWS = (Button("sns:cat:gift", "Festival Gift Box", "Ready-made gift boxes"),
             Button("sns:bulk", "Bulk Order", "Large quantities for an event"),
             Button("sns:corporate", "Corporate Gifting", "Gifts for your team or clients"),
             Button("sns:support", "Talk to Support", "Chat with our team"))

OPEN_SHOP = "Open Snack Shop"
PAY_LABEL = "Pay Now"


def pay_label(total: str = "") -> str:
    """The pay button: "Pay ₹1,287 Securely" (flow step 12), or Pay Now when
    that is longer than WhatsApp's 20 characters."""
    label = f"Pay {total} Securely"
    return label if total and len(label) <= 20 else PAY_LABEL
VIEW_ORDER = "View Order Details"
VIEW_PLAN = "View My Subscription"

# Typed anywhere.
SUPPORT_WORDS = {"help", "support", "agent", "talk to support", "contact support", "human",
                 "executive", "call me"}
MANAGE_WORDS = {"my subscription", "manage", "manage subscription", "my plan",
                "view my subscription", "subscription"}
STOP_WORDS = {"stop", "unsubscribe", "opt out"}
YES_WORDS = {"yes", "y", "ok", "okay", "yes continue", "continue", "correct", "confirm"}
# Never taken as a name when the bot asks "What should we call you?".
NOT_NAMES = {"hi", "hii", "hiii", "hai", "hello", "helo", "hey", "hey there", "hi there",
             "hello there", "good morning", "good afternoon", "good evening", "vanakkam",
             "namaste", "ok", "okay", "k", "yes", "no", "sure", "thanks", "thank you", "start",
             "menu", "help", "support", "order", "subscribe", "subscription", "one time order",
             "start subscription", "talk to support"}
NO_WORDS = {"no", "n", "change", "change pin", "change pin code", "wrong"}
GIFT_WORDS = {"gift", "gift box", "gifts", "bulk", "bulk order", "corporate",
              "corporate gifting"}

# --- Messages: {key: (label for the admin page, default text)} -----------------------------
TEXTS: dict[str, tuple[str, str]] = {
    # A. Signup
    "welcome": ("1. Welcome",
                "Hi! 👋 Welcome to *Shero Sweet & Snacks*! 🍬\n"
                "Fresh homemade sweets and snacks for your family, delivered to your door.\n\n"
                "How would you like to order?"),
    "ask_name": ("2. Asking the name", "Great! What should we call you?"),
    "name_reask": ("Name not understood", "Sorry, I didn't catch that. Please type your name."),
    "ask_pin": ("2. Asking the PIN code", "Thanks {first}! 🙌\nPlease enter your delivery PIN code."),
    "pin_reask": ("PIN code not understood",
                  "That doesn't look like a PIN code. Please type the 6-digit PIN code of "
                  "your delivery address."),
    "location": ("3. Confirming the location",
                 "📍 We deliver to *{place}*.\nIs this your correct location?"),
    "not_served": ("3. No kitchen delivers there",
                   "Sorry {first}, we don't deliver to PIN code {pin} yet. 🙏\nTap *Change "
                   "PIN Code* to try another address, or our team will let you know when we "
                   "reach your area."),
    "duration": ("4. Choose the plan",
                 "How often would you like your snacks, {first}? 🗓️\n\n"
                 "*Every 15 Days*: 2 deliveries a month\n"
                 "*Monthly Plan*: 3-4 deliveries a month\n"
                 "*One-Time Order*: a single delivery"),
    "box_pref": ("5. Snack box preference",
                 "How would you like to build your snack box? 📦\n\n"
                 "We recommend a *saved box*: it repeats every cycle, and you can edit it "
                 "before each cycle's cutoff."),
    "browse": ("6. Browse the categories",
               "Let's fill your snack box! 🍬 Choose a category to browse."),
    "shop_link": ("6-10. The snack shop link",
                  "Tap below to open the snack shop, {first}:\n\n"
                  "1️⃣ Pick your sweets and snacks, pack size and quantity\n"
                  "2️⃣ Review your snack box\n"
                  "3️⃣ Choose your delivery days, time slot and address\n"
                  "4️⃣ Review your plan and pay securely"),
    "shop_link_one": ("20. The snack shop link (one-time order)",
                      "Tap below to open the snack shop, {first}:\n\n"
                      "1️⃣ Pick your sweets and snacks, pack size and quantity\n"
                      "2️⃣ Review your order\n"
                      "3️⃣ Choose your delivery date, time slot and address\n"
                      "4️⃣ Review and pay securely"),
    "shop_again": ("The shop link again",
                   "Your snack shop is ready, {first}. Tap below to continue, or type *help* "
                   "to talk to our team."),
    "payment": ("12. Secure payment",
                "Your plan is ready ✅\n\n{summary}\n\n*Total: {total}*\n\n"
                "Tap below to pay {total} securely. The link is valid for {hours} hours."),
    "order_payment": ("20. One-time order: secure payment",
                      "Your order is ready ✅\n\n{summary}\n\n*Total: {total}*\n\n"
                      "Tap below to pay {total} securely. The link is valid for {hours} hours."),
    "pay_again": ("Payment still open",
                  "Your payment for *{number}* is still open ({total}). Tap below to pay, or "
                  "type *help* to talk to our team."),
    # B. Subscription activated
    "activated": ("13. Subscription confirmed",
                  "🎉 *Subscription Confirmed!*\n\n"
                  "Subscription ID: *{number}*\nPlan: {plan}\nFirst delivery: {first_delivery}\n"
                  "Next review: {next_review}\n\nThank you, {first}! Your snacks are on their way."),
    "one_time_confirmed": ("17. One-time order confirmed",
                           "✅ *Order Confirmed!*\n\nOrder ID: *{order}*\nDelivery date: {date}\n"
                           "Time slot: {slot}\nAmount: {total}\n\nThank you, {first}! 🍬"),
    # C. The monthly cycle
    "cycle_reminder": ("14. Cycle reminder (before the cutoff)",
                       "Hi {first}! 🍬 Your next snack box ships on *{date}*.\n\n{box}\n\n"
                       "Want any changes? Edit before *{cutoff}*."),
    "cycle_choose": ("14. Cycle reminder (choose every cycle)",
                     "Hi {first}! 🍬 Time to choose your snacks for the deliveries from "
                     "*{date}*.\n\nLast time:\n{box}\n\nPick your snacks before *{cutoff}*."),
    "cycle_review": ("15. Review this cycle's box",
                     "*Your snack box for this cycle*\n\n{summary}\n\n*Total: {total}*"),
    "cycle_payment": ("16. Cycle payment",
                      "Your box is confirmed ✅\nAmount for this cycle: *{total}*\n\n"
                      "How would you like to pay?"),
    "cycle_pay_link": ("16. Cycle payment (payment link)",
                       "Your snack box is confirmed ✅\n\n{summary}\n\n"
                       "Total for this cycle: *{total}*\nProceed with payment: tap below. "
                       "The link is valid for {hours} hours."),
    "cycle_locked": ("16. The cutoff passed: payment",
                     "Changes for your deliveries from *{date}* are now closed. 📦\n\n{summary}\n\n"
                     "*Total: {total}*\nTap below to pay and confirm your deliveries."),
    "auto_not_ready": ("Automatic payment not set up",
                       "Automatic payment isn't set up for your account yet, so here is your "
                       "secure payment link."),
    "order_confirmed": ("17. Order confirmed (each cycle)",
                        "✅ *Order Confirmed!*\n\nOrder ID: *{order}*\nDelivery date: {date}\n"
                        "Time slot: {slot}\nAmount: {total}\n\n{more}"),
    "cycle_skipped": ("Cycle skipped (not paid in time)",
                      "Hi {first}, we didn't receive the payment for your deliveries from "
                      "*{date}*, so this cycle is skipped. 🙏\nYour subscription is still on: "
                      "we'll check in before your next cycle."),
    "pay_reminder": ("Payment reminder (once, before the first delivery)",
                     "Hi {first}, your snack box for *{date}* is waiting for payment ({total}). "
                     "Tap below to pay and keep your delivery."),
    # 18. Delivery updates
    "preparing": ("18. Being prepared",
                  "Update on order *{order}*: your snack box is being prepared. 👩‍🍳"),
    "out": ("18. Out for delivery", "Update on order *{order}*: your snack box is on the way. 🚚"),
    "delivered": ("18. Delivered",
                  "Your snack box *{order}* has been delivered. Enjoy! 🍬"),
    # D. Manage subscription
    "manage": ("19. Manage subscription",
               "Manage your subscription *{number}* ({status}). What would you like to do?"),
    "details": ("19. View details",
                "*Your subscription {number}*\nPlan: {plan}\nStatus: {status}\n\n{box}\n\n"
                "Deliveries: {schedule}\nAddress: {address}\nNext delivery: {next_delivery}\n"
                "Next review: {next_review}\nTotal per cycle: {total}"),
    "pause_ask": ("19. Pause: are you sure?",
                  "Pause your subscription from your next cycle? Deliveries you've already "
                  "paid for still come."),
    "paused": ("19. Paused",
               "Your subscription *{number}* is paused. ⏸️ Send *My Subscription* any time "
               "to resume it."),
    "resumed": ("19. Resumed",
                "Welcome back, {first}! Your subscription *{number}* is on again. Your next "
                "box ships on *{date}*."),
    "cancel_ask": ("19. Cancel: are you sure?",
                   "Cancel your subscription? Deliveries you've already paid for still come; "
                   "nothing else is charged."),
    "cancelled": ("19. Cancelled",
                  "Your subscription *{number}* is cancelled. We're sorry to see you go, "
                  "{first}. Send *Sweet & Snacks* any time to start again."),
    "kept": ("19. Kept their plan", "Great, your plan stays as it is. 🙌"),
    "change_link": ("19. Change the box or schedule",
                    "Tap below to change your {what}, {first}. Changes apply to your next "
                    "cycle (cutoff {cutoff})."),
    "no_plan": ("No subscription yet",
                "You don't have an active subscription yet. Tap *Start Subscription* to "
                "start one. 🍬"),
    # E. One-time order
    "one_time_menu": ("20. One-time order",
                      "What would you like to order, {first}? 🍬"),
    # F. Gift / bulk
    "gifts": ("21. Gift & bulk requests", "Gifting or ordering in bulk? 🎁 Choose an option."),
    "bulk_ask": ("21. Bulk / corporate: the details",
                 "Please type what you need: the snacks, quantity, date and city. Our team "
                 "will send you a quote here."),
    "bulk_thanks": ("21. Bulk / corporate: received",
                    "Thank you, {first}! 🙏 Our team will reply with a quote shortly."),
    "team": ("Handing to the team",
             "I've asked our team to help, {first}. Someone will reply here shortly."),
    "stopped": ("They said STOP",
                "You won't get any more offers from Sweet & Snacks. Messages about your "
                "deliveries still come. Send *Sweet & Snacks* any time to start again."),
    "closed": ("The team closed it",
               "Your Sweet & Snacks request *{number}* has been closed. Send *Sweet & Snacks* "
               "any time to start again."),
}


def first_name(name: str | None) -> str:
    cleaned = " ".join((name or "").split())
    return cleaned.split(" ")[0][:40] if cleaned else "there"


class _Safe(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def say(cfg, key: str, **values) -> str:
    """The message `key` in the team's wording (else the default), filled in."""
    template = (cfg.texts or {}).get(key) or TEXTS[key][1]
    try:
        return template.format_map(_Safe(values))
    except (ValueError, IndexError):
        return TEXTS[key][1].format_map(_Safe(values))


COUNTRIES = {"IN": "India", "US": "US"}


def title() -> str:
    country = COUNTRIES.get((settings.country_code or "").upper(), "")
    return f"Sweet & Snacks {country}".strip()
