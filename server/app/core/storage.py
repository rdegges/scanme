import uuid

import boto3
from botocore.config import Config

from app.config import settings


def _client(endpoint: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        config=Config(signature_version="s3v4"),
    )


def new_object_key(tenant_id: uuid.UUID, ext: str = "jpg") -> str:
    return f"{tenant_id}/{uuid.uuid4()}.{ext.lstrip('.')}"


def presign_put(object_key: str, content_type: str = "image/jpeg") -> dict:
    """Presign a PUT against the client-facing endpoint (the phone uploads bytes directly)."""
    client = _client(settings.s3_public_endpoint_url)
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
