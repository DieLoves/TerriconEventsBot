# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:0.12.13 AS uv

FROM python:3.13-slim AS builder
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    HEARTBEAT_FILE=/tmp/terricon-heartbeat \
    PROJECT_ROOT=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
RUN python -m pip uninstall --yes pip \
    && useradd --create-home --uid 10001 app
COPY --from=builder /opt/venv /opt/venv
COPY alembic.ini ./
COPY alembic ./alembic
COPY assets ./assets
COPY locales ./locales
USER app
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD test -n "$(find "$HEARTBEAT_FILE" -newermt '90 seconds ago' 2>/dev/null)"
CMD ["terricon-bot"]
