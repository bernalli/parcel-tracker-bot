"""parcel-tracker-bot entry point."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    filters,
)

from parcel_tracker.bot import messages
from parcel_tracker.bot.handlers import register_handlers
from parcel_tracker.bot.health_commands import (
    cmd_health,
    cmd_health_detail,
    cmd_health_reset,
)
from parcel_tracker.bot.notify_commands import (
    cmd_notify_dispatch,
    on_notify_callback,
)
from parcel_tracker.config import Config
from parcel_tracker.core.detector import CourierDetector
from parcel_tracker.core.health import HealthManager, QuarantineThresholds
from parcel_tracker.core.rate_limiter import RateLimiter
from parcel_tracker.core.registry import TrackerRegistry
from parcel_tracker.db.health_repository import HealthRepository
from parcel_tracker.db.migrations import init_schema
from parcel_tracker.db.notification_repository import NotificationRepository
from parcel_tracker.db.repository import ParcelRepository, UserRepository
from parcel_tracker.db.settings_repository import SettingsRepository
from parcel_tracker.db.web_repository import WebRepository
from parcel_tracker.i18n import Translator, set_default_translator
from parcel_tracker.notifier.preferences import CooldownConfig, NotificationPreferences
from parcel_tracker.notifier.telegram import TelegramNotifier
from parcel_tracker.observability.exporter import ExporterConfig, start_metrics_exporter
from parcel_tracker.observability.logging import configure_logging
from parcel_tracker.trackers import register_builtins

logger = logging.getLogger(__name__)


async def _health_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sub-command dispatcher for the /health command family.

    /health           → list all trackers (cmd_health)
    /health <name>    → tracker detail (cmd_health_detail)
    /health reset <name> → admin reset (cmd_health_reset, strips 'reset' arg)
    """
    args = context.args or []
    if not args:
        await cmd_health(update, context)
        return
    if args[0].lower() == "reset":
        context.args = args[1:]
        await cmd_health_reset(update, context)
        return
    await cmd_health_detail(update, context)


def _register_health_handlers(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Register /health command family with sub-command dispatch."""
    application.add_handler(
        CommandHandler("health", _health_dispatch, filters=filters.UpdateType.MESSAGE)
    )


def _register_notify_handlers(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Register /notify command and inline-button callback."""
    application.add_handler(
        CommandHandler("notify", cmd_notify_dispatch, filters=filters.UpdateType.MESSAGE)
    )
    application.add_handler(CallbackQueryHandler(on_notify_callback, pattern=r"^notify:"))


LOCALE_ROOT = Path(__file__).parent / "i18n" / "locale"


def _resolve_plugin_dir(config: Config) -> Path:
    """Resolve the plugin overlay directory.

    Prefers the explicit ``$PARCEL_TRACKER_PLUGIN_DIR`` (per docs/plugins.md) and
    falls back to the path derived from the database location for backward compat.
    """
    env_dir = os.getenv("PARCEL_TRACKER_PLUGIN_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(config.database_path).parent.parent / "plugins"


async def build_bot_data(config: Config) -> dict[str, Any]:
    """Assemble all bot dependencies into a dict suitable for application.bot_data.

    Note: TelegramNotifier requires application.bot which only exists after
    Application.builder().build(); the notifier is therefore wired in main()
    after this helper returns.
    """
    set_default_translator(Translator(locale=config.default_language, locale_dir=LOCALE_ROOT))
    await init_schema(config.database_path)

    parcel_repo = ParcelRepository(config.database_path)
    user_repo = UserRepository(config.database_path)
    health_repo = HealthRepository(config.database_path)
    health = HealthManager(
        health_repo,
        thresholds=QuarantineThresholds(
            level1_failures=3,
            level1_hours=config.quarantine_3fail_hours,
            level2_failures=6,
            level2_hours=config.quarantine_6fail_hours,
            level3_failures=12,
            level3_hours=config.quarantine_12fail_hours,
        ),
    )

    registry = TrackerRegistry()
    http_client = register_builtins(registry, config)
    plugins_dir = _resolve_plugin_dir(config)
    if plugins_dir.exists():
        registry.load_from_directory(
            plugins_dir,
            inject={"http_client": http_client, "track17": registry.get_by_name("track17")},
        )
    detector = CourierDetector(registry)

    rate_limiter = RateLimiter(default_rate_per_min=config.rate_limit_default_per_min)
    for tracker_name, rate in config.rate_limit_overrides.items():
        rate_limiter.configure(tracker_name, rate)

    notification_repo = NotificationRepository(config.database_path)
    prefs = NotificationPreferences(
        repo=notification_repo,
        cooldown=CooldownConfig(minutes=0),
    )

    geocoder = None
    map_renderer = None
    if config.maps_enabled:
        from parcel_tracker.maps.geocoder import Geocoder  # noqa: PLC0415
        from parcel_tracker.maps.renderer import MapRenderer  # noqa: PLC0415

        dataset = Path(__file__).parent / "maps" / "data" / "cities1000.tsv"
        if dataset.exists():
            geocoder = Geocoder(dataset_path=dataset)
            map_renderer = MapRenderer(
                user_agent=config.map_user_agent,
                tile_url=config.osm_tile_url,
                tile_size=config.map_tile_size,
                tile_timeout=config.request_timeout,
            )
        else:
            logger.warning("maps enabled but dataset %s missing; maps disabled", dataset)

    return {
        "config": config,
        "parcel_repo": parcel_repo,
        "user_repo": user_repo,
        "health_repo": health_repo,
        "registry": registry,
        "detector": detector,
        "health": health,
        "rate_limiter": rate_limiter,
        "notification_repo": notification_repo,
        "prefs": prefs,
        "geocoder": geocoder,
        "map_renderer": map_renderer,
        "http_client": http_client,
        "settings": SettingsRepository(config.database_path),
        "web_repo": WebRepository(config.database_path),
        # NOTE: notifier added in main() after Application.builder().build()
    }


# Telegram /command listings shown in the client UI.
# Public list = visible to everyone.
# Admin functions live in the inline menu tree (callbacks), not in native commands.
# Italian translations are pushed under language_code='it'.
COMMANDS_PUBLIC_EN: list[tuple[str, str]] = [
    ("menu", "📋 Open the menu"),
    ("list", "📦 My parcels"),
    ("web", "🌐 Web dashboard"),
    ("help", "ℹ️ Help"),
]
COMMANDS_PUBLIC_IT: list[tuple[str, str]] = [
    ("menu", "📋 Apri il menu"),
    ("list", "📦 I miei pacchi"),
    ("web", "🌐 Dashboard web"),
    ("help", "ℹ️ Aiuto"),
]
COMMANDS_ADMIN_EXTRA_EN: list[tuple[str, str]] = []
COMMANDS_ADMIN_EXTRA_IT: list[tuple[str, str]] = []


def _to_bot_commands(pairs: list[tuple[str, str]]) -> list[BotCommand]:
    return [BotCommand(cmd, desc) for cmd, desc in pairs]


async def _heal_delivered_backlog(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Startup one-shot: stamp delivered_at + send a confirm prompt for DELIVERED
    parcels that predate the delivery-confirmation lifecycle. Never crashes boot."""
    from parcel_tracker.core.scheduler import reconcile_delivered_backlog  # noqa: PLC0415

    try:
        healed = await reconcile_delivered_backlog(application.bot_data)
        if healed:
            logger.info("startup: reconciled %d delivered parcel(s) missing delivered_at", healed)
    except Exception:  # noqa: BLE001 — never let startup reconciliation crash boot
        logger.warning("startup delivered-backlog reconciliation failed", exc_info=True)


async def _post_init(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Push the /command list to Telegram on startup.

    Public scope (BotCommandScopeDefault) → COMMANDS_PUBLIC_*.
    Admin functions are available only through the inline callback menu tree.
    Pushes both English (default) and Italian (language_code='it') variants.

    All Telegram calls are wrapped in try/except so a transient API failure does
    not crash startup — the bot will still run with stale or default commands.
    """
    config = application.bot_data.get("config")
    if config is None:
        logger.warning("post_init: no config in bot_data, skipping set_my_commands")
        return

    bot = application.bot

    # --- public scope only ---
    public_en = _to_bot_commands(COMMANDS_PUBLIC_EN)
    public_it = _to_bot_commands(COMMANDS_PUBLIC_IT)
    try:
        await bot.set_my_commands(public_en, scope=BotCommandScopeDefault())
    except Exception:  # noqa: BLE001
        logger.warning("set_my_commands(default, en) failed", exc_info=True)
    try:
        await bot.set_my_commands(public_it, scope=BotCommandScopeDefault(), language_code="it")
    except Exception:  # noqa: BLE001
        logger.warning("set_my_commands(default, it) failed", exc_info=True)

    # Clear stale per-chat command lists pushed by earlier versions via
    # BotCommandScopeChat (admins used to receive an expanded native list). A
    # chat-scoped list overrides the default scope, so without deleting it those
    # chats keep showing the old, larger list. Admin functions now live entirely
    # in the inline callback menu, so the slim default scope should apply to all.
    stale_chat_ids: set[int] = set()
    owner_id = getattr(config, "owner_id", None)
    if isinstance(owner_id, int):
        stale_chat_ids.add(owner_id)
    for admin_id in getattr(config, "admin_user_ids", frozenset()):
        if isinstance(admin_id, int):
            stale_chat_ids.add(admin_id)
    for chat_id in stale_chat_ids:
        for lc in (None, "it"):
            try:
                await bot.delete_my_commands(
                    scope=BotCommandScopeChat(chat_id=chat_id), language_code=lc
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "delete_my_commands(chat=%s, lc=%s) failed", chat_id, lc, exc_info=True
                )

    # One-shot: heal DELIVERED parcels that predate the delivery-confirmation lifecycle.
    await _heal_delivered_backlog(application)
    await _start_web(application)


async def _start_web(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Start the web dashboard in the bot's event loop when WEB_ENABLED is set."""
    config = application.bot_data.get("config")
    if config is None or not getattr(config, "web_enabled", False):
        return
    from parcel_tracker.web import WebServer  # noqa: PLC0415

    server = WebServer(application.bot_data, host=config.web_bind_host, port=config.web_port)
    try:
        await server.start()
    except OSError:
        logger.exception(
            "web dashboard could not listen on %s:%s; the bot keeps running without it",
            config.web_bind_host,
            config.web_port,
        )
        return
    application.bot_data["web_server"] = server
    logger.info("web dashboard available at %s", config.web_public_url)


async def _post_shutdown(application: Application[Any, Any, Any, Any, Any, Any]) -> None:
    """Release network resources on a clean shutdown."""
    server = application.bot_data.get("web_server")
    if server is not None:
        try:
            await server.stop()
        except Exception:  # noqa: BLE001 — shutdown must complete
            logger.warning("stopping the web dashboard failed", exc_info=True)
    client = application.bot_data.get("http_client")
    if client is not None:
        try:
            await client.close()
        except Exception:  # noqa: BLE001 — shutdown must complete
            logger.warning("closing the HTTP client failed", exc_info=True)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global error handler: log the exception and, if possible, notify the user."""
    logger.error("Unhandled exception while processing update", exc_info=context.error)
    message = getattr(update, "effective_message", None)
    if message is not None:
        try:
            await message.reply_text(messages.generic_error(), parse_mode="HTML")
        except Exception:  # noqa: BLE001 — never let the error handler raise
            logger.exception("Failed to deliver error message to user")


def main() -> None:
    config = Config.from_env()

    configure_logging(
        log_level=config.log_level,
        log_format=config.log_format,
        log_full_tracking_id=config.log_full_tracking_id,
    )
    start_metrics_exporter(
        ExporterConfig(
            enabled=config.metrics_enabled,
            host=config.metrics_bind_host,
            port=config.metrics_port,
        )
    )
    logger.info("Starting parcel-tracker-bot")

    bot_data = asyncio.run(build_bot_data(config))
    # Py3.12: asyncio.run closes the event loop. PTB v21 run_polling internally
    # calls asyncio.get_event_loop(), which raises RuntimeError on Py3.12 when no
    # loop is set. Re-establish one before run_polling. (On Py<=3.11 get_event_loop
    # auto-created a loop; Py3.12 enforces explicit loop management.)
    asyncio.set_event_loop(asyncio.new_event_loop())

    application = (
        Application.builder()
        .token(config.telegram_bot_token)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    user_repo = bot_data["user_repo"]

    async def _language_for(user_id: int) -> str:
        return str(await user_repo.get_language(user_id, default=config.default_language))

    notifier = TelegramNotifier(bot=application.bot, language_for=_language_for)
    bot_data["notifier"] = notifier
    application.bot_data.update(bot_data)

    register_handlers(
        application,
        config=config,
        parcel_repo=bot_data["parcel_repo"],
        user_repo=bot_data["user_repo"],
        registry=bot_data["registry"],
    )
    _register_health_handlers(application)
    _register_notify_handlers(application)
    application.add_error_handler(on_error)

    # Local import to avoid circular dependency at module level
    from parcel_tracker.core.scheduler import check_updates  # noqa: PLC0415

    assert application.job_queue is not None  # job-queue extra guarantees this
    application.job_queue.run_repeating(
        check_updates,
        interval=config.check_interval_minutes * 60,
        first=60,
        name="check_updates",
    )

    logger.info("Bot running (long polling)")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
