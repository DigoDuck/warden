"""Tracing (ADR-033, `tracing.py`) and process logs (`logs.py`) for the control plane."""

from warden.telemetry.logs import configure_logging, get_logger, is_configured
from warden.telemetry.tracing import (
    ALLOWED_ATTRIBUTES,
    SpanHandle,
    configure,
    remote_parent,
    safe_attributes,
    setup_tracing,
    span,
)

__all__ = [
    "ALLOWED_ATTRIBUTES",
    "SpanHandle",
    "configure",
    "configure_logging",
    "get_logger",
    "is_configured",
    "remote_parent",
    "safe_attributes",
    "setup_tracing",
    "span",
]
