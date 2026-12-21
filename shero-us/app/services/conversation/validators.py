"""Input validation for the fields the bot collects.

Each returns a cleaned value or None, so handlers read as:

    email = clean_email(event.text)
    if email is None:
        ... re-ask ...

which is exactly the spec's "Re-ask if format is invalid" behaviour.
"""

from __future__ import annotations

import re

from app.core import locale

# Deliberately permissive: the goal is to catch typos and obvious rubbish, not
# to reimplement RFC 5322. Delivery of the receipt is the real proof.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+\.[^@\s]{2,}$")

MIN_NAME_LENGTH = 2
MAX_NAME_LENGTH = 80
MIN_ADDRESS_LENGTH = 6
MAX_ADDRESS_LENGTH = 250
MIN_PHONE_DIGITS = 7
MAX_PHONE_DIGITS = 15  # E.164 maximum


def clean_name(raw: str | None) -> str | None:
    """The name a customer typed, or None when what they typed is not a name.

    Asked for their name, people also answer with a question ("Do you deliver
    to Ellicott City?"), their ZIP ("Zip is 21221"), a reply ("Yes", "Hi") or
    what they want ("Menu please"); stored as the name, those showed on the
    Customers page and went to Zoho. Those are re-asked instead. "My name is
    Asha" keeps Asha.
    """
    name = " ".join((raw or "").split())
    name = _GREETING.sub("", name, count=1)
    name = _NAME_LEAD.sub("", name, count=1).strip(" .,!:-")
    if not MIN_NAME_LENGTH <= len(name) <= MAX_NAME_LENGTH:
        return None
    # A name made only of digits or punctuation is a mis-send, not a name.
    if not any(ch.isalpha() for ch in name):
        return None
    if not looks_like_a_name(name):
        return None
    return name


# "My name is Asha", "I'm Asha", "This is Asha", "Name: Asha", "It's Asha".
_GREETING = re.compile(r"^(?:hi+|hello|hey|hai|hlo|namaste|vanakkam)\b[,!.]*\s+(?=\S)", re.IGNORECASE)
_NAME_LEAD = re.compile(
    r"^(?:my\s+n[ae]{1,2}me?\s+is|my\s+name'?s|name\s+is|name\s*[:\-]|i\s+am|i'?m|this\s+is|"
    r"it'?s|myself)\s+",
    re.IGNORECASE)
# A whole answer that is a reply, a greeting or a request, never a name.
_NOT_NAMES = frozenset("""
yes yeah yep yup ya yea no nope nah ok okay k kk sure fine done thanks thank thankyou thx ty
hi hii hiii hello helo hey hlo hai namaste vanakkam good morning evening afternoon night
menu order orders food help start stop cancel back next skip continue please pls plz
hungry interested details info information price prices cost rate rates offer offers
delivery deliver pickup today tomorrow now later what why how when where who which
there sir madam mam maam bro brother sister team all everyone friend dear boss
bye sorry welcome great nice cool
not call me
""".split())
# ("Not interested", "Call" were saved as names, SMO India 16-18 Dec 2026.)
# Words that mean the message is about the order, not who they are.
_ORDER_WORDS = frozenset("""
deliver delivery delivering zip zipcode pincode pin postal code address location area
menu price prices cost order ordering food dish dishes available availability open
timing timings slot payment pay link want need send show tell
looking living sorry
delivered meal meals lunch lunches dinner dinners breakfast tiffin tiffins snack snacks
combo combos thali everyday daily
""".split())
# ("Meals delivered", "Lunch daily" were saved as names, SMO India 16 Dec 2026.
# Words that are also surnames, such as "Rice", are left out on purpose.)
# A question or request opens with one of these ("Do you...", "Can I...").
_QUESTION_START = frozenset("do does did can could would is are was were what where when "
                            "why how which who shall should".split())
# ...when the next word makes it one: "Do you", "Can I", "What is" (not "Do Anh Tuan").
_QUESTION_NEXT = frozenset("you u i we they it this that there your my the a an is are do does "
                           "can will much many long far to".split())


def looks_like_a_name(name: str) -> bool:
    if "?" in name or "@" in name or "http" in name.lower() or "www." in name.lower():
        return False
    if any(ch.isdigit() for ch in name):                # a ZIP, a phone, an order number
        return False
    words = [w.strip(".,!:;'\"()-").lower() for w in name.split()]
    words = [w for w in words if w]
    if not words or len(words) > 5:
        return False
    if all(w in _NOT_NAMES for w in words):              # "yes", "ok thanks", "good morning"
        return False
    if words[0] in _QUESTION_START and len(words) > 1 and words[1] in _QUESTION_NEXT:
        return False
    if any(w in _ORDER_WORDS for w in words):            # "zip is", "menu please", "need food"
        return False
    return True


# What a message that is not a name is instead, so the name step can answer
# it rather than only "Sorry, I did not catch that" (SMO India, 19 Dec 2026:
# "hi", "hello" and "Menu card and price" all got that).
GREETING, QUESTION, NOT_NOW = "greeting", "question", "not now"
_GREETING_WORDS = frozenset("""
hi hii hiii hiiii hy hai hello helo hallo hlo hey heyy hey namaste namaskar vanakkam
good morning evening afternoon gm
""".split())
_NOT_NOW = frozenset({"not interested", "no thanks", "no thank you", "not now", "no",
                      "nope", "later", "dont want", "don't want", "not needed", "no need"})
_ASKS = frozenset("""
menu card price prices cost rate rates list items dishes food details info information
order available availability deliver delivery want need show send
""".split())


def not_a_name(raw: str | None) -> str:
    """For a message clean_name() turned down: GREETING ("hi", "hello"),
    QUESTION (a question or a request, "Menu card and price"), NOT_NOW ("not
    interested"), or "" for anything else (an emoji, a number)."""
    text = " ".join((raw or "").lower().split())
    words = [w.strip(".,!:;'\"()-?") for w in text.split()]
    words = [w for w in words if w]
    if not words:
        return ""
    if all(w in _GREETING_WORDS for w in words):
        return GREETING
    if " ".join(words) in _NOT_NOW or text.startswith("not interested"):
        return NOT_NOW
    if "?" in text or any(w in _ASKS for w in words) or \
            (words[0] in _QUESTION_START and len(words) > 1 and words[1] in _QUESTION_NEXT):
        return QUESTION
    return ""


def clean_email(raw: str | None) -> str | None:
    email = (raw or "").strip().strip("<>").lower()
    return email if EMAIL_RE.match(email) else None


def clean_address(raw: str | None) -> str | None:
    address = " ".join((raw or "").split())
    if not MIN_ADDRESS_LENGTH <= len(address) <= MAX_ADDRESS_LENGTH:
        return None
    return address


def clean_phone(raw: str | None, *, fallback: str | None = None) -> str | None:
    """Normalise a phone number to digits.

    'same' (or an empty reply) means "use my WhatsApp number", which is why
    `fallback` exists.
    """
    text = (raw or "").strip().lower()
    if text in {"same", "this", "yes", ""} and fallback:
        return "".join(ch for ch in fallback if ch.isdigit())

    digits = "".join(ch for ch in text if ch.isdigit())
    if not MIN_PHONE_DIGITS <= len(digits) <= MAX_PHONE_DIGITS:
        return None
    # A bare 10-digit mobile number gets DST India's +91; Shero US keeps it
    # as typed (app/core/locale.py).
    return locale.typed_phone(digits)


def clean_postal_code(raw: str | None) -> str | None:
    """Accept a ZIP/PIN code: 3-10 alphanumerics, spaces and dashes allowed."""
    code = (raw or "").strip().upper()
    compact = code.replace(" ", "").replace("-", "")
    if not 3 <= len(compact) <= 10 or not compact.isalnum():
        return None
    return code


def is_skip(raw: str | None, skip_tokens: set[str]) -> bool:
    return (raw or "").strip().lower() in skip_tokens
