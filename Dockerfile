FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# Railway mounts a volume here. The container runs as root because a freshly
# mounted volume is root-owned; use a non-root image only if you pre-set
# ownership on the volume.
RUN mkdir -p /data

EXPOSE 8000

CMD ["sh", "-c", "set -e; if [ \"${ISG_RENDER_TEST_MIGRATIONS:-}\" = \"1\" ]; then python -m scripts.db_migrate --render-test-apply; fi; exec python -m uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --proxy-headers --forwarded-allow-ips=\"*\""]
