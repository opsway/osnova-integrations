FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# No `git`: this sync talks to HTTP APIs and nothing else, holds what it reads in
# memory, and writes nothing to disk. The build context is this directory again:
# the shared package (Fleet's doorbell) went with Mycelium.
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 reader
USER 10001

# A batch run, not a server: it lists recordings, publishes what changed, exits.
ENTRYPOINT ["python", "-m", "grain_sync"]
