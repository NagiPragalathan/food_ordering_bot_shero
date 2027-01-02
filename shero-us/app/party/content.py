"""Party Orders' stages, tags, buttons and every message the bot says.

The wording here is the default; the admin page can replace any message
(PartyConfig.texts). The buttons keep their ids: the bot reads taps by them.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings

# --- Journey stage tags (where the lead is) -----------------------------------------
NEW = "PO_NEW_LEAD"
LINK_SENT = "PO_MENU_LINK_SENT"
DETAILS_PENDING = "PO_EVENT_DETAILS_PENDING"
LOCATION_PENDING = "PO_LOCATION_PENDING"
MENU_VIEWED = "PO_MENU_VIEWED"
CART = "PO_CART_CREATED"
BULK_REVIEW = "PO_BULK_REVIEW"
EXECUTIVE = "PO_EXECUTIVE_ASSIGNED"
QUOTE_SENT = "PO_QUOTE_SENT"
PAYMENT_PENDING = "PO_PAYMENT_PENDING"
CONFIRMED = "PO_ORDER_CONFIRMED"
DELIVERED = "PO_DELIVERED"

# In the order a customer passes them.
STAGES: dict[str, str] = {
    NEW: "New lead",
    LINK_SENT: "Party link sent",
    DETAILS_PENDING: "Event details pending",
    LOCATION_PENDING: "Location pending",
    MENU_VIEWED: "Menu viewed",
    CART: "Cart created",
    BULK_REVIEW: "Bulk review",
    EXECUTIVE: "Executive assigned",
    QUOTE_SENT: "Quote sent",
    PAYMENT_PENDING: "Payment pending",
    CONFIRMED: "Order confirmed",
    DELIVERED: "Delivered",
}
FUNNEL = tuple(STAGES)
# The page only ever moves an order forward through these.
PAGE_STAGES = (LINK_SENT, DETAILS_PENDING, LOCATION_PENDING, MENU_VIEWED, CART)

# --- Response status tags (the customer's last answer) -------------------------------
RESP_YES, RESP_NO, RESP_LATER, RESP_NONE = "RESP_YES", "RESP_NO", "RESP_LATER", "RESP_NO_RESPONSE"
RESPONSES = {RESP_YES: "Yes / proceed", RESP_NO: "No", RESP_LATER: "Later",
             RESP_NONE: "No response"}

# --- Retargeting tags (why they are being followed up) --------------------------------
RT_EVENT, RT_LOCATION, RT_MENU, RT_CART = "RT_EVENT_DETAILS", "RT_LOCATION", "RT_MENU", "RT_CART"
RT_BULK, RT_QUOTE, RT_PAYMENT = "RT_BULK_ORDER", "RT_QUOTE", "RT_PAYMENT"
RT_LATER, RT_SUPPRESSED = "RT_LATER", "RT_SUPPRESSED"
RETARGETS = {RT_EVENT: "Event details", RT_LOCATION: "Location", RT_MENU: "Menu",
             RT_CART: "Cart", RT_BULK: "Bulk order", RT_QUOTE: "Quote", RT_PAYMENT: "Payment",
             RT_LATER: "Later", RT_SUPPRESSED: "Suppressed"}

# The nudge rule a stage follows (PartyConfig.nudge_hours keys) and its tag.
NUDGE_STAGES: dict[str, tuple[str, str]] = {
    LINK_SENT: ("details", RT_EVENT),
    DETAILS_PENDING: ("details", RT_EVENT),
    LOCATION_PENDING: ("location", RT_LOCATION),
    MENU_VIEWED: ("menu", RT_MENU),
    CART: ("cart", RT_CART),
    QUOTE_SENT: ("quote", RT_QUOTE),
    PAYMENT_PENDING: ("payment", RT_PAYMENT),
}
NUDGE_RULES = {"details": "Event details pending", "location": "Location pending",
               "menu": "Menu not viewed", "cart": "Cart abandoned",
               "quote": "Quote pending (bulk)", "payment": "Payment pending"}

# --- What the bot is waiting for on WhatsApp -------------------------------------------
IDLE, WELCOME, ASK_NAME, PROCEED, ASK_EMAIL = "idle", "welcome", "ask_name", "proceed", "ask_email"
LATER_WHEN, ON_PAGE, REVIEW, PAY, PAID, FEEDBACK, DONE = (
    "later_when", "on_page", "review", "pay", "paid", "feedback", "done")
STEP_LABELS = {IDLE: "nothing", WELCOME: "Start Party Order", ASK_NAME: "their name",
               PROCEED: "Yes, Proceed", ASK_EMAIL: "their email",
               LATER_WHEN: "when to check back", ON_PAGE: "the party page",
               REVIEW: "the executive's quote", PAY: "the payment", PAID: "the event",
               FEEDBACK: "their feedback", DONE: "nothing"}
# Steps where what they type is an answer, not a command.
TYPING_STEPS = (ASK_NAME, ASK_EMAIL, FEEDBACK)

# --- Fulfilment (after payment) -----------------------------------------------------------
FULFILMENT: dict[str, str] = {
    "allocated": "Kitchen allocated", "preparing": "Preparing", "packed": "Packed",
    "dispatched": "Out for delivery", "delivered": "Delivered",
}

# --- Buttons ----------------------------------------------------------------------------
PREFIX = "party:"


@dataclass(frozen=True)
class Button:
    id: str
    title: str


B_START = Button("party:start", "Start Party Order")
B_TRACK = Button("party:track", "Track Existing Order")
B_YES = Button("party:yes", "Yes, Proceed")
# Later and No are no longer buttons (Anand, 18 Dec 2026): "Shall we plan your
# event?" has Yes, Proceed only. Typed "later" or "no" still work (LATER_WORDS,
# NO_WORDS), and taps on the old buttons in earlier chats too.
B_LATER = Button("party:later", "Later")
B_NO = Button("party:no", "No")
B_SKIP_EMAIL = Button("party:skip_email", "Skip")
B_TEAM = Button("party:team", "Talk to our team")
# The team's quote (as in the client's flow image, step 17B): Accept Quote
# sends Pay Now; Talk to Support is B_TEAM's hand-over under the image's name.
B_QUOTE_OK = Button("party:quote_ok", "Accept Quote")
B_QUOTE_CHANGE = Button("party:quote_change", "Request Changes")
B_SUPPORT = Button(B_TEAM.id, "Talk to Support")
QUOTE_BUTTONS = (B_QUOTE_OK, B_QUOTE_CHANGE, B_SUPPORT)
B_PLAN_NEXT = Button("party:start", "Plan next event")
LATER_CHOICES = (Button("party:later:1", "Tomorrow"), Button("party:later:3", "In 3 days"),
                 Button("party:later:7", "Next week"))
RATINGS = {"great": "Great", "good": "Good", "poor": "Poor"}

OPEN_MENU = "Open Party Menu"
PAY_NOW = "Pay Now"
VIEW_QUOTE = "View & Pay"
PAY_SECURELY = "Pay Securely"

# Typed anywhere in the journey.
TRACK_WORDS = {"track existing order", "track order", "track my order", "order status",
               "where is my order", "my order status"}
TEAM_WORDS = {"help", "agent", "executive", "talk to us", "talk to our team", "call me",
              "human", "support"}
STOP_WORDS = {"stop", "unsubscribe", "opt out"}
YES_WORDS = {"yes", "y", "ok", "okay", "proceed", "yes proceed", "sure", "continue"}
NO_WORDS = {"no", "n", "not now", "no thanks", "cancel"}
LATER_WORDS = {"later", "maybe later", "remind me", "not today"}
# A thank-you, not a request: at the welcome it gets no reply.
THANKS_WORDS = {"thanks", "thank you", "thankyou", "thank u", "thx", "ty", "got it", "noted",
                "ok thanks", "okay thanks", "ok thank you", "thanks a lot", "cool"}
# Typed instead of tapping the quote's buttons.
ACCEPT_WORDS = {"accept", "accept quote", "accepted", "approve", "approved", "confirm quote"}
CHANGE_WORDS = {"request changes", "request change", "change quote", "changes", "change",
                "revise", "revise quote", "modify"}

# --- Messages: {key: (label for the admin page, default text)} ------------------------------
TEXTS: dict[str, tuple[str, str]] = {
    "welcome": ("Welcome",
                "Hi! Welcome to *Shero Party Orders*! 🎉\n"
                "Planning a celebration or gathering? Let us handle your party food with "
                "authentic Indian cuisine."),
    "track": ("Track Existing Order: an order's status",
              "Your party order *{number}*\n{event}\n\nStatus: *{status}*"),
    "track_none": ("Track Existing Order: no order yet",
                   "We couldn't find a party order from this number yet. Tap *Start Party "
                   "Order* to plan one. 🎉"),
    "ask_name": ("Asking the name", "May I know your name?"),
    "name_reask": ("Name not understood", "Sorry, I didn't catch that. Please type your name."),
    "proceed": ("Confirming the number",
                "Thanks {first}! 🙌\nWe'll use this WhatsApp number ({number}) for your party "
                "order.\n\nShall we plan your event now?"),
    "ask_email": ("Asking the email",
                  "What's your email address? We'll send your order confirmation there too."),
    "email_reask": ("Email not understood",
                    "That doesn't look like an email address. Please type it again, or tap Skip."),
    "link": ("The party page link",
             "Great, {first}! Tap below to plan your party:\n\n"
             "1️⃣ Event details (date, guests, serving time)\n"
             "2️⃣ Delivery location\n"
             "3️⃣ Choose your dishes and quantities\n\n"
             "Your payment link will come back here on WhatsApp."),
    "link_again": ("The link again",
                   "Your party page is ready, {first}. Tap below to continue, or type *help* "
                   "to talk to our team."),
    "declined": ("They said No",
                 "No problem, {first}. Whenever you plan an event, just send *Party Order* and "
                 "we'll be here. 🙏"),
    "later_ask": ("They said Later", "Sure! When shall I check back with you?"),
    "later_set": ("Later: the date is set",
                  "Done! I'll message you on {when}. To start sooner, send *Party Order* any "
                  "time."),
    "later_due": ("Later: the check-in",
                  "Hi {first}! You asked me to check back about your party order. Shall we plan "
                  "your event now?"),
    "review": ("Sent to an executive",
               "Thank you, {first}! 🎉\nYour party order *{number}* needs a quick review by our "
               "party team ({why}).\n\nAn executive will send your quote here shortly."),
    "payment": ("The payment link",
                "Your party order *{number}* is ready ✅\n\n{summary}\n\n*Total: {total}*\n\n"
                "Tap below to pay securely. The link is valid for {hours} hours."),
    "quote": ("The executive's quote",
              "Hi {first}, your quote is ready! 📝\nParty order *{number}*\n\n{summary}\n\n"
              "*Total Amount: {total}*{note}\n\nTap *Accept Quote* to pay, *Request Changes* "
              "to change something, or *Talk to Support*."),
    "quote_accepted": ("Quote accepted: the payment link",
                       "Thank you, {first}! 🎉 Proceed to payment for the approved quote.\n\n"
                       "Party order *{number}*\n*Total: {total}*\n\nTap below to pay securely. "
                       "The link is valid for {hours} hours."),
    "quote_changes": ("Quote: changes asked",
                      "Sure, {first}. Please type what you'd like to change in your quote "
                      "(dishes, quantities, date or anything else). Our party team will send "
                      "you a revised quote here."),
    "pay_again": ("Payment still open",
                  "Your payment link for party order *{number}* is still open ({total}). Tap "
                  "below to pay, or type *help* to talk to our team."),
    "paid": ("Payment received",
             "Payment received! 🎉\n\n*Party Order ID: {number}*\n{event}\nAmount paid: {total}\n\n"
             "We'll keep you posted here as your order moves along."),
    "question": ("A question the bot can't answer",
                 "Thanks {first}! 🙌 Our party team can answer that. Tap *Talk to our team* and "
                 "an executive will reply here, or tap *Start Party Order* to see the full menu, "
                 "tray sizes and prices."),
    "question_on_page": ("A question after the party link",
                         "Thanks {first}! 🙌 Our party team can answer that. Tap *Talk to our "
                         "team* and an executive will reply here. The full menu, tray sizes and "
                         "prices are on your party page (the link above)."),
    "team": ("Handing to the team",
             "I've asked our party team to help, {first}. An executive will reply here shortly."),
    "allocated": ("Kitchen allocated",
                  "Update on party order *{number}*: your order has been assigned to "
                  "{kitchen}. 👩‍🍳"),
    "preparing": ("Preparing", "Update on party order *{number}*: your food is being prepared. 🍲"),
    "packed": ("Packed", "Update on party order *{number}*: your order is packed and ready. 📦"),
    "dispatched": ("Out for delivery",
                   "Update on party order *{number}*: your order is on the way. 🚚"),
    "delivered": ("Delivered",
                  "Your party order *{number}* has been delivered. Enjoy your event! 🎉"),
    "feedback_ask": ("Asking for feedback", "How was your party order, {first}?"),
    "feedback_thanks": ("After the feedback",
                        "Thank you for your feedback, {first}! 🙏 We've saved your order, so "
                        "planning your next event takes a minute."),
    "feedback_poor": ("After poor feedback",
                      "I'm sorry to hear that, {first}. Our team will reach out to you to make "
                      "it right."),
    "stopped": ("They said STOP",
                "You won't get any more reminders about this party order. Send *Party Order* "
                "any time to start again."),
    "closed": ("An executive closed it",
               "Your party order request *{number}* has been closed. Send *Party Order* any time "
               "to plan a new event."),
    "closed_again": ("They wrote after it was closed",
                     "Your party order *{number}* was closed by our team, {first}. Tap *Start "
                     "Party Order* to plan a new one, or *Talk to our team*."),
    # The nudges, by rule and by how many went before.
    "nudge_details_1": ("Reminder: event details",
                        "Hi {first}, your party page is ready. Add your event date, guests and "
                        "serving time to see the menu. It takes a minute!"),
    "nudge_details_2": ("Final reminder: event details",
                        "Hi {first}, still planning your event? Share your event details and "
                        "we'll take care of the food. 🎉"),
    "nudge_location_1": ("Reminder: location",
                         "Hi {first}, tell us where to deliver your party order: enter your "
                         "{postal} on the party page to check delivery."),
    "nudge_location_2": ("Second reminder: location",
                         "Hi {first}, we're one step from your party menu. Add your delivery "
                         "{postal} to continue."),
    "nudge_menu_1": ("Reminder: the menu",
                     "Hi {first}, your party menu is waiting. Pick your dishes and quantities "
                     "for {event}."),
    "nudge_menu_2": ("Menu highlights",
                     "Hi {first}, our party favourites are going fast: biryanis, curries, "
                     "starters and sweets, all home-cooked. Take a look at the menu."),
    "nudge_cart_1": ("Reminder: the cart",
                     "Hi {first}, your party cart is saved ({items} items, {subtotal}). Tap "
                     "below to finish your order."),
    "nudge_cart_2": ("Help to finalise",
                     "Hi {first}, need help choosing quantities for {guests} guests? Finish "
                     "your cart, or type *help* and our party team will assist."),
    "nudge_quote_1": ("Quote update",
                      "Hi {first}, your quote for party order *{number}* is ready ({total}). Tap "
                      "below to review and confirm."),
    "nudge_quote_2": ("Quote follow-up",
                      "Hi {first}, any questions about your party quote ({total})? Tap below "
                      "to review, or type *help* to talk to your executive."),
    "nudge_payment_1": ("Payment link again",
                        "Hi {first}, your party order *{number}* is waiting for payment "
                        "({total}). Tap below to pay and confirm your order."),
    "nudge_payment_2": ("Payment assistance",
                        "Hi {first}, having trouble paying for party order *{number}*? Tap "
                        "below to try again, or type *help* and we'll assist."),
}


def first_name(name: str | None) -> str:
    cleaned = " ".join((name or "").split())
    return cleaned.split(" ")[0][:40] if cleaned else "there"


class _Safe(dict):
    """A placeholder a message does not know stays as written, never a KeyError."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def say(cfg, key: str, **values) -> str:
    """The message `key` in the team's wording (else the default), filled in."""
    template = (cfg.texts or {}).get(key) or TEXTS[key][1]
    # {postal}: "PIN code" in India, "ZIP code" in the US.
    filled = _Safe({"postal": settings.postal_code_label, **values})
    try:
        return template.format_map(filled)
    except (ValueError, IndexError):
        # A stray brace in the team's wording: say the default.
        return TEXTS[key][1].format_map(filled)


# What the dashboard calls it, with the country it serves: "Party Orders India".
COUNTRIES = {"IN": "India", "US": "US"}


def title() -> str:
    country = COUNTRIES.get((settings.country_code or "").upper(), "")
    return f"Party Orders {country}".strip()
