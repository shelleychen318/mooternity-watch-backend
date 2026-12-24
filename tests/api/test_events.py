"""Event ingestion endpoint (``POST /v1/events``).

Covers schema validation + persistence, idempotent dedupe by ``event_id``, and
server-side receive-time stamping with out-of-order tolerance.
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.alerts import engine as alert_engine
from app.alerts.forwarding import get_alert_forwarder
from app.models import Alert, Event, Farm, Notification, NotificationKind
from tests.api.conftest import ForwarderSpy
from tests.conftest import make_device, make_user

EVENTS_PATH = "/v1/events"
VALID_KEY = "dev_seeded_key_for_tests"


def _make_event_payload(**overrides: Any) -> dict[str, Any]:
    """Build a valid event payload; identity is derived from auth, not the body."""
    payload: dict[str, Any] = {
        "event_id": "evt_ingest_001",
        "schema_version": "1.0",
        "event_type": "calving_detected",
        "event_timestamp": "2026-11-25T10:00:00+00:00",
        "confidence": 0.91,
        "snapshot": {
            "url": "https://example.com/snap.jpg",
            "width": 1920,
            "height": 1080,
            "format": "jpeg",
            "captured_at": "2026-11-25T10:00:00+00:00",
        },
        "detections": [
            {
                "label": "body",
                "confidence": 0.95,
                "bbox": {"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.4},
            }
        ],
        "metadata": {"model_version": "calving-detector-v2.3"},
    }
    payload.update(overrides)
    return payload


def _post(client: TestClient, payload: dict[str, Any], *, key: str = VALID_KEY) -> Any:
    return client.post(
        EVENTS_PATH,
        json=payload,
        headers={"Authorization": f"Bearer {key}"},
    )


def _count_events(session: Session, event_id: str) -> int:
    return session.scalar(select(func.count()).select_from(Event).where(Event.event_id == event_id))


def _count_alerts(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Alert))


def test_valid_payload_persists_one_row(client: TestClient, db_session: Session) -> None:
    device = make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload()

    resp = _post(client, payload)

    assert resp.status_code == 201
    body = resp.json()
    assert body["event_id"] == payload["event_id"]
    assert body["received_timestamp"]

    row = db_session.scalar(select(Event).where(Event.event_id == payload["event_id"]))
    assert row is not None
    # Identity is derived server-side from the authenticated device, not the body.
    assert row.farm_id == device.farm_id
    assert row.device_id == device.id
    assert row.event_type == "calving_detected"
    assert row.meta == {"model_version": "calving-detector-v2.3"}
    assert _count_events(db_session, payload["event_id"]) == 1


def test_bad_event_type_is_rejected(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="not_a_real_type")

    resp = _post(client, payload)

    assert resp.status_code == 422
    assert resp.json()["detail"]


def test_missing_required_field_is_rejected(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload()
    del payload["event_timestamp"]

    resp = _post(client, payload)

    assert resp.status_code == 422


def test_unsupported_schema_version_is_rejected(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(schema_version="2.0")

    resp = _post(client, payload)

    assert resp.status_code == 422


def test_malformed_schema_version_is_rejected(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(schema_version="not-a-version")

    resp = _post(client, payload)

    assert resp.status_code == 422


def test_unauthenticated_is_rejected(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload()

    resp = client.post(EVENTS_PATH, json=payload)

    assert resp.status_code == 401


def test_reposting_same_event_id_is_a_noop_success(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload()

    first = _post(client, payload)
    second = _post(client, payload)

    assert first.status_code == 201
    assert second.status_code == 201
    assert _count_events(db_session, payload["event_id"]) == 1
    # A dedupe hit echoes the originally-stored receive time, not a re-stamp.
    assert second.json()["received_timestamp"] == first.json()["received_timestamp"]


def test_distinct_event_ids_create_distinct_rows(client: TestClient, db_session: Session) -> None:
    device = make_device(db_session, device_key=VALID_KEY)

    assert _post(client, _make_event_payload(event_id="evt_a")).status_code == 201
    assert _post(client, _make_event_payload(event_id="evt_b")).status_code == 201

    total = db_session.scalar(
        select(func.count()).select_from(Event).where(Event.device_id == device.id)
    )
    assert total == 2


def test_received_timestamp_is_server_stamped(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    before = datetime.datetime.now(datetime.UTC)
    # A bogus/old payload value must be ignored.
    payload = _make_event_payload(received_timestamp="2000-01-01T00:00:00+00:00")

    resp = _post(client, payload)
    after = datetime.datetime.now(datetime.UTC)

    assert resp.status_code == 201
    row = db_session.scalar(select(Event).where(Event.event_id == payload["event_id"]))
    assert row.received_timestamp is not None
    assert before <= row.received_timestamp <= after


def test_null_received_timestamp_is_server_stamped(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(received_timestamp=None)

    resp = _post(client, payload)

    assert resp.status_code == 201
    row = db_session.scalar(select(Event).where(Event.event_id == payload["event_id"]))
    assert row.received_timestamp is not None


def test_out_of_order_events_persist_and_sort_by_receive_time(
    client: TestClient, db_session: Session
) -> None:
    device = make_device(db_session, device_key=VALID_KEY)
    # Posted first but with a *later* event_timestamp than the second.
    first = _make_event_payload(
        event_id="evt_late_clock", event_timestamp="2026-11-25T12:00:00+00:00"
    )
    second = _make_event_payload(
        event_id="evt_early_clock", event_timestamp="2026-11-25T08:00:00+00:00"
    )

    assert _post(client, first).status_code == 201
    assert _post(client, second).status_code == 201

    ordered = db_session.scalars(
        select(Event).where(Event.device_id == device.id).order_by(Event.received_timestamp)
    ).all()
    assert [e.event_id for e in ordered] == ["evt_late_clock", "evt_early_clock"]


def test_non_dedupe_integrity_error_is_surfaced(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An IntegrityError that is not an ``event_id`` retry must not be swallowed.

    Dedupe applies only when this device's same-id row exists; otherwise the
    error propagates instead of masquerading as a 201.
    """
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload()

    real_flush = db_session.flush

    def _flush_raises_on_event(*args: Any, **kwargs: Any) -> None:
        # Only sabotage the handler's event insert, not device-auth's
        # ``last_seen_at`` write which runs first on the same session.
        if any(isinstance(obj, Event) for obj in db_session.new):
            raise IntegrityError("forced", params=None, orig=Exception("boom"))
        real_flush(*args, **kwargs)

    monkeypatch.setattr(db_session, "flush", _flush_raises_on_event)

    with pytest.raises(IntegrityError):
        _post(client, payload)

    # Nothing persisted: the error surfaced instead of returning a bogus row.
    monkeypatch.undo()
    assert _count_events(db_session, payload["event_id"]) == 0


def test_calving_event_is_forwarded_to_alert_seam(
    client: TestClient, db_session: Session, forwarder_spy: ForwarderSpy
) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="calving_detected")

    resp = _post(client, payload)

    assert resp.status_code == 201
    assert len(forwarder_spy.calls) == 1
    assert forwarder_spy.calls[0][1].event_id == payload["event_id"]


def test_non_alert_event_is_not_forwarded(
    client: TestClient, db_session: Session, forwarder_spy: ForwarderSpy
) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="cow_detected")

    resp = _post(client, payload)

    assert resp.status_code == 201
    assert forwarder_spy.calls == []


def test_reposted_event_is_not_forwarded_again(
    client: TestClient, db_session: Session, forwarder_spy: ForwarderSpy
) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="calving_detected")

    _post(client, payload)
    _post(client, payload)

    # A dedupe hit routes nothing: the first insert already forwarded.
    assert len(forwarder_spy.calls) == 1


def test_calving_stage_label_persists_and_forwards(
    client: TestClient, db_session: Session, forwarder_spy: ForwarderSpy
) -> None:
    """A calving event tagged with a stage label persists and routes alert-worthy."""
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="calving_detected")
    payload["detections"][0]["label"] = "waterbag"

    resp = _post(client, payload)

    assert resp.status_code == 201
    row = db_session.scalar(select(Event).where(Event.event_id == payload["event_id"]))
    assert row is not None
    assert row.event_type == "calving_detected"
    assert row.detections[0]["label"] == "waterbag"
    assert _count_events(db_session, payload["event_id"]) == 1
    assert len(forwarder_spy.calls) == 1


def test_calving_event_creates_one_alert(client: TestClient, db_session: Session) -> None:
    device = make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="calving_detected")

    resp = _post(client, payload)

    assert resp.status_code == 201
    assert _count_alerts(db_session) == 1
    event = db_session.scalar(select(Event).where(Event.event_id == payload["event_id"]))
    alert = db_session.scalar(select(Alert))
    assert alert.event_id == event.id
    assert alert.farm_id == device.farm_id


def test_cow_event_creates_no_alert(client: TestClient, db_session: Session) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="cow_detected")

    resp = _post(client, payload)

    assert resp.status_code == 201
    assert _count_alerts(db_session) == 0


def test_reposted_calving_event_creates_only_one_alert(
    client: TestClient, db_session: Session
) -> None:
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload(event_type="calving_detected")

    _post(client, payload)
    _post(client, payload)

    # The dedupe hit on the second post never reaches the Alert Engine.
    assert _count_alerts(db_session) == 1


def test_repeat_calving_events_on_one_farm_fold_into_one_alert(
    client: TestClient, db_session: Session
) -> None:
    make_device(db_session, device_key=VALID_KEY)

    assert _post(client, _make_event_payload(event_id="evt_stage_1")).status_code == 201
    assert _post(client, _make_event_payload(event_id="evt_stage_2")).status_code == 201

    assert _count_events(db_session, "evt_stage_1") == 1
    assert _count_events(db_session, "evt_stage_2") == 1
    assert _count_alerts(db_session) == 1


def test_alert_failure_persists_nothing_and_retry_reprocesses(
    client: TestClient, db_session: Session
) -> None:
    """Event and alert commit together, so a failed handoff is retried in full."""
    make_device(db_session, device_key=VALID_KEY)
    payload = _make_event_payload()

    def _failing_forwarder(session: Session, event: Event) -> None:
        raise RuntimeError("alert engine down")

    client.app.dependency_overrides[get_alert_forwarder] = lambda: _failing_forwarder
    lenient = TestClient(client.app, raise_server_exceptions=False)
    assert _post(lenient, payload).status_code == 500
    assert _count_events(db_session, payload["event_id"]) == 0
    assert _count_alerts(db_session) == 0

    del client.app.dependency_overrides[get_alert_forwarder]
    assert _post(client, payload).status_code == 201
    assert _count_events(db_session, payload["event_id"]) == 1
    assert _count_alerts(db_session) == 1


def _count_notifications(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(Notification))


def test_new_alert_enqueues_initial_notification_and_fold_does_not(
    client: TestClient, db_session: Session
) -> None:
    device = make_device(db_session, device_key=VALID_KEY)
    make_user(db_session, farm=db_session.get(Farm, device.farm_id))
    assert _post(client, _make_event_payload(event_id="evt_n_1")).status_code == 201
    rows = list(db_session.scalars(select(Notification)))
    assert len(rows) == 1
    assert rows[0].kind is NotificationKind.INITIAL
    assert _post(client, _make_event_payload(event_id="evt_n_2")).status_code == 201
    assert _count_notifications(db_session) == 1


def test_enqueue_failure_persists_no_alert_or_event(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = make_device(db_session, device_key=VALID_KEY)
    make_user(db_session, farm=db_session.get(Farm, device.farm_id))
    payload = _make_event_payload()

    def _boom(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(alert_engine.notifications, "enqueue", _boom)
    lenient = TestClient(client.app, raise_server_exceptions=False)
    assert _post(lenient, payload).status_code == 500
    assert _count_events(db_session, payload["event_id"]) == 0
    assert _count_alerts(db_session) == 0
    assert _count_notifications(db_session) == 0
