# Streamlit UI image. It only talks to the API over HTTP: no database URLs,
# no LLM key. Built by serving/compose.yaml (service "ui").
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --group ui --no-install-project

COPY src ./src
COPY .streamlit ./.streamlit
RUN uv sync --frozen --no-dev --group ui

ENV PATH="/app/.venv/bin:$PATH"

RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 8501
CMD ["streamlit", "run", "src/querycraft/ui/streamlit_app.py", \
     "--server.port", "8501", "--server.address", "0.0.0.0"]
