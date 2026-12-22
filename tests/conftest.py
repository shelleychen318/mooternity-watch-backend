"""Shared pytest fixtures: database session, model factories, and in-process S3.

``db_session`` skips when no database is reachable and wraps each test in a
rolled-back transaction. The ``s3`` fixture serves S3 from ``moto``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from moto import mock_aws
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

import app.models  # noqa: F401  (registers all tables on Base.metadata)
from app.config import Environment, Settings, get_settings
from app.db import Base
from app.models import Alert, Device, Event, Farm, User
from app.storage.client import S3Client, build_s3_client

TEST_BUCKET = "moo-snapshots"
TEST_PREFIX = "snapshots/"


@pytest.fixture(scope="session")
def test_engine() -> Engine:
    """Engine for the test database, so the suite never touches the app database."""
    return create_engine(str(get_settings().test_database_url), pool_pre_ping=True)


@pytest.fixture(scope="session")
def _schema(test_engine: Engine) -> Iterator[None]:
    try:
        Base.metadata.create_all(bind=test_engine)
    except OperationalError:
        pytest.skip("No test database reachable; model tests skipped.")
    yield
    Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def db_session(test_engine: Engine, _schema: None) -> Iterator[Session]:
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        # A failed flush (e.g. an IntegrityError test) may have already rolled
        # the transaction back; only roll back if it is still active.
        if transaction.is_active:
            transaction.rollback()
        connection.close()


# --- Model factories --------------------------------------------------------
# Each factory flushes and returns the entity, creating missing parents.


def make_farm(session: Session, *, name: str = "Test Farm") -> Farm:
    farm = Farm(name=name)
    session.add(farm)
    session.flush()
    return farm


def make_device(
    session: Session,
    *,
    farm: Farm | None = None,
    device_key: str = "dev_test_pi5",
) -> Device:
    farm = farm or make_farm(session)
    device = Device(farm_id=farm.id, device_key=device_key)
    session.add(device)
    session.flush()
    return device


def make_user(
    session: Session,
    *,
    farm: Farm | None = None,
    name: str = "Test User",
    phone: str = "+15550000000",
    email: str | None = None,
    role: str | None = None,
) -> User:
    farm = farm or make_farm(session)
    user = User(farm_id=farm.id, name=name, phone=phone, email=email, role=role)
    session.add(user)
    session.flush()
    return user


def make_event(
    session: Session,
    *,
    farm: Farm | None = None,
    device: Device | None = None,
    event_id: str = "evt_test_001",
    event_type: str = "calving_detected",
) -> Event:
    if device is None:
        device = make_device(session, farm=farm)
    farm = farm or session.get(Farm, device.farm_id)
    event = Event(
        event_id=event_id,
        farm_id=farm.id,
        device_id=device.id,
        event_type=event_type,
    )
    session.add(event)
    session.flush()
    return event


def make_alert(
    session: Session,
    *,
    event: Event | None = None,
) -> Alert:
    event = event or make_event(session)
    alert = Alert(farm_id=event.farm_id, event_id=event.id)
    session.add(alert)
    session.flush()
    return alert


# --- In-process S3 ----------------------------------------------------------


@dataclass
class S3Harness:
    """Client, settings, and bucket/prefix for a storage test."""

    client: S3Client
    settings: Settings
    bucket: str
    prefix: str

    def put(self, key: str, body: bytes = b"snapshot-bytes") -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body)


@pytest.fixture
def s3_settings() -> Settings:
    """Settings with no endpoint override (so moto serves the client) and dummy creds."""
    return Settings(
        environment=Environment.TEST,
        s3_endpoint_url=None,
        s3_region="us-east-1",
        s3_bucket=TEST_BUCKET,
        s3_snapshot_prefix=TEST_PREFIX,
        s3_access_key_id="testing",
        s3_secret_access_key="testing",
    )


@pytest.fixture
def s3(s3_settings: Settings) -> Iterator[S3Harness]:
    """In-process S3 with the snapshots bucket created."""
    with mock_aws():
        client = build_s3_client(s3_settings)
        client.create_bucket(Bucket=s3_settings.s3_bucket)
        yield S3Harness(
            client=client,
            settings=s3_settings,
            bucket=s3_settings.s3_bucket,
            prefix=s3_settings.s3_snapshot_prefix,
        )
