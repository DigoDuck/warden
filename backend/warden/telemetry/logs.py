"""JSON process logs through one structlog pipeline.

Native structlog events and foreign stdlib records (uvicorn, the SDKs, `logging.getLogger` in this
app) end in the same handler, so each line is one JSON object and the redaction is written once.

Imports `identity.broker` for `redact`, as `tracing.py` does, so `identity/` and `audit/` must
never import `warden.telemetry`.
"""

import contextlib
import json
import logging
import sys
import threading
import warnings
from datetime import UTC, date, datetime
from types import TracebackType
from typing import Final, TextIO

import structlog
from opentelemetry import trace
from structlog.typing import EventDict, Processor, WrappedLogger

from warden.config import get_settings
from warden.identity import broker

# Libraries whose DEBUG and INFO lines can carry whole request bodies or statements.
QUIET_LIBRARIES: Final = (
    "anthropic",
    "openai",
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    "urllib3",
    "docker",
    "sqlalchemy",
    "opentelemetry",
)

_UVICORN_LOGGERS: Final = ("uvicorn", "uvicorn.error", "uvicorn.access")

# Far deeper than any real event, and shallow enough that a container holding itself ends here
# instead of as a RecursionError in the JSON renderer, which `logging` lets reach the caller.
_MAX_DEPTH: Final = 32


def add_trace_context(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    """The current span's ids, encoded like `tasks.trace_id`; no keys when nothing is recorded."""
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def _scrub(value: object, depth: int = 0) -> object:
    """`value` as JSON-ready data with every string redacted. Never raises.

    The native chain runs in the caller's frame, and one caller is the worker's last-resort guard:
    an exception here would escape before its rollback. A value that cannot be processed becomes a
    placeholder naming the error's type, never the raw value (and never the error's message, which
    may quote it).
    """
    try:
        if depth > _MAX_DEPTH:
            raise RecursionError
        if isinstance(value, str):
            return broker.redact(value)
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, dict):
            return {
                str(_scrub(key, depth + 1)): _scrub(item, depth + 1) for key, item in value.items()
            }
        if isinstance(value, list | tuple | set):
            return [_scrub(item, depth + 1) for item in value]
        if isinstance(value, bytes | bytearray):
            return broker.redact(value.decode("utf-8", errors="replace"))
        if isinstance(value, date):
            return value.isoformat()
        # Stringify HERE, then redact: an object left for the renderer to stringify would be
        # turned into text after the scrub.
        return broker.redact(str(value))
    except Exception as exc:
        return f"[unredactable: {type(exc).__name__}]"


def redact_event_dict(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    return {str(_scrub(key)): _scrub(value) for key, value in event_dict.items()}


# Order matters. The bound context goes first so foreign records get it too; redaction comes after
# `format_exc_info`, because a traceback can only be scrubbed once it is a string; rendering (or
# handing over to the formatter) comes last. Never `dict_tracebacks`: it can include frame locals,
# where `broker.get_credential` holds a revealed secret.
SHARED_PROCESSORS: Final[tuple[Processor, ...]] = (
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
    add_trace_context,
)
# Redaction is in BOTH chains on purpose (it is idempotent): a process that never called
# `configure_logging()` still emits only redacted native events, and foreign records only pass
# through the final chain.
NATIVE_PROCESSORS: Final[tuple[Processor, ...]] = (
    *SHARED_PROCESSORS,
    structlog.processors.StackInfoRenderer(),
    structlog.processors.format_exc_info,
    redact_event_dict,
    structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
)
FINAL_PROCESSORS: Final[tuple[Processor, ...]] = (
    structlog.stdlib.ProcessorFormatter.remove_processors_meta,
    structlog.processors.format_exc_info,
    redact_event_dict,
    structlog.processors.JSONRenderer(),
)

structlog.configure(
    processors=list(NATIVE_PROCESSORS),
    logger_factory=structlog.stdlib.LoggerFactory(),
    wrapper_class=structlog.stdlib.BoundLogger,
    cache_logger_on_first_use=False,  # False: tests can swap processors
)


class JsonLineHandler(logging.StreamHandler[TextIO]):
    def handleError(self, record: logging.LogRecord) -> None:
        # The stdlib's version writes the raw message and arguments to stderr when a record
        # cannot be formatted (`log.warning("%d", token)`): a way around the redaction. Only the
        # logger's name and the error's type are safe to repeat.
        try:
            error = sys.exc_info()[0]
            line = {
                "timestamp": datetime.now(UTC).isoformat(),
                "level": "error",
                "event": "logging.failed",
                "logger": record.name,
                "error_type": error.__name__ if error else "unknown",
            }
            self.stream.write(json.dumps(line) + self.terminator)
            self.flush()
        except Exception:
            pass  # the stream itself is broken: there is nowhere left to report to


def _above_quiet_floor(record: logging.LogRecord) -> bool:
    # A handler filter rather than `setLevel` on those loggers: with ANTHROPIC_LOG=debug the SDK
    # sets its own level to DEBUG when it is imported, which happens after logging is configured,
    # and then logs whole request bodies.
    return record.levelno >= logging.WARNING or record.name.split(".")[0] not in QUIET_LIBRARIES


def _log_uncaught(
    exc_type: type[BaseException], exc: BaseException | None, traceback: TracebackType | None
) -> None:
    log = get_logger("warden")
    # Ctrl+C on Windows ends `asyncio.run` this way: a stop, not a crash.
    if issubclass(exc_type, KeyboardInterrupt):
        log.info("process.interrupted")
        return
    log.critical("process.uncaught_exception", exc_info=(exc_type, exc, traceback))


def _log_uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:  # the default hook ignores it too
        return
    _log_uncaught(args.exc_type, args.exc_value, args.exc_traceback)


def _log_unraisable(unraisable: "sys.UnraisableHookArgs") -> None:
    # An exception raised in a `__del__` or a finaliser has no caller. Python's default hook
    # prints its traceback to stderr as plain text: unredacted, outside the pipeline. The
    # interpreter calls this where a second exception is lost or fatal, so nothing escapes.
    with contextlib.suppress(BaseException):
        try:
            culprit = repr(unraisable.object)
        except Exception:
            culprit = "<unprintable object>"
        get_logger("warden").error(
            "process.unraisable_exception",
            error_type=unraisable.exc_type.__name__,
            where=f"{unraisable.err_msg or 'Exception ignored in'}: {culprit}",
            exc_info=(unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback),
        )


def _capture_warnings() -> None:
    # `logging` remembers that it captures in a module global and does nothing while that is set,
    # even if a `catch_warnings` block has since put `warnings.showwarning` back. Reset it first,
    # keeping whatever hook is current unless it is logging's own.
    current = warnings.showwarning
    logging.captureWarnings(False)
    if getattr(current, "__module__", None) != "logging":
        warnings.showwarning = current
    logging.captureWarnings(True)


def _let_stdout_print_anything() -> None:
    # stdout is where a CLI prints its result, and that result quotes model text. Redirected on
    # Windows, stdout is cp1252 with the `strict` error handler: one character outside it (a "≥"
    # in a summary) raised UnicodeEncodeError inside print() and killed a run that had succeeded.
    # stderr already escapes what it cannot encode; this gives stdout the same handler, so the
    # character comes out as `\u2265` in whatever encoding the platform chose. A stand-in stream
    # with no `reconfigure` (a test double) is left alone.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(errors="backslashreplace")


def configure_logging(level: str | None = None, *, stream: TextIO | None = None) -> None:
    """Make this process write every log line as redacted JSON. Safe to call again.

    `level` defaults to the `WARDEN_LOG_LEVEL` setting and `stream` to the current `sys.stdout`.
    Every entry point calls this once, so it is also where stdout stops being able to kill the
    process on a character it cannot encode.
    """
    # First: an invalid setting raises here, before anything has been touched. After the handler
    # is installed it would leave the process half configured.
    resolved_level = level or get_settings().warden_log_level
    handler = JsonLineHandler(stream or sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=SHARED_PROCESSORS, processors=FINAL_PROCESSORS
        )
    )
    handler.addFilter(_above_quiet_floor)
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(resolved_level)
    # uvicorn installs private plain-text handlers and stops propagation before it imports the
    # app: undo both so its lines (access lines carry query strings) go through the redaction.
    for name in _UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    _capture_warnings()
    _let_stdout_print_anything()
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_uncaught_in_thread
    sys.unraisablehook = _log_unraisable


def is_configured() -> bool:
    return any(isinstance(handler, JsonLineHandler) for handler in logging.getLogger().handlers)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger
