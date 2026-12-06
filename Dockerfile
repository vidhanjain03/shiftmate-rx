# Shiftmate Rx on Cloud Run
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    SHIFTMATE_LOG_TO_FILE=0

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
# State (SQLite, runtime stock, learned memory) lives in data/; it resets when the instance restarts.
RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

# One worker: picker and counter sockets must share the same in-memory orchestrator.
CMD exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --workers 1 --ws-ping-interval 20 --ws-ping-timeout 20
