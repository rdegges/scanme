# Named stage so Dependabot (docker ecosystem) tracks the uv pin; it only parses FROM lines.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv
# server/.python-version must name the same Python; Dependabot only moves this FROM line.
FROM python:3.15-slim

# uv-managed venv lives OUTSIDE /app so a bind-mount of the source (dev compose)
# never shadows the installed dependencies.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv

# Opt-in trust for a locally-added root CA (a TLS-inspecting corporate proxy) so
# `uv sync` can reach PyPI on networks that MITM outbound HTTPS. Drop PEM-encoded roots
# into docker/certs/ with a `.crt` extension (update-ca-certificates ignores other
# extensions). The directory is git-ignored apart from its .gitkeep and empty by default,
# so this is a no-op for CI, production builds, and other contributors. See docs/self-hosting.md
# "Corporate networks".
COPY docker/certs/ /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates
ENV UV_SYSTEM_CERTS=1

# Everything from here on runs as an unprivileged user. Switching before `uv sync` means
# the venv is owned by `app` from the start (no chown layer duplicating it). The dev compose
# bind-mount of host-owned source stays readable because those files are world-readable.
RUN groupadd --system app && useradd --system --gid app --create-home app \
    && mkdir -p /opt/venv && chown app:app /app /opt/venv
USER app

# Install from the lockfile first (package=false → only pyproject + lock are needed) so
# the layer caches independently of application code. --locked fails the build if the
# lock is stale instead of silently re-resolving. Production images skip the dev group;
# docker-compose passes UV_SYNC_GROUPS="" so `make test` has ruff + pytest without a
# network round-trip on every run.
ARG UV_SYNC_GROUPS=--no-dev
COPY --chown=app:app pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-cache ${UV_SYNC_GROUPS}
# The venv is final once built: `uv run` at runtime must never re-sync (it would pull the
# dev group into a production image on first use).
ENV UV_NO_SYNC=1

COPY --chown=app:app . .

EXPOSE 8000
CMD ["python", "-m", "app.serve"]
