"""Object storage addressing: AWS S3 when no endpoint is set, path-style for MinIO/R2."""

from urllib.parse import urlparse

from app.config import settings
from app.core import storage


def test_empty_endpoint_presigns_against_aws(monkeypatch):
    monkeypatch.setattr(settings, "s3_endpoint_url", "")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "")
    monkeypatch.setattr(settings, "s3_region", "eu-west-1")
    monkeypatch.setattr(settings, "s3_bucket", "acme-badges")
    url = urlparse(storage.presign_put("u/1.jpg")["upload_url"])
    assert url.scheme == "https"
    # The regional virtual-hosted name, not the legacy global alias (which 307s for a day after a
    # bucket is created outside us-east-1 and does not exist in opt-in regions).
    assert url.hostname == "acme-badges.s3.eu-west-1.amazonaws.com"
    assert url.path == "/u/1.jpg"
    assert "X-Amz-Signature=" in url.query


def test_custom_endpoint_keeps_the_minio_form(monkeypatch):
    monkeypatch.setattr(settings, "s3_endpoint_url", "http://minio:9000")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "http://localhost:9002")
    monkeypatch.setattr(settings, "s3_bucket", "scanme-uploads")
    url = storage.presign_put("u/1.jpg")["upload_url"]
    assert url.startswith("http://localhost:9002/scanme-uploads/u/1.jpg?")


def test_public_endpoint_falls_back_to_internal(monkeypatch):
    monkeypatch.setattr(settings, "s3_endpoint_url", "https://r2.example.com")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", "  ")
    assert settings.s3_public_endpoint == "https://r2.example.com"
    monkeypatch.setattr(settings, "s3_endpoint_url", "")
    assert settings.s3_internal_endpoint is None and settings.s3_public_endpoint is None
