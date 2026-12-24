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

Веса `pytorch_model.bin` (~111,4 МиБ) больше лимита GitHub 100 МиБ, поэтому
файл хранится в git через **Git LFS** (см. `.gitattributes`). После клона
выполните `git lfs pull`; CI делает checkout с `lfs: true`.

Модель копируется в Docker-образ (`COPY models ./models`); отдельный том для
неё не нужен. Если модели нет на месте, классификация FinRuBERT завершится
понятной ошибкой «локальная модель не найдена»; сетевой fallback не выполняется
(скачивание отключено принудительно).
