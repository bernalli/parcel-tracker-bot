"""Inline callback query dispatcher.

Routes callback_data of the form:

    nav:<section>          → navigate to a menu section
    action:<name>          → invoke a command (cmd_list / cmd_help / ...)
    prompt:<name>          → show a usage prompt for a text-arg command
    parcel:<action>:<tn>   → per-parcel action (refresh / events / remove)
    confirm:<action>:<tn>  → delivery-confirmation action (yes / no / undo)

Telegram catch-all is constrained at registration time (handlers.py) to those
five prefixes via a regex pattern so that other prefix-specific callbacks
(notify:*) are not shadowed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from parcel_tracker.bot import messages

# These cmd_* are imported for module-namespace lookup via _get_action_handler /
# _get_parcel_handler (resolved with getattr at dispatch time). They are not
# referenced directly in this module's body; the noqa suppresses ruff's F401.
from parcel_tracker.bot.admin_commands import (
    cmd_clean,  # noqa: F401  (lazy lookup target)
    cmd_cleanall,  # noqa: F401  (lazy lookup target)
    cmd_delivered,  # noqa: F401  (lazy lookup target)
    cmd_stats,  # noqa: F401  (lazy lookup target)
)
from parcel_tracker.bot.auth_commands import (
    cmd_users,  # noqa: F401  (lazy lookup target)
    cmd_whoami,  # noqa: F401  (lazy lookup target)
)
from parcel_tracker.bot.keyboards import (
    admin_submenu,
    main_menu,
    settings_submenu,
    users_submenu,
)
from parcel_tracker.bot.navigation_commands import (
    cmd_help,  # noqa: F401  (lazy lookup target)
    cmd_map,  # noqa: F401  (lazy lookup target)
)
from parcel_tracker.bot.notify_commands import (
    cmd_notify_dispatch,  # noqa: F401  (lazy lookup target)
)
from parcel_tracker.bot.parcel_commands import (
    _active_limit_reached,
    added_message,
    cmd_checkall,  # noqa: F401  (lazy lookup target)
    cmd_events,  # noqa: F401  (lazy lookup target)
    cmd_history,  # noqa: F401  (lazy lookup target)
    cmd_list,  # noqa: F401  (lazy lookup target)
    cmd_remove,  # noqa: F401  (lazy lookup target)
)
from parcel_tracker.bot.pending import clear_pending, set_pending
from parcel_tracker.bot.roles import is_admin
from parcel_tracker.bot.seller_commands import (
    ask_detail,
    cmd_export,  # noqa: F401  (lazy lookup target)
    cmd_web,  # noqa: F401  (lazy lookup target)
    share_parcel,
    show_details_menu,
    toggle_seller_mode,  # noqa: F401  (lazy lookup target)
)
from parcel_tracker.i18n import _

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)


def _back_keyboard(callback_data: str = "nav:main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(_("⬅️ Back"), callback_data=callback_data)]])


def _back_only_keyboard() -> InlineKeyboardMarkup:
    return _back_keyboard()


def _is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if user is None:
        return False
    return is_admin(context.bot_data.get("config"), user.id)


async def _edit(query: Any, text: str, reply_markup: InlineKeyboardMarkup | None) -> None:
    """Edit the callback message; tolerate Telegram 'message is not modified' errors."""
    await messages.safe_edit_text(query, text, reply_markup=reply_markup)


def _private_prompt_chat_id(query: Any) -> tuple[bool, int | None]:
    """Return (is_private_or_headless, chat_id) for guided text-input prompts."""
    from telegram.constants import ChatType  # noqa: PLC0415

    chat = getattr(getattr(query, "message", None), "chat", None)
    if chat is None:
        return True, None
    if getattr(chat, "type", ChatType.PRIVATE) != ChatType.PRIVATE:
        return False, None
    return True, getattr(chat, "id", None)


# --- nav:* handlers --------------------------------------------------------


async def _nav_main(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    is_admin = _is_admin(update, context)
    await _edit(query, messages.menu_header(), main_menu(is_admin=is_admin))


async def _show_picker(  # noqa: PLR0913
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action: str,
    *,
    title: str,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
    page: int = 0,
    page_action: str | None = None,
) -> None:
    from parcel_tracker.bot.keyboards import parcel_picker_keyboard  # noqa: PLC0415

    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    repo = context.bot_data["parcel_repo"]
    parcels = await repo.list_active_for_user(user_id=user.id)
    await _edit(
        query,
        title,
        parcel_picker_keyboard(
            parcels, action, extra_rows=extra_rows, page=page, page_action=page_action
        ),
    )


async def _nav_parcels(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, page: int = 0
) -> None:
    # My-parcels view: the clickable parcel picker plus a force-scan-all action
    # (the scheduler also runs every 30 min; this lets the user trigger it now).
    footer = [
        [
            InlineKeyboardButton(_("➕ Add parcel"), callback_data="prompt:add"),
            InlineKeyboardButton(_("📦 History"), callback_data="action:history"),
        ],
        [InlineKeyboardButton(_("🔄 Refresh all"), callback_data="action:checkall")],
        [InlineKeyboardButton(_("⬅️ Back"), callback_data="nav:main")],
    ]
    await _show_picker(
        update,
        context,
        "open",
        title=messages.menu_section_parcels(),
        extra_rows=footer,
        page=page,
        page_action="nav:parcels",
    )


async def _nav_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    settings = context.bot_data.get("settings")
    user = update.effective_user
    seller = bool(settings is not None and user is not None and await settings.seller_mode(user.id))
    await _edit(query, messages.menu_section_settings(), settings_submenu(seller_mode=seller))


async def _nav_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not _is_admin(update, context):
        await _edit(query, messages.unauthorized(), _back_only_keyboard())
        return
    await _edit(query, messages.menu_section_admin(), admin_submenu())


async def _nav_maps(update: Update, context: ContextTypes.DEFAULT_TYPE, *, page: int = 0) -> None:
    await _show_picker(
        update, context, "map", title=messages.menu_maps_title(), page=page, page_action="nav:maps"
    )


async def _nav_cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from parcel_tracker.bot.keyboards import cleanup_submenu  # noqa: PLC0415

    query = update.callback_query
    if query is None:
        return
    if not await _admin_gate(update, context):
        return
    await _edit(query, messages.menu_section_admin(), cleanup_submenu())


async def _nav_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not await _admin_gate(update, context):
        return
    await cmd_users(update, context)


# --- action:* handlers -----------------------------------------------------


async def _action_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Show a language picker (buttons), not a typed-command hint — button-first UX.
    from parcel_tracker.bot.keyboards import language_picker  # noqa: PLC0415
    from parcel_tracker.bot.lang_command import LOCALE_ROOT  # noqa: PLC0415
    from parcel_tracker.i18n import available_locales  # noqa: PLC0415

    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    user_repo = context.bot_data["user_repo"]
    config = context.bot_data.get("config")
    current = await user_repo.get_language(
        user.id, default=getattr(config, "default_language", "en") or "en"
    )
    locales = available_locales(LOCALE_ROOT)
    await _edit(query, messages.lang_current(current, locales), language_picker(locales, current))


async def _action_health(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Local import to avoid circular dep at module import time.
    from parcel_tracker.bot.health_commands import cmd_health  # noqa: PLC0415

    context.args = []
    await cmd_health(update, context)


async def _action_notify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = []
    await cmd_notify_dispatch(update, context)


async def _admin_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return True iff caller is admin; otherwise reply with unauthorised."""
    if _is_admin(update, context):
        return True
    query = update.callback_query
    if query is not None:
        await _edit(query, messages.unauthorized(), _back_only_keyboard())
    return False


async def _action_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    query = update.callback_query
    if query is None:
        return
    user_repo = context.bot_data["user_repo"]
    user_ids = await user_repo.get_allowed_user_ids()
    text = (
        "\n".join(f"• <code>{uid}</code>" for uid in user_ids) if user_ids else messages.no_users()
    )
    # Render the list WITH the Authorise/Revoke keyboard so user management is
    # reachable by buttons (it was dead code: no handler ever showed users_submenu).
    await _edit(query, text, users_submenu())


async def _action_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    await cmd_stats(update, context)


async def _action_delivered(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    await cmd_delivered(update, context)


async def _action_clean(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    await cmd_clean(update, context)


async def _action_cleanall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # 'Remove all' is destructive — confirm before executing.
    if not await _admin_gate(update, context):
        return
    from parcel_tracker.bot.keyboards import cleanall_confirm  # noqa: PLC0415

    query = update.callback_query
    if query is None:
        return
    await _edit(query, messages.cleanall_confirm_prompt(), cleanall_confirm())


async def _action_cleanall_do(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    await cmd_cleanall(update, context)


async def _action_whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_whoami(update, context)


async def _action_adduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    query = update.callback_query
    ok_chat, chat_id = _private_prompt_chat_id(query)
    if not ok_chat:
        if query is not None:
            await _edit(query, messages.private_chat_only(), _back_only_keyboard())
        return
    set_pending(context, "adduser", chat_id=chat_id)
    if query is not None:
        await _edit(query, messages.prompt_adduser_value(), _back_keyboard("action:users"))


async def _action_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _admin_gate(update, context):
        return
    query = update.callback_query
    ok_chat, chat_id = _private_prompt_chat_id(query)
    if not ok_chat:
        if query is not None:
            await _edit(query, messages.private_chat_only(), _back_only_keyboard())
        return
    set_pending(context, "revoke", chat_id=chat_id)
    if query is not None:
        await _edit(query, messages.prompt_revoke_value(), _back_keyboard("action:users"))


async def _action_forgetme_do(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from parcel_tracker.bot.privacy_commands import erase_my_data  # noqa: PLC0415

    await erase_my_data(update, context)


def _get_action_handler(name: str):  # type: ignore[no-untyped-def]
    """Resolve an action name to its handler at dispatch time.

    Resolved lazily through this module's namespace so tests can patch
    the cmd_* references via patch.object(callbacks, ...).
    """
    # Mapping of action name → attribute name in this module.
    table = {
        "list": "cmd_list",
        "checkall": "cmd_checkall",
        "history": "cmd_history",
        "help": "cmd_help",
        "map": "cmd_map",
        "health": "_action_health",
        "notify": "_action_notify",
        "lang": "_action_lang",
        "users": "_action_users",
        "stats": "_action_stats",
        "delivered": "_action_delivered",
        "clean": "_action_clean",
        "cleanall": "_action_cleanall",
        "cleanall_do": "_action_cleanall_do",
        "whoami": "_action_whoami",
        "adduser": "_action_adduser",
        "revoke": "_action_revoke",
        "forgetme_do": "_action_forgetme_do",
        "sellermode": "toggle_seller_mode",
        "web": "cmd_web",
        "export": "cmd_export",
    }
    attr = table.get(name)
    if attr is None:
        return None
    import sys  # noqa: PLC0415

    return getattr(sys.modules[__name__], attr, None)


# --- prompt:* handlers -----------------------------------------------------


_PROMPT_TEXTS: dict[str, object] = {
    "add": messages.prompt_add,
}


async def _handle_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, name: str) -> None:
    query = update.callback_query
    if query is None:
        return
    fn = _PROMPT_TEXTS.get(name)
    if fn is None:
        logger.debug("Unknown prompt: %s", name)
        await _edit(query, messages.menu_header(), main_menu(is_admin=_is_admin(update, context)))
        return
    text = fn()  # type: ignore[operator]
    await _edit(query, text, _back_only_keyboard())


# --- parcel:<action>:<tn> handlers -----------------------------------------


# Keyed by (user, code): two users tracking the same code must not block each other.
_REFRESH_IN_FLIGHT: set[tuple[int, str]] = set()


async def _refresh_parcel(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tracking_number: str
) -> None:
    """Live single-parcel check (rate-limit + quarantine aware), then re-render the card."""
    # Lazy import to avoid circular dependency (scheduler → notifier → bot → callbacks).
    # check_parcel_now is also looked up via globals() so tests can monkeypatch it.
    from parcel_tracker.core import scheduler as _sched  # noqa: PLC0415

    _check_parcel_now = globals().get("check_parcel_now", _sched.check_parcel_now)
    from parcel_tracker.bot.keyboards import parcel_actions_keyboard  # noqa: PLC0415

    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    repo = context.bot_data["parcel_repo"]
    parcel = await repo.get_for_user(tracking_number, user_id=user.id)
    if parcel is None:
        await _edit(query, messages.parcel_not_found(tracking_number), _back_only_keyboard())
        return
    key = (user.id, tracking_number)
    if key in _REFRESH_IN_FLIGHT:
        return  # the message already shows "checking…"
    from parcel_tracker.bot import throttle  # noqa: PLC0415

    wait = throttle.REFRESH.wait_seconds(user.id)
    if wait:
        await _edit(
            query,
            messages.try_again_in(wait) + "\n\n" + messages.parcel_detail_card(parcel),
            parcel_actions_keyboard(tracking_number),
        )
        return
    _REFRESH_IN_FLIGHT.add(key)
    try:
        await _edit(query, messages.refresh_in_progress(), None)
        outcome = await _check_parcel_now(
            context.bot_data, user_id=user.id, tracking_number=tracking_number
        )
    finally:
        _REFRESH_IN_FLIGHT.discard(key)
    parcel = await repo.get_for_user(tracking_number, user_id=user.id)
    if outcome is None or parcel is None:
        await _edit(query, messages.parcel_not_found(tracking_number), _back_only_keyboard())
        return
    card = messages.parcel_detail_card(parcel)
    if outcome == "quarantined":
        card = messages.refresh_quarantined() + "\n\n" + card
    elif outcome in ("failed", "no_tracker"):
        card = messages.refresh_failed() + "\n\n" + card
    await _edit(query, card, parcel_actions_keyboard(tracking_number))


def _get_parcel_handler(action: str):  # type: ignore[no-untyped-def]
    """Resolve parcel:<action>:<tn> action to its cmd_* handler.

    Looked up lazily through the module namespace so tests can patch
    the cmd_* references via patch.object(callbacks, ...).
    """
    table = {
        "events": "cmd_events",
        "remove": "cmd_remove",
        "map": "cmd_map",
    }
    attr = table.get(action)
    if attr is None:
        return None
    import sys  # noqa: PLC0415

    return getattr(sys.modules[__name__], attr, None)


def _clear_name_pending_if_matching(
    context: ContextTypes.DEFAULT_TYPE, tracking_number: str
) -> None:
    """Remove a pending ``name`` prompt from user_data if it matches *tracking_number*.

    Called from both the ``skipname`` and ``undo`` branches so the condition
    lives in exactly one place.
    """
    if context.user_data is None:
        return
    pend = context.user_data.get("pending")
    if pend and pend.get("action") == "name" and pend.get("tn") == tracking_number:
        context.user_data.pop("pending", None)


async def _open_parcel(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tracking_number: str
) -> None:
    """Show the detail card for a single parcel (ownership-scoped)."""
    from parcel_tracker.bot.keyboards import parcel_actions_keyboard  # noqa: PLC0415

    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    repo = context.bot_data["parcel_repo"]
    parcel = await repo.get_for_user(tracking_number, user_id=user.id)
    if parcel is None:
        await _edit(query, messages.parcel_not_found(tracking_number), _back_only_keyboard())
        return
    await _edit(
        query, messages.parcel_detail_card(parcel), parcel_actions_keyboard(tracking_number)
    )


async def _handle_parcel_skipname(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tracking_number: str
) -> None:
    _clear_name_pending_if_matching(context, tracking_number)
    query = update.callback_query
    if query is not None:
        await _edit(query, added_message(tracking_number, context), None)


async def _handle_parcel_rename(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tracking_number: str
) -> None:
    query = update.callback_query
    ok_chat, chat_id = _private_prompt_chat_id(query)
    if not ok_chat:
        if query is not None:
            await _edit(query, messages.private_chat_only(), _back_only_keyboard())
        return
    set_pending(context, "rename", chat_id=chat_id, tn=tracking_number)
    if query is not None:
        await _edit(
            query,
            messages.prompt_rename_value(tracking_number),
            _back_keyboard(f"parcel:open:{tracking_number}"),
        )


async def _handle_parcel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action: str,
    tracking_number: str,
) -> None:
    direct = {
        "skipname": _handle_parcel_skipname,
        "rename": _handle_parcel_rename,
        "open": _open_parcel,
        "refresh": _refresh_parcel,
        "share": share_parcel,
        "details": show_details_menu,
    }.get(action)
    if direct is not None:
        await direct(update, context, tracking_number)
        return
    handler = _get_parcel_handler(action)
    if handler is None:
        logger.debug("Unknown parcel action: %s", action)
        return
    context.args = [tracking_number]
    await handler(update, context)


# --- main dispatcher -------------------------------------------------------


_NAV_HANDLERS = {
    "main": _nav_main,
    "parcels": _nav_parcels,
    "settings": _nav_settings,
    "admin": _nav_admin,
    "maps": _nav_maps,
    "cleanup": _nav_cleanup,
    "users": _nav_users,
}


async def _dispatch_nav(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    section = parts[1] if len(parts) >= 2 else "main"
    handler = _NAV_HANDLERS.get(section)
    if handler is None:
        logger.debug("Unknown nav section: %s", section)
        return
    if section in ("parcels", "maps") and len(parts) >= 3:  # noqa: PLR2004
        try:
            page = max(0, int(parts[2]))
        except ValueError:
            page = 0
        await handler(update, context, page=page)  # type: ignore[call-arg]
        return
    await handler(update, context)


async def _dispatch_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    name = parts[1] if len(parts) >= 2 else ""
    handler = _get_action_handler(name)
    if handler is None:
        logger.debug("Unknown action: %s", name)
        return
    await handler(update, context)


async def _dispatch_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    name = parts[1] if len(parts) >= 2 else ""
    await _handle_prompt(update, context, name)


async def _dispatch_parcel(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    if len(parts) < 3:
        logger.debug("Malformed parcel callback: %s", ":".join(parts))
        return
    await _handle_parcel(update, context, parts[1], parts[2])


async def _dispatch_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    if len(parts) < 3:
        return
    action, tracking_number = parts[1], parts[2]
    repo = context.bot_data["parcel_repo"]
    query = update.callback_query
    if query is None:
        return
    # Defense-in-depth: ownership check before any write.
    user_id = query.from_user.id
    parcel = await repo.get_for_user(tracking_number, user_id=user_id)
    if parcel is None:
        await _edit(query, messages.parcel_not_found(tracking_number), None)
        return
    if action == "yes":
        from datetime import UTC, datetime  # noqa: PLC0415

        await repo.set_delivered(tracking_number, datetime.now(UTC), user_id=user_id)
        await repo.deactivate(tracking_number, user_id=user_id)
        await _edit(query, messages.delivered_archived(tracking_number), None)
    elif action == "no":
        if not parcel.is_active:
            limit = await _active_limit_reached(context, user_id)
            if limit is not None:
                await _edit(query, messages.max_active_reached(limit), None)
                return
        await repo.set_disputed(tracking_number, True, user_id=user_id)
        await repo.reactivate(tracking_number, user_id=user_id)
        await _edit(query, messages.delivery_kept_tracking(tracking_number), None)
    elif action == "undo":
        _clear_name_pending_if_matching(context, tracking_number)
        await repo.deactivate(tracking_number, user_id=user_id)
        await _edit(query, messages.parcel_undone(tracking_number), None)


async def _dispatch_setlang(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    from parcel_tracker.bot.keyboards import language_picker  # noqa: PLC0415
    from parcel_tracker.bot.lang_command import LOCALE_ROOT, set_user_language  # noqa: PLC0415
    from parcel_tracker.i18n import available_locales  # noqa: PLC0415

    locale = parts[1] if len(parts) >= 2 else ""  # noqa: PLR2004
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return
    locales = available_locales(LOCALE_ROOT)
    if locale not in locales:
        return
    await set_user_language(context.bot_data["user_repo"], user.id, locale)
    await _edit(query, messages.lang_changed(locale), language_picker(locales, locale))


async def _dispatch_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, parts: list[str]
) -> None:
    if len(parts) < 3:
        return
    await ask_detail(update, context, parts[1], parts[2])


_PREFIX_DISPATCH = {
    "nav": _dispatch_nav,
    "action": _dispatch_action,
    "prompt": _dispatch_prompt,
    "parcel": _dispatch_parcel,
    "confirm": _dispatch_confirm,
    "setlang": _dispatch_setlang,
    "detail": _dispatch_detail,
}


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Dispatch inline keyboard callbacks based on callback_data prefix."""
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    data = query.data or ""
    logger.debug("Callback received: %s", data)
    # Any tap abandons a half-finished guided input (rename, authorise, …); the
    # handler below arms a new one if this button asks for text.
    clear_pending(context)

    parts = data.split(":", 2)
    prefix = parts[0] if parts else ""
    dispatcher = _PREFIX_DISPATCH.get(prefix)
    if dispatcher is None:
        logger.debug("Unknown callback prefix: %s", prefix)
        return
    await dispatcher(update, context, parts)
