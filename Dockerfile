# Scheduled job image for Railway (or any container host).
# Railway: set the service's Cron Schedule to */5 * * * * and Restart Policy to Never.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first for layer caching, then the project itself.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-install-project
COPY src ./src
COPY config ./config
COPY migrations ./migrations
RUN uv sync --locked

RUN useradd --create-home --uid 10001 app
USER app

# One run, then exit. Configuration comes from environment variables, never a baked .env.
CMD ["/app/.venv/bin/tftp", "run"]
