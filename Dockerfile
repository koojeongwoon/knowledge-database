FROM python:3.11-slim AS base
WORKDIR /app
ENV PATH="/opt/venv/bin:$PATH"

FROM base AS builder
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libpq-dev
COPY pyproject.toml README.md ./
RUN python -m venv /opt/venv && mkdir src && touch src/__init__.py \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .
COPY src/ ./src/
RUN pip install --no-cache-dir --no-deps . && pip check

FROM base AS runtime
# psycopg[binary] bundles libpq. Keep the compiler and headers in the builder.
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /app/src /app/src
COPY pyproject.toml README.md main.py tests/search_quality_development.json tests/search_quality_gates.json ./
RUN python -c "import psycopg, psycopg_pool, pgvector, uvicorn; assert psycopg.pq.__impl__ == 'binary'"
EXPOSE 8000
CMD ["uvicorn", "src.api.mcp_server:app", "--host", "0.0.0.0", "--port", "8000"]
