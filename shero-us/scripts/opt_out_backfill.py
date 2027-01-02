"""Put everyone who already said STOP on the opt-out list (services/opt_out.py).

    python -m scripts.opt_out_backfill            # counts only, changes nothing
    python -m scripts.opt_out_backfill --apply    # saves them; sends nothing

Looks in every business on this server (services/opt_out_backfill.py says
what counts as a STOP). Applying writes each number to every business's
opt-out list and sets each flow's own flag, exactly as a STOP today would, but
sends no "Done" reply: they said STOP long ago. Back up the databases first.
Safe to run again: numbers already on the list are left as they are.
"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from app.core import tenants
from app.db.models import WhatsappOptOut
from app.db.session import session_scope
from app.services import opt_out
from app.services.opt_out_backfill import past_stops


async def main(apply: bool) -> int:
    everyone: dict[str, str] = {}
    for tenant in tenants.enabled():
        with tenants.use(tenant):
            async with session_scope() as session:
                found = await past_stops(session)
        print(f"{tenant.name:<12} said STOP: {len(found)}")
        for key, number in found.items():
            everyone.setdefault(key, number)

    # A number counts as saved only when every business's list has it.
    listed = await _listed_everywhere()
    new = [n for k, n in everyone.items() if k not in listed]
    print(f"Altogether: {len(everyone)}, not on every list yet: {len(new)}")
    if not apply:
        print("Nothing changed. Run with --apply to save them.")
        return 0
    opt_out.reset(loaded=False)
    for number in new:
        # One short session per number: a long one holds an old snapshot of the
        # database, and once the live app writes, SQLite refuses its writes.
        async with session_scope() as session:
            await opt_out.record_stop(session, number, word="stop (before 2 Jan 2027)")
    missing = len([k for k in everyone if k not in await _listed_everywhere()])
    print(f"Saved {len(new) - missing}." + (f" {missing} still missing: run again." if missing else ""))
    return 1 if missing else 0


async def _listed_everywhere() -> set[str]:
    """Numbers that are on the opt-out list of every business."""
    lists = []
    for tenant in tenants.enabled():
        with tenants.use(tenant):
            async with session_scope() as session:
                lists.append(set((await session.execute(select(WhatsappOptOut.phone_key))).scalars()))
    return set.intersection(*lists) if lists else set()


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--apply" in sys.argv[1:])))
