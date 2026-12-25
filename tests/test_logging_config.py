"""App log output: ``app.*`` INFO records reach stdout as JSON with their extras."""

import io
import json
import logging

from app.logging_config import _HANDLER_NAME, APP_LOGGER, configure_logging
from app.main import create_app


def _json_handler() -> logging.StreamHandler:
    handlers = [h for h in logging.getLogger(APP_LOGGER).handlers if h.get_name() == _HANDLER_NAME]
    assert len(handlers) == 1
    return handlers[0]


def test_app_startup_emits_info_as_json_with_extras():
    create_app()
    handler = _json_handler()
    buf = io.StringIO()
    old = handler.setStream(buf)
    try:
        logging.getLogger("app.alerts.engine").info(
            "alert created", extra={"alert_id": "a1", "farm_id": "f1"}
        )
    finally:
        handler.setStream(old)

    record = json.loads(buf.getvalue().strip())
    assert record["message"] == "alert created"
    assert record["level"] == "INFO"
    assert record["logger"] == "app.alerts.engine"
    assert record["alert_id"] == "a1"
    assert record["farm_id"] == "f1"
    assert "timestamp" in record


def test_configure_logging_is_idempotent():
    configure_logging()
    configure_logging()
    create_app()
    _json_handler()  # asserts exactly one handler
