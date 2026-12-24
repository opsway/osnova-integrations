# Locked: the packages and their hashes are uv.lock's, uv and Python are pinned by digest.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app

# No `git`: this sync talks to HTTP APIs and nothing else, holds what it reads in
# memory, and writes nothing to disk. The build context is this directory again:
# the shared package (Fleet's doorbell) went with Mycelium.
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./

# --locked: fails when uv.lock is missing or behind pyproject.toml. --no-build: wheels
# only, since a source build fetches build tools no lock holds.
RUN uv sync --locked --no-build --no-cache --compile-bytecode --no-python-downloads

COPY src ./src

RUN useradd --create-home --uid 10001 reader
USER 10001

# A batch run, not a server: it lists recordings, publishes what changed, exits.
ENTRYPOINT ["python", "-m", "grain_sync"]
