"""Admin dashboard: menu management, orders and integration settings."""

from fastapi import APIRouter, Depends

from app.admin.deps import keep_to_one_business
from app.party import admin as party_admin
from app.snacks import admin as snacks_admin
from app.sft import admin as sft_admin

from app.admin.routes import (auth, bot_replies, customers, dashboard, deliveries, feedback,
                               imports, kitchens, loyalty, menu, notifications, nudges,
                               order_alerts, orders, payouts, promotions, settings)

# keep_to_one_business: with DASHBOARD_ONLY set, another business's pages
# open this one's (app/admin/deps.py). Otherwise it does nothing.
router = APIRouter(prefix="/admin", dependencies=[Depends(keep_to_one_business)])
router.include_router(auth.router)
router.include_router(dashboard.router)
router.include_router(menu.router)
router.include_router(imports.router)
router.include_router(orders.router)
router.include_router(promotions.router)
router.include_router(loyalty.router)
router.include_router(deliveries.router)
router.include_router(kitchens.router)
router.include_router(payouts.router)
router.include_router(customers.router)
router.include_router(bot_replies.router)
router.include_router(settings.router)
router.include_router(order_alerts.router)
router.include_router(nudges.router)
router.include_router(feedback.router)
# The team's notifications: the bell on every page (services/notify.py).
router.include_router(notifications.router)
# Party Orders: /admin/party, in each business (app/party/admin.py).
router.include_router(party_admin.router)
# Sweet & Snacks: /admin/snacks, a dashboard of its own (app/snacks/admin.py).
router.include_router(snacks_admin.router)
# Shero Food Training: /admin/sft, its own tab beside the businesses (app/sft/admin.py).
router.include_router(sft_admin.router)

__all__ = ["router"]
