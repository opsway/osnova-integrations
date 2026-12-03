FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

# Non-root. Cloud Run does not require it, but a container that reads
# mailboxes should not run as uid 0.
RUN useradd --create-home --uid 10001 ingest
USER 10001

ENV PORT=8080
EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn google_reader.app:app --host 0.0.0.0 --port ${PORT} --workers 1"]
