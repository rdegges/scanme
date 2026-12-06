"""The local S3 stand-in as docker-compose.yml wires it (RustFS, which replaced MinIO).

Nothing in CI starts the compose stack, so these checks are the only guard against the storage
service, its one-shot bucket init, and the api/worker S3 settings drifting apart. The host-port
override is resolved with a small `${VAR:-default}` evaluator that follows Compose's rule: an
unset or empty variable takes the default.
"""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

from app.config import Settings

SERVER = Path(__file__).resolve().parents[1]
COMPOSE = yaml.safe_load((SERVER / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]
ENV_EXAMPLE = (SERVER / ".env.example").read_text()
S3_CLIENTS = ("api", "worker")


def _interpolate(value: str, env: dict[str, str]) -> str:
    """Resolve nested `${VAR:-default}` the way Compose does (unset or empty -> default)."""
    start = value.find("${")
    if start < 0:
        return value
    depth, end = 0, start
    for end in range(start + 1, len(value)):
        depth += value[end] == "{"
        depth -= value[end] == "}"
        if depth == 0:
            break
    name, sep, default = value[start + 2 : end].partition(":-")
    assert sep, f"only ${{VAR:-default}} is supported: {value!r}"
    resolved = env.get(name) or _interpolate(default, env)
    return value[:start] + resolved + _interpolate(value[end + 1 :], env)


def _dotenv(text: str) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in text.splitlines() if re.match(r"^[A-Z0-9_]+=", line))
    return {key: val.strip() for key, val in pairs}


def _published_port(env: dict[str, str]) -> int:
    (mapping,) = [p for p in SERVICES["s3"]["ports"] if str(p).endswith(":9000")]
    host, _, _ = _interpolate(str(mapping), env).rpartition(":")
    return int(host)


def _public_endpoint(env: dict[str, str]) -> str:
    return _interpolate(SERVICES["api"]["environment"]["S3_PUBLIC_ENDPOINT_URL"], env)


def test_no_service_still_uses_a_minio_image():
    images = {name: svc.get("image", "") for name, svc in SERVICES.items()}
    assert not {n: i for n, i in images.items() if "minio" in i}, images
    assert "minio" not in SERVICES and "createbuckets" not in SERVICES
    assert "minio_data" not in (COMPOSE.get("volumes") or {})


@pytest.mark.parametrize("service", ["s3", "s3-init"])
def test_the_storage_images_are_pinned_to_a_version(service):
    """A floating tag is how the MinIO images broke every fresh `make dev`."""
    image = SERVICES[service]["image"]
    _, _, tag = image.rpartition(":")
    assert tag and tag != "latest" and "/" not in tag, image
    assert re.match(r"^\d+(\.\d+)+$", tag), f"{image}: expected an exact version tag"


def test_the_api_and_worker_reach_the_storage_service_by_its_compose_name():
    s3_port = SERVICES["s3"]["environment"]["RUSTFS_ADDRESS"].rpartition(":")[2]
    for name in S3_CLIENTS:
        endpoint = urlsplit(SERVICES[name]["environment"]["S3_ENDPOINT_URL"])
        assert endpoint.hostname in SERVICES, f"{name} points at an unknown host"
        assert endpoint.hostname == "s3"
        assert str(endpoint.port) == s3_port
    init_endpoint = re.search(r"--endpoint-url (\S+)", " ".join(SERVICES["s3-init"]["entrypoint"]))
    assert init_endpoint and urlsplit(init_endpoint.group(1)).hostname == "s3"
    assert str(urlsplit(init_endpoint.group(1)).port) == s3_port


def test_one_set_of_storage_keys_across_the_server_init_clients_and_app_defaults():
    """The compose comment promises the root keys match app/config.py; a drift is a 403 on
    every upload, which no unit test sees because they all stub storage."""
    defaults = Settings.model_fields
    want = (defaults["s3_access_key_id"].default, defaults["s3_secret_access_key"].default)
    server = SERVICES["s3"]["environment"]
    assert (server["RUSTFS_ACCESS_KEY"], server["RUSTFS_SECRET_KEY"]) == want
    init = SERVICES["s3-init"]["environment"]
    assert (init["AWS_ACCESS_KEY_ID"], init["AWS_SECRET_ACCESS_KEY"]) == want
    for name in S3_CLIENTS:
        env = SERVICES[name]["environment"]
        assert (env["S3_ACCESS_KEY_ID"], env["S3_SECRET_ACCESS_KEY"]) == want
    example = _dotenv(ENV_EXAMPLE)
    assert (example["S3_ACCESS_KEY_ID"], example["S3_SECRET_ACCESS_KEY"]) == want


def test_the_init_job_creates_the_bucket_the_app_uses():
    bucket = Settings.model_fields["s3_bucket"].default
    script = " ".join(SERVICES["s3-init"]["entrypoint"])
    assert f"head-bucket --bucket {bucket}" in script
    assert f"create-bucket --bucket {bucket}" in script
    for name in S3_CLIENTS:
        assert SERVICES[name]["environment"]["S3_BUCKET"] == bucket
    assert _dotenv(ENV_EXAMPLE)["S3_BUCKET"] == bucket


def test_the_init_job_is_idempotent_and_fails_loudly():
    """A second `make dev` finds the bucket and must still exit 0 (api waits on it); a real
    create failure must exit non-zero so the api does not start against a missing bucket."""
    script = SERVICES["s3-init"]["entrypoint"][-1]
    head, _, rest = script.partition("||")
    assert "head-bucket" in head and "create-bucket" in rest
    assert ";" not in script, "a ';' would swallow a failed create-bucket"


def test_startup_order_waits_for_a_healthy_store_and_the_bucket():
    s3 = SERVICES["s3"]
    assert s3["healthcheck"]["test"][0] == "CMD"
    assert SERVICES["s3-init"]["depends_on"]["s3"]["condition"] == "service_healthy"
    for name in S3_CLIENTS:
        dep = SERVICES[name]["depends_on"]["s3-init"]["condition"]
        assert dep == "service_completed_successfully", name


def test_the_store_keeps_its_data_in_a_named_volume():
    assert "s3_data:/data" in SERVICES["s3"]["volumes"]
    assert "s3_data" in COMPOSE["volumes"]


@pytest.mark.parametrize(
    ("env", "port"),
    [
        ({}, 9000),
        ({"S3_HOST_PORT": "9002"}, 9002),
        ({"MINIO_HOST_PORT": "9003"}, 9003),  # an older server/.env keeps working
        ({"S3_HOST_PORT": "9002", "MINIO_HOST_PORT": "9003"}, 9002),  # new name wins
        ({"S3_HOST_PORT": "", "MINIO_HOST_PORT": "9003"}, 9003),  # empty counts as unset
    ],
)
def test_the_host_port_override_moves_the_port_and_the_signed_urls_together(env, port):
    """Presigned URLs are signed for host:port; a URL on another port fails its signature."""
    assert _published_port(env) == port
    assert _public_endpoint(env) == f"http://localhost:{port}"


def test_an_explicit_public_endpoint_wins_over_the_port_default():
    env = {"S3_PUBLIC_ENDPOINT_URL": "http://192.168.1.20:9000", "S3_HOST_PORT": "9002"}
    assert _public_endpoint(env) == "http://192.168.1.20:9000"


def test_the_shipped_env_example_names_the_new_override_only():
    assert "# S3_HOST_PORT=" in ENV_EXAMPLE
    assert "MINIO_HOST_PORT" not in ENV_EXAMPLE


@pytest.mark.xfail(
    reason=(
        "PROPOSED CONTRACT (pre-existing): .env.example sets S3_PUBLIC_ENDPOINT_URL, so a "
        "server/.env copied from it pins signed URLs to :9000 even after S3_HOST_PORT moves "
        "the port, which contradicts docs/self-hosting.md 'Corporate networks'."
    ),
    strict=False,
)
def test_the_documented_port_override_works_in_an_env_copied_from_the_example():
    env = {**_dotenv(ENV_EXAMPLE), "S3_HOST_PORT": "9002"}
    assert _published_port(env) == 9002
    assert _public_endpoint(env) == "http://localhost:9002"
