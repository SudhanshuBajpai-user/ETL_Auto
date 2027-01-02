FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    TZ=Asia/Kolkata

WORKDIR /app

# Install production dependencies
COPY backend/requirements.txt /app/backend/requirements.txt

RUN python -m pip install --no-cache-dir -r /app/backend/requirements.txt

# Copy application and ETL engine
COPY backend/__init__.py /app/backend/__init__.py
COPY backend/app /app/backend/app
COPY ETL_processing /app/ETL_processing

# Prepare persistent storage directories
RUN groupadd --system appgroup \
    && useradd --system --gid appgroup --home-dir /home/appuser appuser \
    && mkdir -p /data/storage/uploads \
       /data/storage/processed \
       /data/storage/reports \
       /data/storage/tmp_exports \
    && chown -R appuser:appgroup /data/storage

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
