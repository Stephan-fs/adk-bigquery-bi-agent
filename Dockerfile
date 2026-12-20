# Multi-stage: the build stage has uv and resolves dependencies; the runtime stage only
# gets the finished virtualenv and the source, so it carries no build tools.

# uv 0.14 matches the uv_build>=0.14,<0.15 build backend in pyproject.toml.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
# Use the image's Python (never download one) and copy files into the venv (no hardlinks
# across layers).
ENV UV_PYTHON_PREFERENCE=only-system UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app

# Dependencies first, in their own layer: it is rebuilt only when the lock file changes.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Then the project itself. The dev and eval groups are not installed.
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.12-slim-bookworm AS runtime
# Same /app path as the build stage: the venv's editable install points to /app/src.
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY src ./src
# schema.sql and metrics.yaml are read at runtime; the seed and workload scripts are not
# needed in the image (run them from the host with `make seed`).
COPY data/schema.sql data/metrics.yaml ./data/
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1

# Run as an unprivileged user; it only needs to write the logs directory.
RUN useradd --create-home --uid 1000 app && mkdir -p logs && chown app logs
USER app

EXPOSE 8000
# 0.0.0.0 so the port is reachable from outside the container. Cloud Run tells the
# container which port to listen on through $PORT; locally it is unset, so 8000.
# Shell form to expand the variable; exec so adk gets the stop signals directly.
CMD exec adk web --host 0.0.0.0 --port "${PORT:-8000}" src/bi_assistant
