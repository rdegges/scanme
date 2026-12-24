"""The toolchain pins that live in more than one file agree (AI-5062).

Dependabot moves one pin at a time (a Dockerfile FROM line, a compose image, the uv lock), and
nothing else notices when its twin stays behind: the image and CI then run different Pythons,
uv versions, or Postgres majors, or the browser image looks for Chromium builds it does not
have. What a pass proves: every pair below names the same version. It does not prove that the
version exists or works; the build and the suite prove that.

The server checks run everywhere (the api image copies server/). The checks that read files
outside server/ need the whole checkout: CI runs pytest from a checkout; in Docker, mount it and
set SCANME_REPO_ROOT, as for test_worker_split_deploy.py. Without it they skip and say so.
"""

import os
import re
import tomllib
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[1]


REPO = Path(os.environ.get("SCANME_REPO_ROOT") or SERVER.parent)  # as test_worker_split_deploy
needs_repo = pytest.mark.skipif(
    not (REPO / ".github" / "workflows").is_dir(),
    reason=f"{REPO / '.github'} is not mounted (set SCANME_REPO_ROOT)",
)


def _one(pattern: str, path: Path) -> str:
    found = re.findall(pattern, path.read_text(), re.M)
    assert len(found) == 1, f"{path}: expected one match for {pattern!r}, found {found}"
    return found[0]


def _uv_in(dockerfile: Path) -> str:
    return _one(r"^FROM ghcr\.io/astral-sh/uv:(\S+) AS uv$", dockerfile)


def _locked(name: str) -> str:
    lock = tomllib.loads((SERVER / "uv.lock").read_text())
    (version,) = [p["version"] for p in lock["package"] if p["name"] == name]
    return version


def test_the_production_image_runs_the_python_that_python_version_names():
    pinned = (SERVER / ".python-version").read_text().strip()
    image = _one(r"^FROM python:(\d+\.\d+)-slim$", SERVER / "Dockerfile")
    assert image == pinned


def test_both_images_install_the_same_uv():
    assert _uv_in(SERVER / "docker" / "Dockerfile.browser") == _uv_in(SERVER / "Dockerfile")


def test_the_browser_image_matches_the_locked_playwright():
    # The Python package looks for browsers of exactly its own version (Dockerfile.browser).
    image = _one(
        r"^FROM mcr\.microsoft\.com/playwright/python:v(\S+)-\w+$",
        SERVER / "docker" / "Dockerfile.browser",
    )
    assert image == _locked("playwright")


def test_the_python_version_satisfies_the_project_floor():
    pinned = tuple(int(n) for n in (SERVER / ".python-version").read_text().strip().split("."))
    floor = tomllib.loads((SERVER / "pyproject.toml").read_text())["project"]["requires-python"]
    (minimum,) = re.fullmatch(r">=(\d+\.\d+)", floor).groups()
    assert pinned >= tuple(int(n) for n in minimum.split("."))


@needs_repo
def test_ci_installs_the_uv_of_the_image():
    path = REPO / ".github" / "workflows" / "backend.yml"
    ci = _one(r"^\s+version: \"(\d+\.\d+\.\d+)\"$", path)
    assert ci == _uv_in(SERVER / "Dockerfile")


@needs_repo
def test_local_ci_and_deploy_run_one_postgres_major():
    # A major bump of the deployed Postgres needs a dump and restore of the data volume
    # (.github/dependabot.yml), so all three move together, by hand.
    compose = _one(r"^\s+image: postgres:(\d+)$", SERVER / "docker-compose.yml")
    ci = _one(r"^\s+image: postgres:(\d+)$", REPO / ".github" / "workflows" / "backend.yml")
    deploy = _one(r"^\s+image: postgres:(\d+)$", REPO / "deploy" / "compose.yaml")
    assert compose == ci == deploy


@needs_repo
def test_the_storage_overlay_runs_the_rustfs_of_local_dev():
    pattern = r"^\s+image: rustfs/rustfs:(\S+)$"
    dev = _one(pattern, SERVER / "docker-compose.yml")
    assert _one(pattern, REPO / "deploy" / "compose.storage.yaml") == dev


@needs_repo
def test_asdf_and_rbenv_name_the_same_ruby():
    # docs/ios-release.md: both files name the Ruby for fastlane; a contributor on rbenv reads
    # .ruby-version, one on asdf reads .tool-versions.
    ios = REPO / "ios"
    asdf = _one(r"^ruby (\S+)$", ios / ".tool-versions")
    rbenv = ios / ".ruby-version"
    if not rbenv.exists():
        pytest.skip("ios/.ruby-version was removed; .tool-versions is the only Ruby pin")
    assert rbenv.read_text().strip() == asdf
