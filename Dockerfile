# QueryCraft application image: the HTTP API (`querycraft serve`, see
# serving/compose.yaml) and the one-off data loader.
FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /app

# Dependencies first, so code changes don't invalidate this layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

COPY eval ./eval
COPY semantic ./semantic

ENV PATH="/app/.venv/bin:$PATH"

# Recorded with every audited question (no .git inside the image).
ARG GIT_SHA=unknown
ENV GIT_SHA=$GIT_SHA

EXPOSE 8000

# Never run as root.
RUN useradd --create-home --uid 10001 app
USER app

CMD ["querycraft", "--help"]
