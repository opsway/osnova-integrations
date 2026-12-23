# Locked: the packages and their hashes are uv.lock's, uv and Python are pinned by digest.
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./

# --locked: fails when uv.lock is missing or behind pyproject.toml. --no-build: wheels
# only, since a source build fetches build tools no lock holds.
RUN uv sync --locked --no-build --no-cache --compile-bytecode --no-python-downloads

COPY src ./src

# Non-root. Cloud Run does not require it, but a container that reads
# mailboxes should not run as uid 0.
RUN useradd --create-home --uid 10001 ingest
USER 10001

ENV PORT=8080
EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn google_reader.app:app --host 0.0.0.0 --port ${PORT} --workers 1"]
