"""Customer and conversation lookup.

Every inbound WhatsApp message lands here first: find (or create) the customer
for the number, and load the conversation row that says where they are in the
flow.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import tenants
from app.core.logging import get_logger
from app.db.models import Conversation, ConversationStep, Customer, LeadStage, Order, SftLead
from app.integrations.gallabox.client import normalise_phone
from app.services import ops_webhooks

log = get_logger(__name__)


def uploaded_lead():
    """WHERE clause: a customer who came from a list uploaded on the
    Customers page (lead source "Upload..."), not one who messaged the bot.
    The ads did not bring them, so they are never in the cost per lead, nor in
    conversion or the funnel (owner, 16 Dec 2026). SMO US counts them in Total
    leads (client, 28 Dec 2026); the other businesses show them apart."""
    return Customer.lead_source.like("Upload%")


def messaged_lead():
    """WHERE clause: a customer who messaged the bot themselves (not uploaded)."""
    return or_(Customer.lead_source.is_(None), Customer.lead_source.not_like("Upload%"))


def food_customer():
    """WHERE clause: the ordering bot's own customers, not Shero Food Training's.

    SFT and Shero US share one WhatsApp number, so a message meant for SFT can
    reach the ordering bot and leave a customer record behind. Someone who is an
    SFT lead and has never ordered food is SFT's: they stay out of the
    Dashboard, the Customers page and the food nudges. Anyone with a food order
    stays a customer. SFT is on Shero US's own number only, so other businesses
    (SMO India) are unaffected.
    """
    if not tenants.current().is_default:
        return true()
    has_order = select(Order.id).where(Order.customer_id == Customer.id).exists()
    return or_(~Customer.whatsapp_number.in_(select(SftLead.whatsapp_number)), has_order)


async def get_customer(session: AsyncSession, whatsapp_number: str) -> Customer | None:
    number = normalise_phone(whatsapp_number)
    result = await session.execute(
        select(Customer).where(Customer.whatsapp_number == number)
    )
    return result.scalar_one_or_none()


async def get_or_create_customer(
    session: AsyncSession,
    whatsapp_number: str,
    *,
    ad_id: str | None = None,
    campaign_id: str | None = None,
    referral_payload: dict | None = None,
) -> tuple[Customer, bool]:
    """Return (customer, was_created).

    Ad attribution is written on creation, so a returning customer keeps
    the campaign that originally brought them in; see attribute_ad for the
    one exception.
    """
    number = normalise_phone(whatsapp_number)
    customer = await get_customer(session, number)
    if customer:
        customer.last_seen_at = datetime.now(timezone.utc)
        attribute_ad(customer, ad_id=ad_id, campaign_id=campaign_id,
                     referral_payload=referral_payload)
        return customer, False

    customer = Customer(
        whatsapp_number=number,
        ad_id=ad_id,
        campaign_id=campaign_id,
        referral_payload=referral_payload or {},
        lead_source="Meta Ad" if (ad_id or campaign_id) else "WhatsApp",
        lead_stage=LeadStage.NEW_ENQUIRY,
        stage_timestamps={str(LeadStage.NEW_ENQUIRY): _now_iso()},
        last_seen_at=datetime.now(timezone.utc),
    )
    session.add(customer)
    await session.flush()
    log.info("customer_created", customer_id=str(customer.id), ad_id=ad_id)
    ops_webhooks.customer_event(session, customer, ops_webhooks.CUSTOMER_CREATED,
                                {"stage": customer.lead_stage, "lead_source": customer.lead_source,
                                 "ad_id": ad_id, "campaign_id": campaign_id})
    return customer, True


AD_GRACE = timedelta(days=1)


def attribute_ad(customer: Customer, *, ad_id: str | None, campaign_id: str | None,
                 referral_payload: dict | None) -> bool:
    """A customer made from a plain message moments before their ad click was
    read (a chat that opened with "hi" and then the ad's prefilled text) is
    the ad's lead: tagged "WhatsApp" they went missing from the Meta Ad
    count (SMO US, 1-9 Dec 2026). Only within a day of being created, and
    only when they have no ad yet, so a returning customer is never moved."""
    if not (ad_id or campaign_id) or customer.ad_id or customer.campaign_id \
            or customer.lead_source != "WhatsApp":
        return False
    created = customer.created_at
    if created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - created > AD_GRACE:
        return False
    customer.ad_id = ad_id
    customer.campaign_id = campaign_id
    customer.referral_payload = {**(referral_payload or {}), **(customer.referral_payload or {})}
    customer.lead_source = "Meta Ad"
    log.info("customer_ad_attributed", customer_id=str(customer.id), ad_id=ad_id)
    return True


async def get_or_create_conversation(session: AsyncSession,
                                     customer: Customer) -> Conversation:
    result = await session.execute(
        select(Conversation).where(Conversation.customer_id == customer.id)
    )
    conversation = result.scalar_one_or_none()
    if conversation:
        return conversation

    conversation = Conversation(customer_id=customer.id, step=ConversationStep.START)
    session.add(conversation)
    await session.flush()
    return conversation


def advance(conversation: Conversation, step: ConversationStep) -> None:
    """Move the conversation to `step`, remembering where it came from.

    `previous_step` is what makes "Edit -> back to the menu" (spec step 14)
    and the re-ask paths possible without a separate history table.
    """
    if conversation.step != str(step):
        conversation.previous_step = conversation.step
    conversation.step = str(step)
    conversation.last_message_at = datetime.now(timezone.utc)


def record_stage(customer: Customer, stage: LeadStage) -> bool:
    """Set the lead stage and stamp the time.

    Returns True when the stage actually changed, so the caller only pushes to
    Zoho on a real transition. Re-entering a stage (a customer editing their
    cart, say) keeps the original timestamp, which is what makes the drop-off
    report meaningful.
    """
    if customer.lead_stage == str(stage):
        return False

    previous = customer.lead_stage
    customer.lead_stage = str(stage)
    customer.stage_timestamps = {
        **(customer.stage_timestamps or {}),
        str(stage): _now_iso(),
    }
    log.info("lead_stage_changed", customer_id=str(customer.id), stage=str(stage))
    ops_webhooks.customer_stage_changed(customer, str(stage), previous)
    return True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
