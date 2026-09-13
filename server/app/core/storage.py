import uuid

import boto3
from botocore.config import Config

from app.config import settings


class ObjectTooLarge(Exception):
    """An object exceeded the configured size cap while being read server-side."""


def _client(endpoint: str | None):
    # endpoint None -> AWS S3 proper; a URL -> MinIO / R2 / any S3-compatible store. On AWS the
    # presigned host must be the bucket's REGIONAL virtual-hosted name: boto3's default rewrites
    # presigned URLs to the legacy global alias, which redirects for a day after a bucket is
    # created outside us-east-1 (the phone's PUT would then fail its signature) and is absent
    # in opt-in regions. Virtual-hosted style needs a bucket name without dots.
    s3_opts = {"addressing_style": "virtual"} if endpoint is None else {}
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        # Bounded: a blackholed endpoint must fail fast enough for the worker to record the
        # failure instead of being cancelled at its job timeout with nothing written.
        config=Config(
            signature_version="s3v4",
            s3=s3_opts,
            connect_timeout=10,
            read_timeout=30,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )


def new_object_key(user_id, ext: str = "jpg") -> str:
    """Mint a server-generated key namespaced by the uploading user: '<user_id>/<uuid>.<ext>'.
    Namespacing lets ingest bind a supplied key to its owner so a lead can't reference another
    user's image (B1). The client never chooses the key path."""
    return f"{user_id}/{uuid.uuid4()}.{ext.lstrip('.')}"


def presign_put(object_key: str, content_type: str = "image/jpeg") -> dict:
    """Presign a PUT against the client-facing endpoint (the phone uploads bytes directly)."""
    client = _client(settings.s3_public_endpoint)
    url = client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": settings.s3_bucket,
            "Key": object_key,
            "ContentType": content_type,
        },
        ExpiresIn=settings.upload_url_ttl_seconds,
    )
    return {
        "upload_url": url,
        "object_key": object_key,
        "expires_in": settings.upload_url_ttl_seconds,
    }


def get_object(object_key: str, *, max_bytes: int | None = None) -> bytes:
    """Read an uploaded object's bytes (server-side, via the internal endpoint). Blocking —
    call from a thread in async code. Streams with a hard size cap so a hostile/huge object
    can't OOM the worker (B5); raises ObjectTooLarge past the cap."""
    limit = settings.max_upload_bytes if max_bytes is None else max_bytes
    client = _client(settings.s3_internal_endpoint)
    resp = client.get_object(Bucket=settings.s3_bucket, Key=object_key)
    body = resp["Body"]
    # Primary guard: S3/MinIO always report Content-Length, so reject an oversized object
    # before reading a single byte. The streamed read below is defense-in-depth.
    declared = resp.get("ContentLength")
    if declared is not None and declared > limit:
        body.close()
        raise ObjectTooLarge(f"object {object_key} exceeds max size of {limit} bytes")
    try:
        chunks: list[bytes] = []
        total = 0
        while total <= limit:
            chunk = body.read(limit + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        body.close()
    if total > limit:
        raise ObjectTooLarge(f"object {object_key} exceeds max size of {limit} bytes")
    return b"".join(chunks)


def object_size(object_key: str) -> int | None:
    """The stored size of one object via HEAD, or None when storage has no such object. Blocking;
    other provider errors propagate so the caller can record a stale measurement."""
    from botocore.exceptions import ClientError

    client = _client(settings.s3_internal_endpoint)
    try:
        head = client.head_object(Bucket=settings.s3_bucket, Key=object_key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise
    return int(head["ContentLength"])


def delete_object(object_key: str) -> None:
    """Delete an unreferenced object through the durable cleanup worker. Blocking."""
    client = _client(settings.s3_internal_endpoint)
    client.delete_object(Bucket=settings.s3_bucket, Key=object_key)
