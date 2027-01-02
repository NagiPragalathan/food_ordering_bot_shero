"""SQLAlchemy models.

Imported as a package so Alembic's autogenerate sees every table via
`Base.metadata`.
"""

from app.db.base import Base
from app.db.models.capi import CapiEvent
from app.db.models.address import CustomerAddress
from app.db.models.conversation import Conversation, InboundMessage
from app.db.models.crm_outbox import CrmOutbox
from app.db.models.customer import Customer
from app.db.models.enums import (
    DELIVERY_DETAIL_SEQUENCE,
    ConversationStep,
    LeadStage,
    OrderStage,
    PaymentStatus,
    SlotHoldStatus,
)
from app.db.models.kitchen_dish import KitchenDishOff
from app.db.models.menu import Category, Cuisine, MenuItem
from app.db.models.loyalty import LoyaltyAccount, LoyaltyEntry
from app.db.models.notification import Notification
from app.db.models.nudge import NudgeBucket, NudgeLead, NudgeSend
from app.db.models.ops_webhook import OpsWebhook
from app.db.models.opt_out import WhatsappOptOut
from app.db.models.order import Order
from app.db.models.outlet import Outlet
from app.db.models.page_comment import CommentReviewer, PageComment
from app.db.models.party import PartyEvent, PartyOrder
from app.db.models.payout import PartnerPayout
from app.db.models.pos import PosCall, PosOutbox, PosStore, PosStoreItem
from app.db.models.promotion import DiscountType, Placement, Promotion
from app.db.models.push import PushSubscription
from app.db.models.setting import AdminUser, AppSetting
from app.db.models.sft import SftEvent, SftLead, SftOffer
from app.db.models.slot import DeliverySlot, SlotHold
from app.db.models.welcome_menu import WelcomeMenuChat

__all__ = [
    "AdminUser",
    "AppSetting",
    "Base",
    "Category",
    "CommentReviewer",
    "Conversation",
    "ConversationStep",
    "CrmOutbox",
    "Cuisine",
    "Customer",
    "CustomerAddress",
    "DELIVERY_DETAIL_SEQUENCE",
    "DeliverySlot",
    "DiscountType",
    "InboundMessage",
    "KitchenDishOff",
    "WhatsappOptOut",
    "LeadStage",
    "MenuItem",
    "LoyaltyAccount",
    "LoyaltyEntry",
    "NudgeBucket",
    "NudgeLead",
    "NudgeSend",
    "OpsWebhook",
    "Order",
    "OrderStage",
    "Outlet",
    "PageComment",
    "PartnerPayout",
    "PartyEvent",
    "PartyOrder",
    "PosCall",
    "PosOutbox",
    "PosStore",
    "PosStoreItem",
    "PaymentStatus",
    "Placement",
    "Promotion",
    "SftEvent",
    "SftLead",
    "SftOffer",
    "SlotHold",
    "SlotHoldStatus",
    "WelcomeMenuChat",
]
