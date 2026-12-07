"""Structured JSON logging configuration via structlog."""

import logging
import sys

import structlog


class _DynamicStdout:
    """Resolve sys.stdout dynamically so test capture (capsys) never caches a closed buffer."""

    def write(self, msg: str) -> int:
        return sys.stdout.write(msg)

    def flush(self) -> None:
        sys.stdout.flush()


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structlog to emit JSON logs to stdout."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=_DynamicStdout()),
        cache_logger_on_first_use=False,
    )
