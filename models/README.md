# Локальная модель тональности

В этой папке лежит локальная FinRuBERT (`apkonsta/finrubert`, Apache-2.0).
Скачивание из Hugging Face отключено: используется только локальная папка
`models/finrubert`.

Ожидаемые файлы в `models/finrubert`:

- `config.json`
- `pytorch_model.bin`
- `tokenizer.json`
- `tokenizer_config.json`
- `vocab.txt`
- `special_tokens_map.json`

Настройки по умолчанию:

```env
HF_MODEL=models/finrubert
HF_CACHE_DIR=
HF_LOCAL_FILES_ONLY=true
```

`HF_HUB_OFFLINE=1` и `TRANSFORMERS_OFFLINE=1` выставляются кодом перед
загрузкой; `HF_CACHE_DIR`/`HF_TOKEN`/`HF_LOCAL_FILES_ONLY` оставлены для
совместимости и не включают сетевую загрузку.

Папка `models/finrubert` исключена из git (файлы весят ~120 МБ). В
`docker-compose.yml` она монтируется в контейнер как `/app/models:ro`;
образ Docker модель не содержит и в сеть за ней не ходит. Если модели нет на
месте, классификация FinRuBERT завершится понятной ошибкой «локальная модель не
найдена»; сетевой fallback не выполняется (скачивание отключено принудительно).
