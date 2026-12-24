#!/usr/bin/env bash
# Обычный (локальный) запуск бота: ./run.sh
# Скрипт сам создаст .venv, установит зависимости и запустит бота.
set -euo pipefail

cd "$(dirname "$0")"

if command -v python3 >/dev/null 2>&1; then
    PYTHON=python3
else
    PYTHON=python
fi

if [ ! -x ".venv/bin/python" ]; then
    echo "Создаю виртуальное окружение .venv ..."
    "$PYTHON" -m venv .venv
fi

if ! .venv/bin/python -c "import aiogram" >/dev/null 2>&1; then
    echo "Устанавливаю зависимости ..."
    .venv/bin/python -m pip install --upgrade pip
    .venv/bin/python -m pip install -r materials/requirements.txt
fi

if [ ! -f ".env" ]; then
    cp .env.example .env
    echo "Создан .env — впишите TG_BOT_TOKEN и запустите снова: ./run.sh"
    exit 1
fi

exec .venv/bin/python -m code
