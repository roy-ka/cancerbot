FROM python:3.12-slim-bookworm AS builder
WORKDIR /app
ARG APT_CACHE_DATE=1
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    gcc g++ build-essential pkg-config \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
# Exactly what uv.lock says (--locked fails the build if it's stale), runtime
# dependencies only. uv is mounted for this step and never ends up in the
# image, and the venv it creates has no pip/setuptools/wheel, whose own
# vendored packages were a standing source of Trivy findings.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
RUN --mount=from=ghcr.io/astral-sh/uv:0.9.27,source=/uv,target=/bin/uv \
    uv sync --locked --no-default-groups --no-cache

FROM python:3.12-slim-bookworm
ARG APT_CACHE_DATE=1
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --shell /bin/sh appuser
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY . .
RUN chmod +x start.sh && chown -R appuser:appuser /app /opt/venv
USER appuser
CMD ["./start.sh"]
