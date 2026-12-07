# ============================================================
# THVote Backend - Multi-stage Dockerfile
# ============================================================

# ---- Base Stage: Python 3.12 ----
FROM python:3.12-slim AS base

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONFAULTHANDLER=1

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libpq-dev \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# ---- Dependencies Stage ----
FROM base AS deps

# Install Python dependencies
COPY pyproject.toml .
RUN pip install --no-cache-dir --upgrade pip==26.2.2 wheel && \
    pip install --no-cache-dir -e . && \
    python -c "import certifi; assert tuple(map(int, certifi.__version__.split('.')[:2])) >= (2026, 10), certifi.__version__"

# ---- Builder Stage (for production optimization) ----
FROM base AS builder

COPY pyproject.toml .
RUN pip install --no-cache-dir --target=/app/deps -e .

# ---- Development Stage ----
FROM base AS development

ENV APP_ENVIRONMENT=development

# Copy virtual environment from deps
COPY --from=deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

# eMudhra/emSign: force all Python SSL clients (httpx/aiohttp/asyncpg/urllib)
# onto the certifi bundle rather than the container's system CA store.
ENV SSL_CERT_FILE=/usr/local/lib/python3.12/site-packages/certifi/cacert.pem \
    REQUESTS_CA_BUNDLE=/usr/local/lib/python3.12/site-packages/certifi/cacert.pem

# Install dev dependencies
RUN pip install --no-cache-dir uvicorn[standard] httpx

# Copy application code
COPY src/ ./src/
COPY alembic/ ./alembic/
COPY alembic.ini ./alembic.ini
# 运维脚本(mock 数据生成、数据回填等)需在容器内可执行,见 docs/operations/
COPY scripts/ ./scripts/
COPY .env.example .env

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Default command (development)
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]

# ---- Production Stage ----
FROM base AS production

# Copy virtual environment from deps
COPY --from=deps /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

# eMudhra/emSign: force all Python SSL clients onto certifi >= 2026.10.19.
ENV SSL_CERT_FILE=/usr/local/lib/python3.12/site-packages/certifi/cacert.pem \
    REQUESTS_CA_BUNDLE=/usr/local/lib/python3.12/site-packages/certifi/cacert.pem

# Install curl for health check (required for non-root user)
RUN apt-get update && apt-get install -y --no-install-recommends curl && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN groupadd --gid 1000 appgroup && \
    useradd --uid 1000 --gid appgroup --shell /bin/bash --create-home appuser

# Copy application code + Alembic migration assets
COPY --chown=appuser:appgroup src/ ./src/
COPY --chown=appuser:appgroup alembic/ ./alembic/
COPY --chown=appuser:appgroup alembic.ini ./alembic.ini
# 运维脚本(mock 数据生成、数据回填等)需在容器内可执行,见 docs/operations/
COPY --chown=appuser:appgroup scripts/ ./scripts/

# Switch to non-root user
USER appuser

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Default command (production)
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
