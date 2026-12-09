"""Guided text input: "send me the new name", "send the user ID to authorise", …

A button that needs free text stores a *pending* action in ``user_data``; the
next text message is consumed as its value. Pending actions expire after
PENDING_TTL_S and are dropped when the user taps any other button, so an
abandoned prompt can never swallow a message sent much later (say, a pasted
tracking number becoming a parcel name or an authorised user ID).
"""

from __future__ import annotations

import time
from typing import Any

PENDING_KEY = "pending"
PENDING_CHAT_KEY = "pending_chat_id"
PENDING_TTL_S = 600.0


def set_pending(context: Any, action: str, *, chat_id: int | None = None, **values: str) -> None:
    """Arm a guided input; replaces any earlier one."""
    if context.user_data is None:
        return
    context.user_data[PENDING_KEY] = {"action": action, **values, "at": time.monotonic()}
    if chat_id is None:
        context.user_data.pop(PENDING_CHAT_KEY, None)
    else:
        context.user_data[PENDING_CHAT_KEY] = chat_id


def pop_pending(context: Any, *, chat_id: int | None = None) -> dict[str, Any] | None:
    """Consume the pending action, or None when absent, wrong chat, or expired."""
    data = getattr(context, "user_data", None)
    if not data:
        return None
    expected_chat = data.pop(PENDING_CHAT_KEY, None)
    pending = data.pop(PENDING_KEY, None)
    if not pending:
        return None
    if expected_chat is not None and chat_id is not None and expected_chat != chat_id:
        return None
    armed = pending.get("at")
    if isinstance(armed, int | float) and time.monotonic() - armed > PENDING_TTL_S:
        return None
    return dict(pending)


def clear_pending(context: Any) -> None:
    data = getattr(context, "user_data", None)
    if data:
        data.pop(PENDING_KEY, None)
        data.pop(PENDING_CHAT_KEY, None)
