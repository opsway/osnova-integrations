FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 reader
USER 10001

ENV PORT=8080
EXPOSE 8080

# Single worker: the event handler is IO-bound and must answer inside GitHub's
# 10-second budget, and the member directory is cached in this process.
# Concurrency comes from Cloud Run instances, not threads.
CMD ["sh", "-c", "exec uvicorn github_reader.app:app --host 0.0.0.0 --port ${PORT} --workers 1"]
