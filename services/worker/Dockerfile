# Build from the repo root: docker build -f services/worker/Dockerfile .
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

COPY --from=ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock ./
# Slim images ship without the zoneinfo database; zoneinfo falls back to the tzdata package.
RUN uv sync --locked --no-dev --no-install-project \
    && rm /usr/local/bin/uv

COPY services/ ./services/

RUN useradd --system --uid 10001 --no-create-home worker
USER 10001

# The task runs with a read-only root; Fargate mounts a fresh volume here, seeded with
# this directory's mode (1777) because it is declared a VOLUME.
VOLUME ["/tmp"]

CMD ["python", "-m", "services.worker.main"]
