"""Real-AWS behavior tests (opt-in; skipped unless ``MW_S3_REAL_TEST=1``).

Covers what the in-process mock can't reproduce: presigned-URL expiry (403 after
the TTL) and real object deletion via ``delete_objects``. Each test runs against
a throwaway ``moo-snapshots-citest-*`` bucket, never the real snapshot bucket.
"""

from __future__ import annotations

import time

import pytest
import requests

from app.storage.signing import generate_presigned_put_url, generate_signed_url
from tests.conftest import S3Harness

pytestmark = pytest.mark.s3_real

# A few seconds (not 1-2s) so clock skew and latency can't make the
# "before expiry" fetch race the deadline.
_SIGNED_URL_TTL = 5
_EXPIRY_BUFFER = 3


def test_presigned_url_expires(s3_real: S3Harness) -> None:
    """A presigned GET succeeds before its TTL and is 403 after it."""
    key = "snapshots/expiring.jpg"
    s3_real.put(key, b"snapshot-bytes")

    signed = generate_signed_url(
        f"s3://{s3_real.bucket}/{key}",
        ttl=_SIGNED_URL_TTL,
        settings=s3_real.settings,
        client=s3_real.client,
    )
    assert signed.ttl_seconds == _SIGNED_URL_TTL

    before = requests.get(signed.url, timeout=10)
    assert before.status_code == 200
    assert before.content == b"snapshot-bytes"

    time.sleep(_SIGNED_URL_TTL + _EXPIRY_BUFFER)
    after = requests.get(signed.url, timeout=10)
    assert after.status_code == 403


def test_delete_takes_effect_on_real_s3(s3_real: S3Harness) -> None:
    """The ``delete_objects`` call the purge job makes really removes the object."""
    key = "snapshots/to-delete.jpg"
    s3_real.put(key, b"snapshot-bytes")

    head = s3_real.client.head_object(Bucket=s3_real.bucket, Key=key)
    assert head["ContentLength"] == len(b"snapshot-bytes")

    s3_real.client.delete_objects(
        Bucket=s3_real.bucket,
        Delete={"Objects": [{"Key": key}]},
    )

    with pytest.raises(s3_real.client.exceptions.ClientError) as exc_info:
        s3_real.client.head_object(Bucket=s3_real.bucket, Key=key)
    assert exc_info.value.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound")

    listing = s3_real.client.list_objects_v2(Bucket=s3_real.bucket, Prefix=key)
    assert listing.get("KeyCount", 0) == 0


def test_presigned_put_round_trips_on_real_s3(s3_real: S3Harness) -> None:
    """A presigned PUT accepts a credential-less upload against real S3."""
    key = "snapshots/real-upload.jpg"

    signed = generate_presigned_put_url(
        key,
        settings=s3_real.settings,
        client=s3_real.client,
    )
    put = requests.put(signed.url, data=b"snapshot-bytes", timeout=10)
    assert put.status_code == 200

    stored = s3_real.client.get_object(Bucket=s3_real.bucket, Key=key)
    assert stored["Body"].read() == b"snapshot-bytes"
