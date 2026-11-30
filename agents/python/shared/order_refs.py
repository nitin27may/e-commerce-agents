"""Order numbers for people, order ids for code.

Every order has a UUID (the primary key, used by every tool argument, approval and join) and an ``order_number`` such
as ``EC-7K3P9Q2M`` (migration 0021), which is what a customer reads. Tools keep taking ``order_id``; their results
carry both, and the prompts tell the model to show the number.

The two sentences the customer reads without a model in between (the confirmation question and the parked reply,
``shared/customer_confirmation.py`` and ``shared/hitl.py``) are built from the tool's arguments, which hold the UUID.
:func:`display_input` gives them a copy with the number in its place. The lookup is scoped to the caller, so a
sentence can never name another customer's order, and it never raises: a failure leaves the arguments as they were,
because a display detail must not break the approval gate.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from shared.log_safe import log_safe

logger = logging.getLogger(__name__)


def _as_uuid(value: Any) -> str | None:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


async def order_number_for(user_email: str, order_id: Any) -> str | None:
    """The caller's own order's number, or None (not a UUID, not theirs, or the lookup failed)."""
    oid = _as_uuid(order_id)
    if oid is None or not user_email:
        return None
    try:
        from shared.db import get_pool

        return await get_pool().fetchval(
            """SELECT o.order_number FROM orders o JOIN users u ON u.id = o.user_id
                WHERE o.id = $1 AND lower(u.email) = lower($2)""",
            oid,
            user_email,
        )
    except Exception:
        logger.warning("order_refs.lookup_failed order_id=%s", log_safe(oid), exc_info=True)
        return None


async def display_input(user_email: str, tool_input: dict[str, Any] | None) -> dict[str, Any]:
    """A copy of ``tool_input`` with ``order_id`` replaced by the caller's order number, for sentences people read."""
    shown = dict(tool_input or {})
    number = await order_number_for(user_email, shown.get("order_id"))
    if number:
        shown["order_id"] = number
    return shown
