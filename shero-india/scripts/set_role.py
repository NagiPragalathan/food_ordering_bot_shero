"""Make dashboard logins admins or executives, or list them with their roles.

    python -m scripts.set_role                          # list logins and roles
    python -m scripts.set_role executive a@x.com b@x.com
    python -m scripts.set_role admin a@x.com

An executive does not see the Party Orders ad spend, nor may enter it. The
logins are shared by both businesses (the default business's database).
"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from app.db.models import AdminUser
from app.db.session import primary_session_scope

ROLES = ("admin", "executive")


async def main(argv: list[str]) -> int:
    async with primary_session_scope() as session:
        if argv:
            role, emails = argv[0].lower(), [e.strip().lower() for e in argv[1:]]
            if role not in ROLES or not emails:
                print(__doc__)
                return 2
            users = (await session.scalars(
                select(AdminUser).where(AdminUser.email.in_(emails)))).all()
            missing = sorted(set(emails) - {u.email for u in users})
            for user in users:
                user.role = role
            await session.commit()
            print(f"{role}: {', '.join(sorted(u.email for u in users)) or 'nobody'}")
            if missing:
                print(f"no such login: {', '.join(missing)}")
                return 1
        for user in (await session.scalars(select(AdminUser).order_by(AdminUser.email))).all():
            state = "" if user.is_active else "  (inactive)"
            print(f"{user.role:<10} {user.email}{state}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
