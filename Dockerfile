FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ .
COPY samples/ /samples/

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8080/api/health || exit 1

EXPOSE 8080

# One worker, several threads: the scan lives in the worker's memory, so a
# scan and the graph request after it must reach the same process. Threads
# keep the UI responsive while a long scan runs.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--timeout", "600", "--no-sendfile", "--access-logfile", "-", "--error-logfile", "-", "--config", "/dev/null", "app:app"]
