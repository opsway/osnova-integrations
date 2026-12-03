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

# A batch run, not a server: it reads Jira, publishes, and exits. Cloud Run Jobs
# expect exactly that — a service would need an HTTP listener this has no use for.
ENTRYPOINT ["python", "-m", "jira_sync"]
