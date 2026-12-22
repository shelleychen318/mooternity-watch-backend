"""HTTP API layer: routers and request-scoped dependencies.

Routers are mounted in :func:`app.main.create_app`; device auth lives in
:mod:`app.api.deps`.
"""

from __future__ import annotations
