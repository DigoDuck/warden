"""JSON process logs through one structlog pipeline."""

import logging
from typing import Final, TextIO

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

QUIET_LIBRARIES: Final = (
    "anthropic",
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    "urllib3",
    "docker",
    "sqlalchemy",
    "opentelemetry",
)


def add_trace_context(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    return event_dict


def redact_event_dict(logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
    return event_dict


SHARED_PROCESSORS: Final[tuple[Processor, ...]] = (
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
    add_trace_context,
)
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
    pass


def configure_logging(level: str | None = None, *, stream: TextIO | None = None) -> None:
    pass


def is_configured() -> bool:
    return False


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    logger: structlog.stdlib.BoundLogger = structlog.stdlib.get_logger(name)
    return logger
