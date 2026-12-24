# Мониторинг упоминаний АВО — сборщик, веб-кабинет и Telegram-бот

Система следит за упоминаниями организации **АВО** (Ассоциация владельцев
облигаций) в СМИ, Telegram, веб-форумах и Пульсе Т-Инвестиций. Настраиваемые
ключевые слова с русской морфологией, личные настройки пользователей, журнал
упоминаний с авторами и экспортом, веб-кабинет с фильтрами и агрегатами,
опциональный Telegram-бот и опциональная тональность.

> Monitoring system for "АВО" mentions: collector (RSS, Google News, Dzen,
> Telegram, forums, T-Invst Pulse), SQLite + JSONL/CSV mention log, FastAPI web
> cabinet, optional Telegram bot and optional sentiment layer. Python 3.12+,
> Docker-ready.

## Содержание

- [Возможности](#возможности)
- [Как это работает](#как-это-работает)
- [Быстрый старт](#быстрый-старт)
- [Режимы запуска](#режимы-запуска)
- [Веб-кабинет](#веб-кабинет)
- [Команды Telegram-бота](#команды-telegram-бота)
- [Ключевые слова и источники](#ключевые-слова-и-источники)
- [Автор, файл-лог и отчёты](#автор-файл-лог-и-отчёты)
- [Тональность](#тональность)
- [База данных](#база-данных)
- [Конфигурация и секреты](#конфигурация-и-секреты)
- [Telegram: каналы, чаты, топики и прокси](#telegram-каналы-чаты-топики-и-прокси)
- [Развёртывание и эксплуатация](#развёртывание-и-эксплуатация)
- [Разработка](#разработка)
- [Ограничения](#ограничения)
- [Лицензия](#лицензия)

## Возможности

- **Источники:** RSS/Atom, Google News, Дзен (через индекс Google News),
  публичные Telegram-каналы (`t.me/s`), Telegram-чаты и форумы через Bot API
  (с топиками), веб-форумы (RSS или HTML с CSS-селекторами), Пульс Т-Инвестиций
  (best-effort, публичный JSON API).
- **Автор публикации:** извлекается из RSS (`author`/`dc:creator`), Telegram
  (имя отправителя или название канала/чата), Пульса (ник профиля); для Google
  News/Дзена автора нет — показывается «не указан».
- **Ключевые слова:** русская морфология (pymorphy3), регистрозависимые
  аббревиатуры, исключения `!слово`, регулярные выражения `re:...`.
- **Личные настройки:** у каждого пользователя свои слова, источники,
  уведомления и посты. Администраторов нет.
- **Журнал упоминаний:** SQLite + файл-лог `data/mentions.jsonl` и
  `data/mentions.csv` (одна запись на совпадение, без дублей по uid).
- **Отчёты:** CLI `python -m bot.report` (группировки по источнику, автору,
  паре и дням; table/CSV/XLSX) и команда `/export` в боте.
- **Веб-кабинет:** журнал с фильтрами и поиском, карточка упоминания, сводка с
  агрегатами и топами, экспорт CSV/XLSX, ручные отметки и ручная тональность.
  **Настройки слов и источников** (как в Telegram) и **регистрация**
  веб-пользователей. Требует логин/пароль, без внешних CDN.
- **Telegram-бот — опционально:** команды, установка слов и источников, сводка
  за сутки, поиск по истории, срочные уведомления. При `ENABLE_TELEGRAM=false`
  не запускается и токен не нужен.
- **Тональность — опционально:** провайдеры `finrubert` (локальная модель),
  `jev`, `llm`, `rule`, `manual`, `none`; каждый пользователь выбирает
  модель/провайдера и пороги в веб-настройках; режимы `shadow`/`active`;
  предохранитель по ошибкам; ручная метка приоритетнее модели.
- **Docker:** отдельные сервисы `collector`, `web` и опциональный `bot`
  (профиль `telegram`), healthcheck, тома `config`/`data`.

## Как это работает

```
┌──────────────┐   ┌──────────────┐   ┌──────────────┐
│ collector    │   │ bot (опц.)   │   │ web          │
│ RSS, Google, │   │ команды,     │   │ журнал,      │
│ Дзен, t.me/s,│   │ Telegram-чаты│   │ фильтры,     │
│ форумы, Пульс│   │ и уведомления│   │ сводка,      │
└──────┬───────┘   └──────┬───────┘   │ экспорт      │
       │                  │           └──────┬───────┘
       └──────────┬───────┘                  │
          ┌───────▼──────────────────────────▼──────┐
          │ SQLite (data/bot.sqlite3)               │
          │ posts, users, user_keywords,            │
          │ user_sources, state, source_stats       │
          └───────┬─────────────────────────────────┘
                  │
       ┌──────────▼────────────┐
       │ data/mentions.jsonl   │
       │ data/mentions.csv     │
       └───────────────────────┘
```

- **Сборщик** опрашивает источники, применяет слова пользователя, сохраняет
  посты в SQLite и пишет каждое совпадение в файл-лог. Повторные материалы по
  uid не обрабатываются повторно.
- **Telegram-бот** получает сообщения из чатов (если добавлен), обрабатывает
  команды и отправляет уведомления. При раздельном запуске уведомления идут
  через очередь `notified=0`; сборщик только складывает совпадения в очередь.
- **Веб-кабинет** читает ту же SQLite и показывает **общий журнал организации**:
  одинаковые посты разных пользователей (один `source_id` + `uid`) схлопываются
  в одну запись. У каждого веб-пользователя свои слова и источники (как у
  Telegram-пользователей), и они тоже пополняют общий журнал; уведомления в
  Telegram веб-пользователям не отправляются.
- **Первый опрос** источника: `initial_backfill_hours: 24` — разово присылает
  свежий архив при проверке; поставьте `0`, если нужен строгий realtime.
- Материалы старше `max_item_age_hours` (6 ч) не уведомляются, но сохраняются и
  попадают в журнал/отчёт.

## Быстрый старт

Нужны Docker Engine с Compose **или** Python 3.12+. Для веб-кабинета нужен
хотя бы один аккаунт: можно задать `WEB_USERS` (служебный админ) или
зарегистрироваться на странице `/register`. Токен Telegram нужен только при
`ENABLE_TELEGRAM=true`.

### Подготовка `.env`

```bash
cp .env.example .env
```

Для входа в веб-кабинет:

- **Регистрация** — по умолчанию включена (`WEB_REGISTRATION_ENABLED=true`):
  откройте `/register` и создайте аккаунт. Новому пользователю сразу выдаются
  дефолтные слова/источники; их можно менять на странице `/settings`.
- **`WEB_USERS=логин:хеш`** — служебные аккаунты (создаются/обновляются при
  старте). Хеш пароля:

  ```bash
  python -m bot.web --hash-password --login admin
  # или в Docker:
  docker compose run --rm web python -m bot.web --hash-password --login admin
  ```

  Команда выведет строку вида `admin:pbkdf2_sha256$260000$...`; вставьте её в
  `.env` целиком. Несколько пользователей — через запятую.
- **`WEB_REGISTRATION_ENABLED=false`** — выключить самостоятельную регистрацию
  (тогда нужен хотя бы один аккаунт из `WEB_USERS` или уже созданный в БД).
- **`WEB_SECRET_KEY`** — случайная строка для подписи cookie (можно сгенерировать:
  `python -c "import secrets; print(secrets.token_urlsafe(32))"`). Если пусто,
  ключ генерируется при старте, и после перезапуска нужно войти заново.

Опционально:

- `ENABLE_TELEGRAM=false/true`, `TG_BOT_TOKEN`, `TELEGRAM_PROXY`,
  `ALLOWED_USER_IDS`;
- `DB`/`TZ`/`LOG_LEVEL`, `MENTIONS_LOG_PATH`, `MENTIONS_CSV_PATH`;
- `WEB_HOST`, `WEB_PORT`, `WEB_READONLY`, `WEB_REGISTRATION_ENABLED`;
- `SENTIMENT_*` (по умолчанию тональность выключена).

### Вариант 1 — Docker (рекомендуется для сервера)

```bash
cp .env.example .env
# заполнить .env (WEB_USERS, при необходимости токен)
mkdir -p data
docker compose up -d --build
```

Поднимутся два сервиса:

- `collector` — сбор и запись лога (`python -m bot collector`);
- `web` — веб-кабинет на `http://localhost:8080` (`python -m bot.web`).

Telegram-бот включается отдельным профилем:

```bash
# в .env: ENABLE_TELEGRAM=true, TG_BOT_TOKEN=...
docker compose --profile telegram up -d --build
```

- Логи: `docker compose logs -f --tail=200`.
- Остановить: `docker compose down` (данные останутся).
- Обновить после `git pull`: `docker compose up -d --build`.
- На Linux дайте права пользователю контейнера (uid 10001):
  `sudo chown -R 10001:10001 config data`.
- Healthcheck: у `collector` проверяется heartbeat `data/collector.heartbeat`, у
  `web` — HTTP `/healthz`.

### Вариант 2 — локально (Python)

```bash
python -m venv .venv
.venv\Scripts\activate           # Windows
# source .venv/bin/activate      # Linux/macOS
pip install -r requirements.txt
cp .env.example .env
# заполнить .env, сгенерировать WEB_USERS:
python -m bot.web --hash-password --login admin
```

Запуск в двух терминалах:

```bash
python -m bot              # сборщик + Telegram-бот, если ENABLE_TELEGRAM=true;
                           # иначе только сборщик
python -m bot.web          # веб-кабинет на http://localhost:8080
```

Без Telegram-бота (токен не нужен):

```bash
# .env: ENABLE_TELEGRAM=false
python -m bot collector    # только сбор
python -m bot.web          # веб-кабинет
```

Локальные скрипты `run.bat` / `run.sh` создают `.venv`, ставят зависимости,
создают `.env` и запускают `python -m bot`; веб-кабинет запускается отдельно
командой `python -m bot.web`.

### Первые шаги

1. Откройте `http://localhost:8080` (или адрес сервера) и войдите под логином из
   `WEB_USERS` или зарегистрируйтесь на `/register`. Журнал и сводка работают,
   даже если Telegram-бот выключен.
2. Проверьте, что сборщик опрашивает источники: в `data/` появятся
   `bot.sqlite3`, `mentions.jsonl`, `mentions.csv`, `collector.heartbeat`.
3. При включённом боте отправьте ему `/start` в личном чате — появятся
   уведомления и личные слова/источники. `/settings` открывает меню.
4. Если добавляете Telegram-чат/форум: добавьте бота в чат, сделайте его
   администратором **или** отключите privacy mode в @BotFather
   (`/setprivacy` → Disable), затем укажите `chat_id` в источнике.

## Режимы запуска

| Команда | Что запускает |
|---|---|
| `python -m bot` | auto: при `ENABLE_TELEGRAM=true` — сборщик + бот; при `false` — только сборщик |
| `python -m bot collector` | только сборщик (без токена, без Telegram-уведомлений) |
| `python -m bot bot` | только Telegram-бот (команды, Telegram-чаты, доставка уведомлений); требует `ENABLE_TELEGRAM=true` и токен |
| `python -m bot.web` | веб-кабинет (FastAPI + uvicorn) |
| `python -m bot.report` | отчёт по БД (CLI) |
| `python -m bot.sentiment` | переклассификация/оценка тональности (CLI) |
| `python -m bot.health collector|web` | healthcheck для Docker |

В Docker сервисы `collector` и `web` используют явные команды, поэтому
`ENABLE_TELEGRAM` не заставляет их запускать лишний процесс. Сервис `bot`
включён профилем `telegram`.

## Веб-кабинет

Открывается на `WEB_HOST:WEB_PORT` (по умолчанию `0.0.0.0:8080`).

- **Журнал** (`/`) — упоминания с фильтрами:
  период с/по, источник, автор, тип источника (`rss`, `google_news`, `dzen`,
  `telegram_web`, `telegram`, `forum`, `pulse`), слово из сработавших,
  полнотекстовый поиск по тексту, тональность (в active-режиме), «на проверке»,
  «обработано», «важно». Сортировка, пагинация; все фильтры сохраняются в URL.
- **Сводка** (`/summary`) — группировка: по источнику, по автору, по паре
  «источник + автор», по дням; колонки «Количество», «Доля от общего, %» и
  тональные (при наличии); итоговая строка; топ источников и авторов. Экспорт
  CSV/XLSX с текущими фильтрами и группировкой.
- **Карточка** (`/mention/{id}`) — полный текст, ссылка, источник, автор,
  вероятности тональности; ручные отметки «обработано/важно» и ручная
  тональность (если `WEB_READONLY=false`). Ручная метка имеет приоритет над
  моделью.
- **Экспорт** (`/export?format=csv|xlsx&group=...`) — колонки совпадают с
  таблицей сводки.
- **Настройки** (`/settings`) — личные ключевые слова, источники и **тональность**
  текущего веб-пользователя: добавить/удалить слово, добавить источник по
  URL/`@каналу`, импорт слов (текст/`.txt`) и источников (YAML/файл) с заменой
  или дополнением, а также выбор модели/провайдера тональности, режима,
  fallback-цепочки и порогов. Те же правила и форматы, что в Telegram; изменения
  подхватываются сборщиком в течение ~20 секунд. Новому веб-пользователю при
  регистрации выдаются дефолтные слова и источники, как Telegram-пользователю.
  Журнал при этом остаётся общим: все аккаунты пополняют один сбор упоминаний
  организации; в журнале/сводке для вошедшего пользователя показываются метки
  его копий (если они есть), иначе — общие.
- **Регистрация** (`/register`) — логин (3–64 символа: буквы/цифры/`._@-`) и
  пароль (от 8 символов). Включается `WEB_REGISTRATION_ENABLED=true` (по
  умолчанию); `false` — только аккаунты из `WEB_USERS`/БД. Роль хранится в БД
  (`admin` для `WEB_USERS`, `user` для регистрации), но разграничение прав по
  ролям не обязательно по ТЗ и сейчас не применяется.
- **Авторизация:** логин/пароль, пароли — PBKDF2-SHA256 хеши; сессионная
  cookie; выход через POST. Аккаунты хранятся в таблице `web_users` и связаны с
  записью в `users` (отрицательный `user_id`), поэтому у веб-пользователя свои
  слова/источники, но нет Telegram-уведомлений. `ALLOWED_USER_IDS` к вебу не
  относится.
- **Безопасность:** ответы с `X-Robots-Tag: noindex, nofollow`, `X-Frame-Options:
  DENY`, `Cache-Control: no-store`. Для публичного доступа ставьте перед
  кабинетом reverse proxy с HTTPS (Caddy/nginx); сам кабинет отдаёт HTTP.
  Открытая регистрация доступна всем, кто видит страницу `/register` —
  выключите её (`WEB_REGISTRATION_ENABLED=false`) на публичном сервере, если
  это нежелательно.
- **Только чтение:** `WEB_READONLY=true` (по умолчанию) — ручные отметки и
  ручная тональность запрещены (POST вернёт 403). Поставьте `false`, если нужно
  редактировать.
- **Теневой режим тональности:** при `SENTIMENT_MODE=shadow` результаты
  сохраняются, но в таблицах/сводке/экспорте тональные колонки скрыты; в
  карточке показывается пометка о теневом режиме.

## Команды Telegram-бота

Все команды работают с **личными** настройками отправителя. Бот открыт всем,
если `ALLOWED_USER_IDS` пуст (при старте пишется предупреждение); иначе
отвечает только пользователям из списка.

| Команда | Что делает |
|---|---|
| `/start` | выдать настройки по умолчанию (если ещё не выданы), отметить чат открытым и снять паузу |
| `/settings` | меню настроек с кнопками: слова, источники, импорт, справка |
| `/help` | список команд |
| `/id` | `user_id` и `chat_id` |
| `/status` | моё состояние: слова, источники, посты, последние опросы |
| `/keywords` | мои слова с кнопками удаления и добавления/импорта |
| `/add_keyword [фраза]` | добавить слово; без фразы спросит её сообщением |
| `/del_keyword [номер/фраза]` | удалить слово; без аргумента покажет кнопки |
| `/import_keywords [replace]` | импорт моих слов: текстом (по фразе на строку) или `.txt`-файлом |
| `/sources` | мои источники с кнопками удаления и добавления/импорта |
| `/add_source [URL\|@канал]` | быстро добавить RSS-ленту или публичный Telegram-канал |
| `/import_sources [replace]` | импорт моих источников: YAML-текстом или файлом |
| `/digest [часы]` | мои упоминания за период (по умолчанию 24 ч, до 168 ч); источники опрашиваются параллельно |
| `/export [дней]` | CSV моих упоминаний за период (до 5000 строк) |
| `/search <текст>` | поиск по моим сохранённым постам |
| `/mentions [текст]` | последние мои упоминания (или по запросу) |
| `/test <текст>` | проверить текст на совпадения моими словами |
| `/demo` | пример уведомления |
| `/check` | внеочередной опрос моих источников |
| `/pause` / `/resume` | пауза / возобновление моих уведомлений |
| `/stop` | пауза уведомлений с пояснением (бот продолжает работать) |
| `/reload` | перечитать мои слова и источники из базы (после CLI-импорта) |
| `/cancel` | отменить ввод |

## Ключевые слова и источники

### Значения по умолчанию

- **Слова:** `config/keywords.txt` — только связанное с АВО: `АВО` (капсом,
  регистрозависимо) и полное название «Ассоциация владельцев облигаций».
  Слов про дефолты, ФНС, аресты и другие темы в дефолтах нет.
- **Источники:** `config/config.yaml` → `sources`: Google News с явным запросом
  `"АВО" when:7d`, Дзен с `"АВО"`, Telegram-чат Good Bonds, Интерфакс, РБК,
  Ведомости, Коммерсантъ, Frank Media, Банк России, Smart-Lab, официальный
  профиль Пульса `bondholders.official` и лента хэштега `#АВО` в Пульсе.
  Google News и Дзен с явным запросом дают точную выдачу (OR-запрос по всем
  словам размывает результаты).
- **Важно:** файлы `config/config.yaml` и `config/keywords.txt` — стартовые
  значения для **новых** пользователей. Уже существующим настройки меняются
  через `/keywords`, `/sources`, `/settings`, `/add_*`, `/import_*` (или, для
  новых дефолтов, разово: `/import_keywords replace` и `/import_sources replace`).

### Ключевые слова

Правила записи (в файле импорта и в командах):

| Запись | Значение |
|---|---|
| `АВО` | аббревиатура капсом — ищется с учётом регистра; «Аво» и «Астерикс Аво» не ловятся |
| `Ассоциация владельцев облигаций` | фраза, морфология учитывается |
| `облигаций` | слово, морфология учитывается: найдёт «облигации», «облигациям»; используйте осторожно, чтобы не ловить нерелевантные упоминания |
| `re:\bАВО\b` | регулярное выражение (длина до 500 символов, не более 50 штук; проверка в отдельном потоке с таймаутом) |
| `!АВО Капитал` | пример исключения: если встретилось, материал пропускается |

Дубликаты, строки длиннее 200 символов и регулярки с ошибкой пропускаются —
их количество показывается в результате импорта.

### Источники

| Тип | Что это | Обязательные поля |
|---|---|---|
| `rss` | RSS/Atom-лента СМИ | `url` |
| `google_news` | новостной индекс Google News | `query` или пусто = из слов пользователя |
| `dzen` | Дзен через индекс, источник добавляет `site:dzen.ru` | `query` или пусто |
| `telegram_web` | публичный канал через `t.me/s/<канал>` | `username` |
| `telegram` | чат/канал/форум через Bot API | `chat_id` или `username` |
| `forum` | веб-форум: RSS или HTML с селекторами | `url`; для HTML — `item_selector` и др. |
| `pulse` | Пульс Т-Инвестиций (best-effort) | `query` (тикер или `#хэштег`) или `username` (ник профиля) |

Как изменять свои источники:

1. **Кнопками:** `/sources` → ❌ удалить, «➕ Добавить источник».
2. **Быстро:** `/add_source https://example.com/rss.xml`,
   `/add_source t.me/example_channel`, `/add_source @example_channel`.
   Приватные/инвайт-ссылки (`t.me/+…`, `t.me/joinchat/…`, `t.me/c/…`) отклоняются
   с понятным сообщением: добавьте бота в чат и импортируйте тип `telegram` с
   `chat_id`.
3. **YAML:** `/import_sources` → пришлите YAML-текст или файл `.yaml`/`.txt`;
   шаблон — [config/sources.example.yaml](config/sources.example.yaml).
   Для `forum` (HTML) укажите `item_selector`, `title_selector`,
   `text_selector`, `author_selector`, `link_selector`, `date_selector`; если
   URL отдаёт RSS, селекторы не нужны.
4. Изменения применяются сразу (в раздельном режиме сборщик подхватывает их в
   течение ~20 секунд).

**Telegram-чаты и форумы:** бот сам не вступает по инвайт-ссылкам; добавьте его
участником (для чтения всех сообщений — администратором или с выключенным
privacy mode). История чата недоступна — бот видит сообщения только с момента
вступления. Сообщения форумов различаются по ветке: в журнале и логе источник
отображается как `«Название чата · ветка #N»` (или название темы, если Telegram
его прислал). В режиме `ENABLE_TELEGRAM=false` приватные чаты и Telegram-чаты
не мониторятся; публичные каналы через `t.me/s` продолжают работать.

**Пульс:** публичный JSON API веб-версии
(`/api/invest-gw/social/v1/…`, без входа). Поддерживаются три режима:
`username` — посты профиля (например, `bondholders.official`), `query: SBER` —
лента тикера, `query: "#АВО"` — лента хэштега (UUID хэштега берётся из
публичной страницы `/invest/social/hashtag/…/`). Для ленты хэштега его метка
добавляется к тексту поста, чтобы срабатывало слово `АВО`. Источник помечен
как неполный и может сломаться при изменении API — тогда он штатно падает,
остальные источники работают. Профили, скрытые автором, пропускаются.
Для tbank.ru используется российский доверенный корневой сертификат: на Windows
он берётся из системного хранилища, в Docker добавлен в образ
(`config/certs/russian_trusted_root_ca.crt`), а к нему через `build_ssl_context`
добавляются сертификаты certifi.

### Импорт

Импорт всегда адресный: в боте — отправителю, в CLI — пользователю с
`--user-id`. Форматы независимые: слова — текст (`.txt`), источники — YAML.

- **В боте:** `/import_keywords` → пришлите **текст** (по фразе на строку) или
  **файл** `.txt`; `/import_sources` → YAML-текст или файл. По умолчанию
  добавляется/обновляется по id; `replace` заменяет весь набор.
- **CLI:**

  ```bash
  python -m bot.importer keywords keywords.txt --user-id 123456789
  python -m bot.importer keywords keywords.txt --user-id 123456789 --replace
  python -m bot.importer sources sources.yaml --user-id 123456789
  python -m bot.importer sources sources.yaml --user-id 123456789 --replace
  ```

  Пользователь должен уже быть в базе (писал боту). После CLI-импорта, если бот
  запущен, отправьте ему `/reload`.

Шаблон YAML со всеми типами: [config/sources.example.yaml](config/sources.example.yaml).
Поля: `id`, `type`, `title`, `enabled`, `url`, `query`, `username`, `chat_id`,
`item_selector`/`title_selector`/`text_selector`/`author_selector`/
`link_selector`/`date_selector`, `interval_sec`, `max_items`, `window_days`,
`language`.

## Автор, файл-лог и отчёты

### Автор публикации

- RSS/Atom: `entry.author`, `dc:creator`, `creator`; HTML очищается. Если автор —
  URL (например, Smart-Lab), сохраняется последний сегмент пути (читаемое имя)
  либо домен; см. `_clean_author` в `bot/sources/rss.py`.
- Google News/Дзен: автора в выдаче нет; издание уже в `source_title`
  («Google News: <издание>»), `author` пустой → «не указан».
- Telegram: для канала/чата — название; для группы — имя автора сообщения
  (`from_user`), для анонимного админа — название чата.
- Пульс: ник профиля.
- Автор выводится в уведомлении, `/digest`, отчётах, CSV/XLSX и файл-логе.

### Файл-лог упоминаний

- `data/mentions.jsonl` — append-only, UTF-8, одна строка — один JSON; ротация по
  дням не включена (пути настраиваются `MENTIONS_LOG_PATH`/`MENTIONS_CSV_PATH`).
- `data/mentions.csv` — разделитель `;`, UTF-8 с BOM, те же колонки;
  `matched` — через `;`.
- Поля: `found_at` (UTC ISO), `published_at`, `source_id`, `source_title`,
  `source_kind`, `author`, `title`, `url`, `uid`, `matched` (массив), при
  включённой тональности — `sentiment`, `sentiment_confidence`,
  `sentiment_source`, `sentiment_needs_review`; иначе `null`.
- Запись идёт из одного места с блокировкой; повтор по `(source_id, uid)` не
  пишется, в том числе после перезапуска (проверка по существующему JSONL).
  Ошибка записи логируется и не прерывает сбор/уведомления. При включённой
  тональности запись выполняется после попытки классификации; при выключенной —
  сразу после сохранения.

### Отчёт `bot.report`

```bash
python -m bot.report --since 30d --group-by source,author
python -m bot.report --since 30d --group-by source,author --format csv --output report.csv
python -m bot.report --since 7d --group-by day --format xlsx --output report.xlsx
```

- `--since`: `30d`, `24h`, дата `2026-01-01`, `all`.
- `--group-by`: `source`, `author`, `source,author` (или `pair`), `day`; можно
  комбинировать.
- `--format`: `table` (по умолчанию), `csv`, `xlsx`; для `xlsx` нужен `--output`.
- `--user-id` — ограничить одним пользователем (без него — общий журнал с
  дедупликацией по `source_id + uid`).
- Колонки: группы, «Количество», «Доля от общего, %»; при наличии тональности
  (в режиме `active`) — «Позитив», «Нейтрально», «Негативно», «На проверке»,
  «Без оценки», итоговая строка «Всего». Доля — от всех упоминаний выборки;
  проценты в тональных колонках — от классифицированных в группе.
- В боте `/export [дней]` отправляет CSV моих упоминаний (до 5000 строк).

## Тональность

Опциональный слой после сохранения упоминания, по умолчанию **выключен**:
`SENTIMENT_ENABLED=false`, `SENTIMENT_MODE=shadow`. Значения из `.env` — базовые
(по умолчанию); каждый веб-пользователь может переопределить тональность у себя
на странице `/settings`: включение, режим, модель/провайдер, резервную цепочку,
пороги. Настройки хранятся в `user_settings` и применяются к копиям постов
именно этого пользователя.

### Настройки (`.env` — значения по умолчанию)

```env
SENTIMENT_ENABLED=false
SENTIMENT_MODE=shadow            # off | shadow | active
SENTIMENT_PROVIDER=jev           # jev | llm | rule | finrubert | manual | none
SENTIMENT_FALLBACK_CHAIN=jev,llm,rule,manual
JEV_BASE_URL=https://api.aitunnel.ru/v1/decisions
JEV_API_KEY=
JEV_MODEL=jev-1.14
JEV_TIMEOUT_SEC=15
JEV_MAX_RETRIES=2
LLM_BASE_URL=
LLM_API_KEY=
LLM_MODEL=
LLM_TEMPERATURE=0
LLM_TIMEOUT_SEC=30
LLM_MAX_RETRIES=2
# Локальная модель FinRuBERT (нужны torch и transformers из requirements-ml.txt)
HF_MODEL=apkonsta/finrubert
HF_CACHE_DIR=data/huggingface
HF_DEVICE=cpu
HF_MAX_LENGTH=512
HF_TIMEOUT_SEC=60
HF_LOCAL_FILES_ONLY=false
HF_TOKEN=
# Словарные шаблоны rule (регулярные выражения); по умолчанию — встроенные.
RULE_POSITIVE_WORDS=поддерж\w*|одобр\w*|поздрав\w*|поблагодар\w*|призна\w+ заслуг|защит\w*|в поддержку|конструктивн\w+ предложен\w*|высоко оцени\w*
RULE_NEGATIVE_WORDS=критик\w*|раскритик\w*|обвин\w*|скандал\w*|претенз\w*|провал\w*|мошенн\w*|обман\w*|негативн\w*|возмущ\w*|жалоб\w*|дискредит\w*
SENTIMENT_MIN_RELEVANCE=0.6
SENTIMENT_NEG_THRESHOLD=0.7
SENTIMENT_POS_THRESHOLD=0.7
SENTIMENT_REVIEW_ZONE=0.6
SENTIMENT_BREAKER_FAILS=5
SENTIMENT_BREAKER_PAUSE_SEC=600
SENTIMENT_MAX_CHARS=1200
SENTIMENT_PROMPT_VERSION=v1
```

### Провайдеры и правила

- `jev` — модель решений AITUNNEL `POST /v1/decisions` (типизированные вопросы:
  `is_relevant` типа `noul`, `sentiment` типа `choice`, `importance`; вероятности,
  стоимость из `usage.cost_rub`).
- `llm` — запасной OpenAI-совместимый `chat/completions` с `response_format:
  json_object`, `temperature=0` (по умолчанию, можно изменить лично); ожидается
  JSON с `relevant`, `sentiment`, `confidence`, `probabilities`, `evidence`.
- `rule` — словарный классификатор без внешнего API; позитивные и негативные
  шаблоны (регулярные выражения) задаются в `RULE_POSITIVE_WORDS` /
  `RULE_NEGATIVE_WORDS` или лично в веб-настройках.
- `finrubert` — **локальная модель** [apkonsta/finrubert](https://huggingface.co/apkonsta/finrubert)
  (Apache-2.0, база `cointegrated/rubert-tiny2`, обучена на русском
  FinancialPhraseBank): классифицирует финансовый текст на positive/neutral/negative.
  Модель скачивается один раз в `HF_CACHE_DIR` (`data/huggingface`, ~230 МБ;
  этим каталог не попадает в git) и работает на CPU; интернет после скачивания
  не нужен (`HF_LOCAL_FILES_ONLY=true`). Для неё ставятся отдельные зависимости:
  `pip install -r requirements-ml.txt` (torch + transformers; в Docker —
  `INSTALL_ML=true`). Модель не оценивает релевантность АВО (relevance = 1.0):
  она смотрит на тональность переданного фрагмента, поэтому предсказания
  остаются тональностью финансового текста, а не специально «тональностью
  упоминания АВО». Требует валидации на размеченной выборке, как и остальные
  провайдеры.
- `manual` — только ручная разметка в веб-кабинете; автоматической обработки нет.
- `none` — тональность выключена.
- Цепочка `SENTIMENT_FALLBACK_CHAIN`: при ошибке/недоступности провайдера запрос
  уходит следующему; если не сработал никто — пишется `unknown` (с возможностью
  повторной обработки).
- Классифицируются только `is_match=1`. В `state` передаются `source`, `author`,
  `title`, `text` (фрагмент ±500 знаков вокруг первого совпадения, не более
  `SENTIMENT_MAX_CHARS`), `target: "АВО"`.
- Правила: `is_relevant < SENTIMENT_MIN_RELEVANCE` → `unknown`; иначе `negative`
  при `p_negative ≥ SENTIMENT_NEG_THRESHOLD`, `positive` при
  `p_positive ≥ SENTIMENT_POS_THRESHOLD`, иначе `neutral`; если максимальная
  вероятность ниже `SENTIMENT_REVIEW_ZONE` — `neutral` + `needs_review=1`.
- Результаты пишутся во все копии поста, кроме строк с ручной меткой
  (`sentiment_source='manual'`). Ручная метка не перезаписывается моделью.
- Предохранитель: после `SENTIMENT_BREAKER_FAILS` ошибок подряд провайдер
  ставится на паузу на `SENTIMENT_BREAKER_PAUSE_SEC`, затем пробуется снова.
- Классификация не блокирует сбор, уведомления и запись лога: ошибки/таймауты
  не ломают конвейер.

### Режимы отображения

- `shadow` (по умолчанию): результаты классификации сохраняются (вероятности,
  стоимость, сырой ответ), но тональные колонки скрыты в журнале/сводке/экспорте
  и не влияют на выводы; в карточке — пометка о теневом режиме.
- `active`: тональность отображается в журнале, карточке, сводке, CSV/XLSX и
  `bot.report`.
- `off` или `SENTIMENT_ENABLED=false`: слой выключен.

### Личные настройки тональности в веб-кабинете

В `/settings` у каждого пользователя есть блок «Тональность»:

- включить/выключить тональность для своих упоминаний;
- режим `off` / `shadow` / `active`;
- **модель/провайдер**: `finrubert`, `rule`, `jev`, `llm`, `manual`, `none`
  (для недоступных показывается причина: нет ключа/библиотек);
- резервная цепочка (например, `finrubert,rule,manual`);
- пороги `MIN_RELEVANCE`, `NEG_THRESHOLD`, `POS_THRESHOLD`, `REVIEW_ZONE`,
  `MAX_CHARS`, параметры предохранителя;
- флажок «переклассифицировать мои упоминания при изменении модели или порогов»:
  автоматические метки пользователя сбрасываются и пересчитываются фоновой
  задачей (ручные метки не затрагиваются);
- кнопка «Сбросить к значениям `.env`».

В блоке «Параметры моделей» все параметры каждой модели выведены
текстовыми полями и могут быть переопределены лично:

- **FinRuBERT:** `HF_MODEL`, `HF_CACHE_DIR`, `HF_DEVICE`, `HF_MAX_LENGTH`,
  `HF_TIMEOUT_SEC`, `HF_LOCAL_FILES_ONLY`, `HF_TOKEN`;
- **Jev:** `JEV_BASE_URL`, `JEV_API_KEY`, `JEV_MODEL`, `JEV_TIMEOUT_SEC`,
  `JEV_MAX_RETRIES`;
- **LLM:** `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_TEMPERATURE`,
  `LLM_TIMEOUT_SEC`, `LLM_MAX_RETRIES`;
- **Rule:** `RULE_POSITIVE_WORDS`, `RULE_NEGATIVE_WORDS` (регулярные выражения);
- **Manual / none:** параметров модели нет.

Значения `.env` — значения по умолчанию. При личном переопределении API-ключи
и `HF_TOKEN` сохраняются в `user_settings` в открытом виде, поэтому используйте
кабинет только в доверенной среде (и HTTPS во внешнем контуре). Классификация
выполняется **для каждой копии пользователя отдельно** — у двух пользователей
один и тот же пост может иметь разных провайдеров, разные параметры моделей и
разные метки. В журнале/сводке/экспорте для вошедшего пользователя
предпочитается его копия поста; если её нет — показывается общая (самая
ранняя). В Telegram-уведомления тональность не добавляется.
Файл-лог `mentions.jsonl`/CSV общий и дедуплицируется по `source_id + uid`,
поэтому в нём остаётся метка того, кто классифицировал пост первым;
персональные различия меток видны в БД и веб-кабинете (и в `/export` Telegram).

### Быстрый запуск локальной FinRuBERT

```bash
pip install -r requirements-ml.txt
```

```env
SENTIMENT_ENABLED=true
SENTIMENT_PROVIDER=finrubert
SENTIMENT_FALLBACK_CHAIN=finrubert,rule,manual
HF_LOCAL_FILES_ONLY=false     # первый запуск скачает модель
```

Первый классификационный запрос загрузит модель в `data/huggingface`
(нужен интернет; ~230 МБ). После загрузки можно поставить
`HF_LOCAL_FILES_ONLY=true`. Переклассификация истории:

```bash
python -m bot.sentiment --reclassify --since all --provider finrubert --force
```

В Docker: `INSTALL_ML=true` в `.env` и `docker compose up -d --build` — в образ
будут установлены `torch`/`transformers`; модель скачается в том `data` при
первом использовании.

### CLI

```bash
# переклассифицировать за период (идемпотентно по uid, provider, model, prompt_version)
# без --provider: у каждого пользователя применяются его личные настройки
python -m bot.sentiment --reclassify --since 30d
# --provider перекрывает модель/провайдера для всех обрабатываемых копий
python -m bot.sentiment --reclassify --since 30d --provider llm
python -m bot.sentiment --reclassify --since 7d --provider jev --force --limit 100

# оценка на размеченной выборке (CSV с колонками uid;label или JSONL)
python -m bot.sentiment --evaluate labels.csv --json-output metrics.json
```

`--evaluate` считает accuracy, macro F1, precision/recall/F1 по классам и
матрицу ошибок. Для включения `active` нужно разметить 100–200 реальных
упоминаний (positive / neutral / negative / нерелевантно), прогнать в `shadow`
и проверить метрики (целевой ориентир — F1 по негативу ≥ 0,75 и полнота по
негативу ≥ 0,8). До прохождения валидации режим `active` не включать; решение
фиксируется здесь и в истории изменений (по умолчанию — `shadow`).

**Ограничения:** качество Jev/LLM на русских коротких упоминаниях не
гарантировано; модель оценивает упоминание АВО, а не статью целиком; ручные
метки в веб-кабинете в файл-лог задним числом не попадают (лог append-only);
стоимость зависит от провайдера (Jev — за входные токены, LLM — по тарифу
провайдера).

## База данных

**SQLite** — файл `data/bot.sqlite3` (в Docker `/app/data/bot.sqlite3`).
Один процесс-сборщик и один бот (если включён) на токен; веб читает ту же базу.
Причины выбора: нет отдельного сервера/паролей, простая резервная копия, низкая
интенсивность записи. Для нескольких экземпляров/больших объёмов схема
переносима на PostgreSQL; DSN с паролем тогда ляжет в `.env`.

Таблицы:

| Таблица | Что хранит |
|---|---|
| `users` | `user_id`, имя, username, даты, `paused`, `defaults_seeded`, `bot_started` (у веб-пользователей `user_id` отрицательный, `bot_started=0`) |
| `web_users` | веб-аккаунты: `login`, `password_hash`, `user_id`, `role`, `source` (`env`/`registration`), `created_at`, `active` |
| `user_settings` | личные переопределения настроек (JSON-значения): провайдер/режим/пороги тональности |
| `user_keywords` | личные слова: фраза, нормализованный вид, вид (keyword/exclusion/regex), активность |
| `user_sources` | личные источники: `source_id`, тип, параметры, селекторы forum, интервал |
| `posts` | материалы пользователей: `user_id`, источник, `uid`, заголовок, текст, `author`, `search_text`, ссылка, даты, `matched`, `is_match`, `notified`; поля тональности и ручные отметки |
| `seen_titles` | отпечатки заголовков (дедупликация в рамках пользователя) |
| `state` | служебные значения (базовый опрос источников) |
| `source_stats` | статистика источников, ключ `user_id:source_id` |

Аддитивные миграции выполняются автоматически при открытии базы: добавляются
`author`, поля тональности (`sentiment`, вероятности, `sentiment_source`,
`provider`, `model`, `prompt_version`, `raw`, `cost_rub`, `at`,
`needs_review`), `processed`/`important`, `users.bot_started`, селекторы
`user_sources`; старая глобальная схема (подписки/глобальные слова) переносится
в персональную. Индексы: `(user_id, published_at)`,
`(user_id, is_match, published_at)`, `(user_id, source_id, author)`,
`(user_id, sentiment)`, очередь уведомлений.

Резервная копия:

```bash
# при остановленных сервисах
cp data/bot.sqlite3 data/backup-$(date +%F).sqlite3
cp -r data/mentions* config data/backup-$(date +%F)/ 2>/dev/null || true
```

Или через SQLite backup API; для Docker — остановить сервисы и скопировать
`./data` и `./config`.

## Конфигурация и секреты

| Файл | Что содержит | В git |
|---|---|---|
| `.env` | **секреты и локальные настройки**: токен, прокси, доступ, пути, веб-пользователи, тональность | нет (`.gitignore`) |
| `.env.example` | шаблон всех переменных | да |
| `config/config.yaml` | параметры мониторинга и источники по умолчанию | да |
| `config/keywords.txt` | стартовые слова для новых пользователей | да |
| `config/sources.example.yaml` | шаблон импорта источников (включая forum/pulse) | да |

Основные переменные `.env`: `TG_BOT_TOKEN`, `ENABLE_TELEGRAM`,
`ALLOWED_USER_IDS`, `TELEGRAM_PROXY`, `DATABASE_PATH`, `TZ`, `LOG_LEVEL`,
`MENTIONS_LOG_PATH`, `MENTIONS_CSV_PATH`, `WEB_ENABLED`, `WEB_HOST`, `WEB_PORT`,
`WEB_SECRET_KEY`, `WEB_USERS`, `WEB_READONLY`, `WEB_REGISTRATION_ENABLED`,
`SENTIMENT_*`, `JEV_*`, `LLM_*`.
Полный список — в [.env.example](.env.example). У SQLite нет логина и пароля;
секреты бота/провайдеров и пароли веб-кабинета (в виде хешей) — только в `.env`.

## Telegram: каналы, чаты, топики и прокси

### Публичные каналы (`telegram_web`)

Скачивается `https://t.me/s/<канал>` — HTML-превью, без прав администратора.
Отдаются последние ~20 постов; интервал опроса 3–10 минут. Автор — название
канала.

### Чаты, супергруппы, форумы (`telegram`)

Бот получает сообщения как апдейты Bot API. Добавьте его в чат; для чтения всех
сообщений — администратором **или** с отключённым privacy mode. Без этого бот
видит только команды и обращения. Статус проверяется при старте (предупреждения
в логе). История не читается; userbot-аккаунты и обход правил Telegram не
используются. Для форумов сообщения различаются по ветке: в `source_title`
попадает `«Чат · ветка #N»`.

### Прокси

Bot API — HTTPS к `api.telegram.org`; MTProto-прокси (TgWsProxy на 1443) не
подходит. Поддерживаются `http://`, `https://`, `socks4://`, `socks5://`:

```env
TELEGRAM_PROXY=socks5://127.0.0.1:1080
# в Docker: socks5://host.docker.internal:1080
```

Один экземпляр бота на токен — иначе Telegram вернёт `409 Conflict`. При
`ENABLE_TELEGRAM=false` ограничение не действует.

## Развёртывание и эксплуатация

- **Docker Compose:** `collector`, `web`, `bot` (профиль `telegram`).
  `restart: unless-stopped`; healthcheck у `collector` (heartbeat) и `web`
  (`/healthz`); ротация json-file 10 МБ × 3; `TZ` берётся из `.env`
  (`${TZ:-Europe/Moscow}`), в БД и файл-логе — UTC, отображение — местное.
- **Тома:** `./config` (правки config.yaml), `./data` (SQLite, mentions-файлы,
  heartbeat). Каталог `data` должен быть доступен uid 10001 (Linux). В образ
  добавлен российский доверенный корневой сертификат для Пульса; в обычном
  Linux-запуске его нужно установить в систему (см. `config/certs/`).
- **Прокси в Docker:** `TELEGRAM_PROXY` через `env_file`; `extra_hosts` —
  `host.docker.internal:host-gateway`.
- **Обратный прокси и HTTPS** для веб-кабинета: Caddy/nginx терминируют TLS и
  проксируют на `web:8080`; сам кабинет отдаёт HTTP и ставит `noindex`.
- **Резервные копии:** `data/bot.sqlite3` (при остановленных сервисах или через
  backup API), `data/mentions*`, `config`, `.env`.
- **Ротация и очистка:** посты без совпадений чистятся через
  `dedupe_ttl_days` (120 дней); `is_match=1` хранятся бессрочно. Файл-лог не
  ротируется автоматически.
- **Переменные тональности/веба** меняются через `.env` + рестарт; ключи
  провайдеров необязательны (без них используются `rule`/`manual`/`none`).

## Разработка

```bash
pip install -r requirements-dev.txt
pytest -q                       # 107 тестов
python -m bot.check             # источники по умолчанию и слова из файла
python -m bot.check --user-id 123456789
python -m bot.check --source dzen --full
python -m bot.report --since 30d --group-by source,author
python -m bot.web --hash-password --login admin
```

Структура:

```
bot/
├── __main__.py        python -m bot [collector|bot|full]
├── app.py             aiogram (команды, чаты, уведомления)
├── collector.py       сбор без Telegram
├── config.py          YAML + .env, валидация, SourceConfig
├── keywords.py        морфология, аббревиатуры, regex, лимиты
├── models.py          NewsItem (включая author)
├── monitor.py         опрос источников, очередь уведомлений, синхронизация настроек
├── notifier.py        форматирование уведомлений/сводок/результатов
├── mentions_log.py    JSONL/CSV writer с идемпотентностью
├── report.py          bot.report, CSV/XLSX, агрегаты
├── sentiment.py       провайдеры тональности, правила, предохранитель, CLI
├── storage.py         SQLite, миграции, очередь уведомлений, фильтры/тональность
├── handlers.py        команды, кнопки, FSM, /export, ALLOWED_USER_IDS
├── importer.py        импорт слов/источников (CLI и модуль)
├── check.py           диагностика источников
├── health.py          healthcheck collector/web
├── bootstrap.py       общая инициализация (search_text)
├── timeutil.py        часовые пояса с fallback
├── web/               FastAPI-приложение, шаблоны, статика, фильтры/запросы
└── sources/           rss, telegram_web, telegram_bot, forum, pulse
tests/                 pytest (107)
config/                config.yaml, keywords.txt, sources.example.yaml
.github/workflows/     pytest + сборка Docker-образа
run.sh, run.bat        локальный запуск бота/сборщика
Dockerfile, docker-compose.yml
```

CI (`.github/workflows/ci.yml`) запускает тесты и `docker build`.

## Ограничения

- **Дзен** закрыт для ботов (SSO/капча), мониторится через индекс Google News с
  `site:dzen.ru`: покрытие частичное.
- **Ссылки Google News** ведут на редирект `news.google.com/rss/articles/…`.
- **Telegram-чаты:** только с момента добавления бота; истории нет; приватные
  чаты в режиме без бота не мониторятся.
- **Пульс:** публичный API не документирован и может измениться; полнота не
  гарантируется, скрытые профили недоступны.
- **Веб-форумы:** HTML-парсинг зависит от вёрстки; селекторы нужно обновлять при
  изменениях сайта.
- **Тональность:** требует валидации на размеченной выборке; ручные метки не
  попадают в append-only файл-лог задним числом; провайдеры могут быть
  недоступны — тогда используется `unknown`/очередь на переобработку.
- **Файл-лог** не ротируется; при больших объёмах настройте внешний logrotate.
- **Один бот на токен**; при `ENABLE_TELEGRAM=false` ограничение не действует.

## Лицензия

MIT — см. [LICENSE](LICENSE).
