"""Real-AWS storage fixture (``s3_real``), skipped unless ``MW_S3_REAL_TEST=1``.

The offline ``s3`` fixture lives in ``tests/conftest.py``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest

from app.config import Environment, Settings
from app.storage.client import S3Client, build_s3_client
from tests.conftest import TEST_PREFIX, S3Harness

# Throwaway buckets use this prefix so they are obviously disposable and a scoped
# IAM policy can allow only ``moo-snapshots-citest-*``, never the real bucket.
REAL_TEST_BUCKET_PREFIX = "moo-snapshots-citest-"

# Read from os.environ (not Settings), so it must be exported in the shell.
REAL_TEST_ENV_FLAG = "MW_S3_REAL_TEST"


def _empty_and_delete_bucket(client: S3Client, bucket: str) -> None:
    """Delete every object, then the bucket.

    Paginates because a page (and ``delete_objects``) caps at 1000 keys.
    """
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket):
        contents = page.get("Contents", [])
        if not contents:
            continue
        client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": obj["Key"]} for obj in contents]},
        )
    client.delete_bucket(Bucket=bucket)


@pytest.fixture
def s3_real() -> Iterator[S3Harness]:
    """Provision a private throwaway real-S3 bucket for one test, then delete it.

    Credentials come from botocore's default provider chain (e.g. a local AWS
    profile); no keys are read from settings.
    """
    if os.environ.get(REAL_TEST_ENV_FLAG) != "1":
        pytest.skip(f"Real-S3 tier skipped; set {REAL_TEST_ENV_FLAG}=1 to run it.")

    # Fail loudly rather than let a leftover mock endpoint look like real S3.
    if os.environ.get("MW_S3_ENDPOINT_URL"):
        raise RuntimeError(
            f"{REAL_TEST_ENV_FLAG}=1 but MW_S3_ENDPOINT_URL is set; the real-S3 "
            "tier must run against AWS S3. Unset MW_S3_ENDPOINT_URL."
        )

    region = os.environ.get("MW_S3_REGION", "us-east-2")
    bucket = f"{REAL_TEST_BUCKET_PREFIX}{uuid.uuid4().hex[:12]}"

    settings = Settings(
        environment=Environment.TEST,
        s3_endpoint_url=None,
        s3_region=region,
        s3_bucket=bucket,
        s3_snapshot_prefix=TEST_PREFIX,
        s3_access_key_id=None,
        s3_secret_access_key=None,
    )
    client = build_s3_client(settings)

    # us-east-1 is the one region that must NOT get a LocationConstraint.
    create_kwargs: dict[str, object] = {"Bucket": bucket}
    if region != "us-east-1":
        create_kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
    client.create_bucket(**create_kwargs)

    try:
        # Match prod: snapshots are reached only via signed URLs.
        client.put_public_access_block(
            Bucket=bucket,
            PublicAccessBlockConfiguration={
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            },
        )
        yield S3Harness(
            client=client,
            settings=settings,
            bucket=bucket,
            prefix=settings.s3_snapshot_prefix,
        )
    finally:
        _empty_and_delete_bucket(client, bucket)
        with pytest.raises(client.exceptions.ClientError):
            client.head_bucket(Bucket=bucket)
