FROM python:3.13-slim

# uv-managed venv lives OUTSIDE /app so a bind-mount of the source (dev compose)
# never shadows the installed dependencies.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Opt-in trust for a locally-added root CA (a TLS-inspecting corporate proxy) so
# `uv sync` can reach PyPI on networks that MITM outbound HTTPS. Drop PEM-encoded roots
# into docker/certs/ with a `.crt` extension (update-ca-certificates ignores other
# extensions). The directory is git-ignored apart from its .gitkeep and empty by default,
# so this is a no-op for CI, Render, and other contributors. See docs/self-hosting.md
# "Corporate networks".
COPY docker/certs/ /usr/local/share/ca-certificates/extra/
RUN update-ca-certificates
ENV UV_SYSTEM_CERTS=1

# Resolve + install deps first (package=false → only pyproject is needed) so the
# layer caches independently of application code.
COPY pyproject.toml ./
RUN uv sync

COPY . .

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
