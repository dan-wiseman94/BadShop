FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app/core
COPY core/pyproject.toml core/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY core/src ./src
COPY core/LICENSE ./
RUN uv sync --locked --no-dev --no-editable

ARG PREBAKE_MODELS="u2netp"
ENV U2NET_HOME=/var/cache/badshop/rembg
RUN mkdir -p "$U2NET_HOME" && .venv/bin/python - <<'PY'
import os
from badshop.engine.manifest import ensure_rembg_model

for model in os.environ.get("PREBAKE_MODELS", "").replace(",", " ").split():
    ensure_rembg_model(model)
PY

FROM python:3.12-slim AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --user-group badshop \
    && install -d -o badshop -g badshop /tmp/badshop /var/cache/badshop/rembg
COPY --from=builder --chown=badshop:badshop /app/core/.venv /app/core/.venv
COPY --from=builder --chown=badshop:badshop /var/cache/badshop/rembg /var/cache/badshop/rembg
COPY core/LICENSE docs/model-licenses.md packaging/THIRD_PARTY_NOTICES.md /usr/share/doc/badshop/
ENV PATH="/app/core/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    BADSHOP_HOSTED=1 \
    BADSHOP_HOST=0.0.0.0 \
    PORT=8080 \
    BADSHOP_NO_STDIN_EOF=1 \
    BADSHOP_DEFAULT_CUTOUT_MODEL=u2netp \
    U2NET_HOME=/var/cache/badshop/rembg \
    BADSHOP_CONFIG_DIR=/tmp/badshop/config \
    BADSHOP_DATA_DIR=/tmp/badshop/data \
    BADSHOP_LOG_DIR=/tmp/badshop/logs \
    BADSHOP_OUT=/tmp/badshop/out \
    NUMBA_CACHE_DIR=/tmp/numba-cache
USER badshop
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8080') + '/healthz', timeout=3).close()"]
ENTRYPOINT ["badshop-core", "serve"]
