# syntax=docker/dockerfile:1

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ca-certificates — HTTPS к Telegram, СМИ и Google News; tzdata — часовые пояса.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bot ./bot
COPY config ./config

# Каталог для SQLite. Владелец — непривилегированный пользователь.
RUN mkdir -p /app/data \
    && useradd --create-home --uid 10001 bot \
    && chown -R bot:bot /app

USER bot

VOLUME ["/app/data"]

CMD ["python", "-m", "bot"]
