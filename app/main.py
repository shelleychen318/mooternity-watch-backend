"""FastAPI application entry point."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from app import __version__
from app.api import events, snapshots
from app.config import get_settings
from app.db import check_connection
from app.logging_config import configure_logging


class _SkipHealthCheckAccessLog(logging.Filter):
    """Drop uvicorn access-log lines for ``GET /health``.

    Load-balancer probes hit it every few seconds per node and task, burying real
    request logs. A failing check still shows up in ECS service events.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn.access args: (client_addr, method, path, http_version, status_code)
        if isinstance(args, tuple) and len(args) >= 3:
            path = str(args[2]).split("?", 1)[0]
            return path != "/health"
        return True


logging.getLogger("uvicorn.access").addFilter(_SkipHealthCheckAccessLog())


def create_app() -> FastAPI:
    configure_logging()
    settings = get_settings()
    app = FastAPI(
        title="Moo-ternity Watch Backend",
        version=__version__,
    )

    app.include_router(snapshots.router)
    app.include_router(events.router)

    @app.get("/health")
    def health() -> dict[str, object]:
        """Liveness + readiness probe.

        Always returns 200 for liveness; ``database`` reports whether the DB
        connectivity probe currently succeeds.
        """
        try:
            db_ok = check_connection()
        except Exception:  # noqa: BLE001 - report any failure as not-ready
            db_ok = False

        return {
            "status": "ok",
            "version": __version__,
            "environment": settings.environment.value,
            "database": "ok" if db_ok else "unavailable",
        }

    return app


app = create_app()
