# Build from the repo root: podman build -f services/api/Dockerfile .
# Digests pin the multi-arch indexes (amd64 and arm64); bump tag and digest together.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project \
    && rm /usr/local/bin/uv

COPY services/__init__.py services/
COPY services/shared services/shared
COPY services/api services/api

RUN useradd --system --uid 10001 --no-create-home app
USER 10001

# The task runs with a read-only root; Fargate mounts a fresh volume here, seeded with
# this directory's mode (1777) because it is declared a VOLUME.
VOLUME ["/tmp"]

EXPOSE 8000
CMD ["uvicorn", "services.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
