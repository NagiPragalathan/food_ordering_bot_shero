"""One rule for "reached a stage", shared by the Dashboard's drop-off funnel,
the report, the connector and the Customers page's Stage filter, so a funnel
figure and the list it stands for always agree.

A customer reached a funnel stage when any of these is true:
- they have its stamp, or are sitting at it now;
- they went past it: a later step's stamp, or sitting at a later step (the
  web menu goes from the greeting straight to a cart, so a customer can be
  at Cart Created with no Details Captured stamp). Payment Abandoned and
  Payment Failed come after the payment link, so they count as past it;
- they have a real paid order (which went through every step).

Converted is only the last: a real paid order. A Converted stamp left by a
test-page payment, or an order marked as a test, is not a conversion.

Counted this way the funnel never goes up from one step to the next. Stages
outside the funnel (Not Serviceable, Payment Abandoned, Payment Failed) are
reached by their own stamp or by sitting at them.
"""

from __future__ import annotations

from sqlalchemy import case, false, or_, select

from app.db.models import Customer, LeadStage, Order, PaymentStatus
from app.services import payments

FUNNEL = [
    LeadStage.NEW_ENQUIRY,
    LeadStage.DETAILS_CAPTURED,
    LeadStage.CUISINE_SELECTED,
    LeadStage.CART_CREATED,
    LeadStage.OUTLET_SELECTED,
    LeadStage.SLOT_SELECTED,
    LeadStage.PAYMENT_LINK_SENT,
    LeadStage.CONVERTED,
]

# Side stages a customer only gets to after the payment link was sent.
AFTER_LINK = (LeadStage.PAYMENT_ABANDONED, LeadStage.PAYMENT_FAILED)


def proof(stage: str) -> tuple[str, ...]:
    """The stages whose stamp (or current stage) shows a customer got to
    `stage`: itself, then every later step, in funnel order."""
    stage = str(stage)
    names = [str(s) for s in FUNNEL]
    if stage == str(LeadStage.CONVERTED):
        return ()                                   # only a real paid order
    if stage not in names:
        return (stage,)
    later = tuple(names[names.index(stage):])
    if names.index(stage) <= names.index(str(LeadStage.PAYMENT_LINK_SENT)):
        later += tuple(str(s) for s in AFTER_LINK)
    return later


def reached(stage: str, times: dict | None, now: str | None, paid: bool) -> bool:
    """Did this customer reach `stage` (see the module's rule)?"""
    if paid and (str(stage) in [str(s) for s in FUNNEL]):
        return True
    times = times or {}
    return any(s in times or now == s for s in proof(stage))


def reached_at(stage: str, times: dict | None) -> str | None:
    """When the customer got to `stage` (ISO text), by the stamps alone: its
    own, else the earliest later step's - the moment they went past it.
    Converted is not here: by date it is counted from the paid orders."""
    times = times or {}
    stage = str(stage)
    if times.get(stage):
        return times[stage]
    later = [times[s] for s in proof(stage)[1:] if times.get(s)]
    return min(later) if later else None


def has_real_paid_order():
    """SQL: this customer has a real paid order (the Dashboard's Converted)."""
    return select(Order.id).where(
        Order.customer_id == Customer.id, Order.payment_status == str(PaymentStatus.PAID),
        payments.real_payment()).exists()


# --- The stage shown for a customer -------------------------------------------------
# Owner, 16 Dec 2026: a customer who has paid stays Converted on every screen,
# filter, export and API. The bot still walks them through each new order
# (lead_stage goes back to Cuisine Selected, Cart Created...), which the cart
# nudges and Zoho rely on; that step is shown as their new order's step,
# not as their stage. "Paid" is a real paid order, as everywhere else.

def shown_stage(lead_stage: str | None, paid: bool) -> str:
    """The stage a screen shows: Converted once they have really paid."""
    return str(LeadStage.CONVERTED) if paid else (lead_stage or "")


def order_step(lead_stage: str | None, paid: bool) -> str | None:
    """A paid customer's new order's step (e.g. Cart Created), else None."""
    if paid and lead_stage and lead_stage != str(LeadStage.CONVERTED):
        return lead_stage
    return None


def shown_stage_sql():
    """SQL for shown_stage(): Converted with a real paid order, else lead_stage."""
    return case((has_real_paid_order(), str(LeadStage.CONVERTED)), else_=Customer.lead_stage)


def reached_condition(stage: str):
    """SQL for reached(): the Customers page's Stage filter."""
    stage = str(stage)
    names = [str(s) for s in FUNNEL]
    clauses = [has_real_paid_order()] if stage in names else []
    for s in proof(stage):
        clauses += [Customer.stage_timestamps[s].as_string().is_not(None), Customer.lead_stage == s]
    return or_(*clauses) if clauses else false()
