"""Structured JSON logging without secrets, tool arguments, or response payloads."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime

from network_rail_mcp.config import LONDON_TZ

LOGGER_NAME = "network_rail_mcp"


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure single-line structured logging and silence noisy HTTP URL logs."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False

    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)

    # Prevent httpx/httpcore from logging full request URLs or headers.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return logger


def log_tool_call(
    *,
    tool: str,
    ok: bool,
    duration_ms: float,
    error_kind: str | None = None,
) -> None:
    """Emit exactly one structured log line per tool invocation.

    Intentionally excludes arguments, station codes, service IDs, payloads, and keys.
    """
    logger = logging.getLogger(LOGGER_NAME)
    record = {
        "ts": datetime.now(LONDON_TZ).isoformat(timespec="seconds"),
        "event": "tool_call",
        "tool": tool,
        "ok": ok,
        "duration_ms": round(duration_ms, 1),
        "error_kind": error_kind,
    }
    logger.info(json.dumps(record, separators=(",", ":")))
