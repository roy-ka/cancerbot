FROM python:3.12-slim

WORKDIR /app

# Inside /app (not root's home) so it survives the chown below and is
# readable by appuser at runtime — the download itself happens as root,
# before the user switch.
ENV HF_HOME=/app/.cache/huggingface

ARG APT_CACHE_DATE=1
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
# Exactly what uv.lock says. pyproject.toml holds the CPU-only torch index and
# the override that drops scispacy's unused entity-linking dependency
# (nmslib, which fails to build on ARM). uv is mounted for this step only.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
RUN --mount=from=ghcr.io/astral-sh/uv:0.9.27,source=/uv,target=/bin/uv \
    uv sync --locked --no-default-groups --group service --no-cache
ENV PATH="/opt/venv/bin:$PATH"

# Bake the reranker model (pinned in reranker.py) into the image at build time,
# so app.py's eager load at startup never needs the network (it would otherwise
# race the 60s healthcheck start_period, or fail outright with no egress).
COPY reranker.py .
RUN python -c "from reranker import load_reranker; load_reranker()"
# From here on the model comes only from that cache: the running service never
# asks Hugging Face for a newer or different copy than the one that was built.
ENV HF_HUB_OFFLINE=1

COPY app.py extraction.py synonyms.py .

RUN adduser --disabled-password --gecos "" appuser \
 && chown -R appuser:appuser /app
USER appuser

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8100"]
