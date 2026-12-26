# Multi-stage Dockerfile for bdownload_bot
# Built in GitHub Actions -> ghcr.io, never built on the 1 GB RAM VPS.

FROM python:3.13-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY pyproject.toml ./
COPY bot ./bot

RUN pip install --upgrade pip && pip install .


FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    DATA_DIR="/app/data" \
    COOKIES_DIR="/app/cookies" \
    TMP_DIR="/tmp/bdownload_jobs"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno JS runtime required by yt-dlp for YouTube EJS challenges
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

COPY --from=builder /opt/venv /opt/venv
COPY bot ./bot

RUN mkdir -p /app/data /app/cookies /tmp/bdownload_jobs \
    && deno --version \
    && ffmpeg -version \
    && yt-dlp --version \
    && gallery-dl --version

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, sys, time; p='/tmp/bot_heartbeat'; sys.exit(0 if os.path.exists(p) and (time.time() - os.path.getmtime(p)) < 60 else 1)"

CMD ["python", "-m", "bot.main"]
