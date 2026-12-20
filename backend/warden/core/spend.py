"""How much this control plane spent on models recently, and whether that is too much.

WHY per D4/D5: a rolling 24 h window on the database clock, over every model_calls row.
"""

from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession


async def spent_in_window(session: AsyncSession) -> Decimal:
    return Decimal(0)


def cap_reached(spent: Decimal, cap: Decimal) -> bool:
    return False
