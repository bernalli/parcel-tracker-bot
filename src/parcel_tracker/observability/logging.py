"""structlog setup: intercept stdlib logging, output JSON in prod / console in dev."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
from typing import Any

import structlog
from structlog.types import Processor

# Standard kwargs accepted by `logging.Logger._log` — anything else is shuttled
# into the `extra` dict by the patched `_log` below.
_STDLIB_LOG_KWARGS = frozenset({"exc_info", "extra", "stack_info", "stacklevel"})

_original_log = logging.Logger._log


def _log_with_kwargs(
    self: logging.Logger,
    level: int,
    msg: object,
    args: tuple[Any, ...],
    **kwargs: Any,
) -> None:
    """Wrap stdlib `Logger._log` to forward unknown kwargs via the `extra` dict.

    This makes `logger.info("event", tracker="dhl")` work on stdlib loggers, so the
    extra fields are surfaced by the structlog `ExtraAdder` processor in the
    foreign-pre-chain. Stdlib-native kwargs (`exc_info`, `extra`, `stack_info`,
    `stacklevel`) are passed through unchanged.
    """
    extra = dict(kwargs.pop("extra", None) or {})
    for key in list(kwargs):
        if key not in _STDLIB_LOG_KWARGS:
            extra[key] = kwargs.pop(key)
    if extra:
        kwargs["extra"] = extra
    _original_log(self, level, msg, args, **kwargs)


# Tracking-code shape: 8-40 upper-case letters/digits with at least 3 digits
# (UPU S10, UPS 1Z…, numeric AWBs). Uses alphanumeric boundaries so tokens next
# to underscores are still redacted while lowercase words stay untouched.
_TRACKING_LIKE = re.compile(r"(?<![A-Za-z0-9])(?=(?:[A-Z]*\d){3})[A-Z0-9]{8,40}(?![A-Za-z0-9])")

_STANDARD_LOG_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "exc_text",
    "stack_info",
}


def _bool_flag(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _redact_text(text: str, *, full: bool) -> str:
    if full:
        return text
    return _TRACKING_LIKE.sub(lambda m: _hash_with_flag(m.group(0), full=full), text)


_HASHED_EVENT_KEYS = frozenset({"tracking_id", "tracking_number"})


def _redact_value(value: Any, *, full: bool) -> Any:
    if isinstance(value, str):
        return _redact_text(value, full=full)
    if isinstance(value, dict):
        return {
            k: (
                _hash_with_flag(v, full=full)
                if k in _HASHED_EVENT_KEYS and isinstance(v, str)
                else _redact_value(v, full=full)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(v, full=full) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v, full=full) for v in value)
    return value


class TrackingIdRedactor(logging.Filter):
    """Replace tracking-code-like tokens in every record with their hash.

    Applied on the root handler so it covers every call site, structured
    ``structlog`` event dicts, ``extra`` fields, and messages built from
    exceptions (httpx errors embed the request URL, query string included).
    Disabled when ``LOG_FULL_TRACKING_ID=true`` (or ``1``/``yes``/``on``).
    """

    def __init__(self, *, log_full_tracking_id: bool | None = None) -> None:
        super().__init__()
        self._log_full = log_full_tracking_id

    def _is_full(self) -> bool:
        if self._log_full is not None:
            return self._log_full
        return _bool_flag(os.getenv("LOG_FULL_TRACKING_ID"))

    def filter(self, record: logging.LogRecord) -> bool:
        full = self._is_full()
        if full:
            return True
        for key in list(record.__dict__):
            if key in _STANDARD_LOG_ATTRS:
                continue
            val = record.__dict__[key]
            if key in ("tracking_id", "tracking_number") and isinstance(val, str):
                record.__dict__[key] = _hash_with_flag(val, full=False)
            elif isinstance(val, (str, dict, list, tuple)):
                record.__dict__[key] = _redact_value(val, full=False)
        if isinstance(record.msg, dict):
            record.msg = _redact_value(record.msg, full=False)
            return True
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            return True
        if record.exc_info:
            # Exception text often carries the code (e.g. the request URL), so the
            # traceback is rendered here, redacted, and folded into the message.
            message += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = None
        record.msg = _redact_text(message, full=False)
        record.args = None
        return True


def configure_logging(
    *,
    log_level: str = "INFO",
    log_format: str = "json",
    log_full_tracking_id: bool | None = None,
) -> None:
    """
    Configure structlog to intercept stdlib logging.

    Args:
        log_level: Standard log level name (DEBUG/INFO/WARNING/ERROR).
        log_format: 'json' for Docker/production or 'console' for dev (colored if TTY).
        log_full_tracking_id: Optional override for LOG_FULL_TRACKING_ID env var.
    """
    # Patch stdlib Logger so foreign callers can pass kwargs (forwarded as `extra`).
    logging.Logger._log = _log_with_kwargs  # type: ignore[assignment,method-assign]

    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)

    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.ExtraAdder(),
        timestamper,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    renderer: Processor
    if log_format == "json":
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(TrackingIdRedactor(log_full_tracking_id=log_full_tracking_id))
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared_processors,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                renderer,
            ],
        )
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, log_level.upper()))

    logging.getLogger("httpx").setLevel(logging.WARNING)


def _hash_with_flag(tracking_id: str, *, full: bool) -> str:
    if full:
        return tracking_id
    return hashlib.sha256(tracking_id.encode("utf-8")).hexdigest()[:12]


def hash_tracking_id(tracking_id: str) -> str:
    """Hash a tracking ID for privacy in structured logs.

    Returns SHA-256 truncated to 12 hex chars by default.
    Returns the raw tracking_id if env LOG_FULL_TRACKING_ID is enabled.
    """
    return _hash_with_flag(tracking_id, full=_bool_flag(os.getenv("LOG_FULL_TRACKING_ID")))
