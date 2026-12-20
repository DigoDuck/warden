"""How much this control plane spent on models recently, and whether that is too much.

WHY per D4/D5: a rolling 24 h window on the database clock, over every model_calls row.
"""

from decimal import Decimal
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Rolling, not a calendar day: with a calendar day the cap can be spent at 23:59 and again at
# 00:01. now() and created_at are both the database's clock, so no process clock is involved.
# Every row counts, whatever the purpose, provider or task; fake rows cost 0 and add nothing.
_SPENT_IN_WINDOW: Final = text("""
    SELECT COALESCE(SUM(cost_usd), 0)
      FROM model_calls
     WHERE created_at > now() - interval '24 hours'
""")


async def spent_in_window(session: AsyncSession) -> Decimal:
    spent = await session.scalar(_SPENT_IN_WINDOW)
    # Numeric comes back as Decimal already; the conversion only guards the COALESCE's 0.
    return Decimal(spent)


def cap_reached(spent: Decimal, cap: Decimal) -> bool:
    # >=, not >: spending exactly the cap is reaching it, and a cap of 0 claims nothing at all.
    # Defined once so the queue, the worker log and the API can never disagree on the boundary.
    return spent >= cap
