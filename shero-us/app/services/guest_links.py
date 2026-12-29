"""Links that reach the host's address but belong to a business on its number.

SMO US's approved WhatsApp templates have https://smo.shero.us fixed in their
buttons (/pay/<order number>, /order/<link>, /receipt/<link>): Meta fixes a
button's address at approval. S&S USA (tenants.SSUS) sends from the same
number with the same templates, so its customers' buttons open SMO US's
pages, where its orders and customers are not. Each such page asks here
first and, for one of S&S USA's, sends the customer on to the same page under
/ssus - its own, where the order is.

Only businesses on the host's own site (S&S USA beside SMO US); S&S India is
on india.shero.in with links of its own. Every lookup is cheap: an order
number by its prefix (SSU-), a menu link by its customer, in the one guest
database, and only when the host's own database had nothing.
"""

from __future__ import annotations

import uuid

from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import SQLAlchemyError

from app.core import tenants
from app.core.config import settings_for
from app.core.logging import get_logger
from app.db.models import Customer
from app.db.session import session_scope

log = get_logger(__name__)


def _guests() -> list[tenants.Tenant]:
    """The businesses on this one's number and site that are set up here."""
    here = tenants.current()
    return [t for t in tenants.enabled()
            if t.channel_of == here.key and not t.own_site]


def owner_of_order_number(number: str) -> tenants.Tenant | None:
    """The guest whose order this is, by its number's prefix (SSU-...)."""
    upper = (number or "").strip().upper()
    own = settings_for(tenants.current()).order_number_prefix.upper()
    for guest in _guests():
        prefix = settings_for(guest).order_number_prefix.strip().upper()
        if prefix and prefix != own and upper.startswith(prefix + "-"):
            return guest
    return None


async def owner_of_customer(customer_id: uuid.UUID | None) -> tenants.Tenant | None:
    """The guest this customer belongs to, looked up in each guest's database."""
    if customer_id is None:
        return None
    for guest in _guests():
        try:
            with tenants.use(guest):
                async with session_scope() as own:
                    if await own.get(Customer, customer_id) is not None:
                        return guest
        except SQLAlchemyError as exc:
            # Its database not reachable: the host's own answer stands.
            log.error("guest_link_lookup_failed", business=guest.key, error=str(exc)[:120])
    return None


def send_on(request: Request, guest: tenants.Tenant) -> RedirectResponse:
    """The same page, under the guest's own prefix."""
    path = request.url.path
    root = request.scope.get("root_path", "")
    inner = path[len(root):] if root and path.startswith(root) else path
    query = f"?{request.url.query}" if request.url.query else ""
    log.info("guest_link_sent_on", business=guest.key, page=inner.split("/", 2)[1])
    return RedirectResponse(f"{root}{guest.url_prefix}{inner}{query}", status_code=302)
