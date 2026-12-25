"""Application log output: ``app.*`` loggers write JSON lines to stdout at INFO.

Modules log with ``logging.getLogger(__name__)`` and pass context in ``extra=``.
Without this setup Python's default WARNING level drops every ``logger.info``
call, and the standard formatter would drop the ``extra`` fields anyway.

Uvicorn's own loggers (``uvicorn``, ``uvicorn.access``) keep uvicorn's handlers
and format. Fargate ships stdout to CloudWatch, where the JSON fields can be
filtered (``{ $.message = "alert created" }``) or queried in Logs Insights.
"""

from __future__ import annotations

import logging
import sys

from pythonjsonlogger.json import JsonFormatter

APP_LOGGER = "app"
_HANDLER_NAME = "app-json-stdout"


def configure_logging() -> None:
    """Attach the JSON stdout handler to the ``app`` logger. Safe to call repeatedly."""
    logger = logging.getLogger(APP_LOGGER)
    logger.setLevel(logging.INFO)
    if any(h.get_name() == _HANDLER_NAME for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(
        JsonFormatter(
            "{asctime}{levelname}{name}{message}",
            style="{",
            rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
        )
    )
    logger.addHandler(handler)
    # Propagation stays on so pytest's caplog (a root handler) still sees records.
    # The root logger has no handlers in production, so nothing prints twice.
