# Production image for the PSEB server (built by .github/workflows/deploy.yml, pushed to GHCR).
# Ships Alembic; migrations run on start (deploy.sh dumps the DB first and rolls back on bad health).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    QURA_STORAGE_DIR=/data/storage

WORKDIR /app

COPY pyproject.toml ./
RUN pip install .

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data/storage && chown -R appuser /data/storage
USER appuser

EXPOSE 8787

CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8787 --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
