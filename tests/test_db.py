"""Database connectivity test (skips when no database is reachable)."""

import pytest
from sqlalchemy.exc import OperationalError

from app.db import check_connection, get_session


def test_connectivity_or_skip():
    try:
        assert check_connection() is True
    except OperationalError:
        pytest.skip("No database reachable; connectivity test skipped.")


def test_session_dependency_yields_and_closes():
    gen = get_session()
    session = next(gen)
    try:
        assert session is not None
    finally:
        gen.close()
