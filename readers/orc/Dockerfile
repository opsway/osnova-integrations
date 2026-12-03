FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# No `git`, no disk: one GET to ORC, one Pub/Sub publish per organization in scope.
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 reader
USER 10001

# A batch run, not a server: it reads the report, publishes, exits.
ENTRYPOINT ["python", "-m", "orc_reader"]
