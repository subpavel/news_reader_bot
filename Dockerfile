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

COPY materials/requirements.txt materials/requirements-ml.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Локальная FinRuBERT: по умолчанию образ собирается с torch/transformers.
# Для облегчённого образа без ML: docker build --build-arg INSTALL_ML=false .
ARG INSTALL_ML=true
RUN if [ "$INSTALL_ML" = "true" ]; then pip install --no-cache-dir -r requirements-ml.txt; fi

COPY code ./code
COPY config ./config
# Локальная FinRuBERT: файлы модели лежат в models/finrubert (git LFS)
# и копируются в образ.
COPY models ./models

# Российский доверенный корневой сертификат нужен для tbank.ru/Пульса.
# build_ssl_context() добавляет к системному хранилищу ещё и certifi.
RUN cp config/certs/russian_trusted_root_ca.crt \
       /usr/local/share/ca-certificates/russian_trusted_root_ca.crt \
    && update-ca-certificates

# Каталог для SQLite. Владелец — непривилегированный пользователь.
# Модель уже скопирована в /app/models из build context.
RUN mkdir -p /app/data \
    && useradd --create-home --uid 10001 bot \
    && chown -R bot:bot /app

USER bot

VOLUME ["/app/data"]

CMD ["python", "-m", "code"]
