"""Admin dashboard: menu management, orders and integration settings."""

from fastapi import APIRouter

from app.party import admin as party_admin
from app.pos import admin as pos_admin
from app.sft import admin as sft_admin

from app.admin.routes import (all_orders, auth, bot_replies, chats, customers, dashboard, deliveries,
                               feedback,
                               imports, kitchens, loyalty, menu, notifications, nudges,
                               order_alerts, order_edit, orders,
                               payouts, promotions, settings, targets)

router = APIRouter(prefix="/admin")
router.include_router(auth.router)
router.include_router(dashboard.router)
router.include_router(menu.router)
router.include_router(imports.router)
router.include_router(orders.router)
router.include_router(order_edit.router)
router.include_router(all_orders.router)
router.include_router(promotions.router)
router.include_router(loyalty.router)
router.include_router(deliveries.router)
router.include_router(kitchens.router)
router.include_router(payouts.router)
router.include_router(customers.router)
router.include_router(bot_replies.router)
router.include_router(settings.router)
router.include_router(order_alerts.router)
router.include_router(targets.router)
router.include_router(nudges.router)
router.include_router(chats.router)
router.include_router(feedback.router)
# The team's notifications: the bell on every page (services/notify.py).
router.include_router(notifications.router)
# Shero Food Training: /admin/sft, its own tab beside the businesses (app/sft/admin.py).
router.include_router(sft_admin.router)
# The Shero POS channel: /dst/admin/pos, SMO India only (app/pos/admin.py).
router.include_router(pos_admin.router)
# Party Orders: /admin/party, SMO US only on this server (app/party/admin.py).
router.include_router(party_admin.router)

__all__ = ["router"]
