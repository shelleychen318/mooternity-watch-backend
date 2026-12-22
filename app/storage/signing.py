"""Short-lived presigned GET/PUT URLs for snapshot objects.

The key is validated against the configured bucket + prefix before signing, so a
device can only ever write under the allowed snapshot prefix.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings, get_settings
from app.storage.client import S3Client, get_s3_client
from app.storage.references import validate_reference


@dataclass(frozen=True)
class SignedUrl:
    """A presigned URL and the TTL (seconds) it was signed with."""

    url: str
    ttl_seconds: int


def _presign(
    operation: str,
    ref: str,
    *,
    ttl: int | None,
    settings: Settings | None,
    client: S3Client | None,
) -> SignedUrl:
    settings = settings or get_settings()
    reference = validate_reference(ref, settings=settings)
    client = client or get_s3_client()

    effective_ttl = ttl if ttl is not None else settings.signed_url_ttl_seconds

    url = client.generate_presigned_url(
        operation,
        Params={"Bucket": reference.bucket, "Key": reference.key},
        ExpiresIn=effective_ttl,
    )
    return SignedUrl(url=url, ttl_seconds=effective_ttl)


def generate_signed_url(
    ref: str,
    *,
    ttl: int | None = None,
    settings: Settings | None = None,
    client: S3Client | None = None,
) -> SignedUrl:
    """Issue a presigned GET URL for a snapshot reference.

    ``ref`` may be an s3 URI, S3 URL, or bare key. ``ttl`` defaults to
    ``settings.signed_url_ttl_seconds``. Raises ``ReferenceError`` for a
    foreign-bucket or out-of-prefix reference.
    """
    return _presign("get_object", ref, ttl=ttl, settings=settings, client=client)


def generate_presigned_put_url(
    ref: str,
    *,
    ttl: int | None = None,
    settings: Settings | None = None,
    client: S3Client | None = None,
) -> SignedUrl:
    """Issue a presigned PUT URL for a server-chosen snapshot key.

    ``ttl`` defaults to ``settings.signed_url_ttl_seconds``. Raises
    ``ReferenceError`` for a foreign-bucket or out-of-prefix key.
    """
    return _presign("put_object", ref, ttl=ttl, settings=settings, client=client)
