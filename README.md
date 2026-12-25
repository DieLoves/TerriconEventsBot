# Terricon Events Bot

[![CI](https://github.com/DieLoves/TerriconEventsBot/actions/workflows/ci.yml/badge.svg)](https://github.com/DieLoves/TerriconEventsBot/actions/workflows/ci.yml)

Telegram-бот с афишей мероприятий Terricon Valley: каталог, поиск, подписки, уведомления об изменениях и напоминания.
Интерфейс на русском и казахском.

Независимый неофициальный проект, с командой Terricon Valley не связан. Бот работает на VPS с доступом по списку.

## Что умеет

- **Каталог и архив** с фильтрами по категории, дате, формату и языку; отдельный раздел программ — акселераторы,
  инкубаторы, курсы.
- **Поиск** по названию, описанию и спикеру с учётом русских словоформ.
- **Подписки** на категории или на всё. Новые события приходят дайджестом, ночные — утром одним сообщением.
- **«Было → стало»**: если событие перенесли, в уведомлении видно `📅 09.11 13:00 → 12.11 15:00`.
- **«Пойду»**: свой список событий, напоминания за сутки и за час, сообщения о переносе и отмене.
- **Обратная связь** с ответами через бота, рассылки и диагностика для администратора.

## Как устроен

```mermaid
flowchart LR
    site[API Terricon Valley] -->|раз в 2 часа| sync[Синхронизация]
    sync -->|события и изменения| db[(PostgreSQL)]
    db <-->|категории, перевод| ai[Классификация]
    ai <--> groq[Groq API]
    db -->|изменения, отметки| outbox[Дайджесты и напоминания]
    outbox -->|очередь с повторами| tg[Telegram]
    tg <-->|кнопки и сообщения| ui[Экраны бота]
    ui <--> db
```

Всё, кроме базы, работает в одном процессе. Очереди и состояния лежат в PostgreSQL, поэтому после перезапуска бот
продолжает с того же места.

| Каталог в `src/terricon_events_bot/` | Что внутри |
|---|---|
| `domain/` | правила без ввода-вывода: фильтры, виды событий, сравнение изменений |
| `application/` | сценарии: синхронизация, классификация, уведомления, поиск, обратная связь |
| `infrastructure/` | модели базы, клиент API, Groq и учёт квот |
| `telegram/` | экраны, кнопки, обработка ошибок |

## Решения, которые стоит посмотреть

- **Уведомление не теряется и не повторяется при перезапуске.** Сообщения ставятся в очередь в PostgreSQL (outbox) и
  отправляются по частям с подтверждением каждой. Дайджест собирается в момент отправки, поэтому не рассказывает об уже
  отменённом. Код: [`application/notifications/`](src/terricon_events_bot/application/notifications/).
- **Сбой сайта не превращается в рассылку об отменах.** Неполный ответ не засчитывается, событие скрывается после двух
  пропусков подряд, а массовое пропадание ждёт подтверждения администратора.
  Код: [`application/sync/missing.py`](src/terricon_events_bot/application/sync/missing.py).
- **Напоминание не планируется заранее.** Оно создаётся, когда подошёл срок, и перепроверяется перед отправкой. Поэтому при
  переносе события или снятой отметке нечего отменять. Код:
  [`reminders.py`](src/terricon_events_bot/application/notifications/reminders.py).
- **Языковая модель может быть недоступна.** Квоты бесплатного тарифа резервируются в базе до вызова, ответ проверяется по
  строгой схеме, а без ответа событие через сутки получает категорию «Другое».
  Код: [`ai_quota.py`](src/terricon_events_bot/infrastructure/ai_quota.py).
- **Проверка здоровья не запускает Python.** Бот обновляет файл после успешной записи в базу, контейнер смотрит на его
  возраст. До этого проверка загружала приложение целиком, и контейнер постоянно тратил около 15% ядра; теперь около 2,5%.

Что бот должен делать — в [спецификации](docs/specs/terricon-events-bot.md). Как шла работа над версией 2.0: аудит,
ошибки, решения по этапам — в [плане](docs/plans/v2.md).

## Технологии

Python 3.13, aiogram 3, PostgreSQL 17, SQLAlchemy 2 (async), Alembic, APScheduler, httpx, Groq SDK, Docker Compose.
Качество: Ruff, mypy в строгом режиме, больше 600 тестов, часть из них — на настоящей PostgreSQL. Всё это и сборка образа
проверяются в GitHub Actions.

## Запуск

Нужны Docker с Compose, токен бота от [@BotFather](https://t.me/BotFather) и ключ [Groq](https://console.groq.com/keys).

```bash
cp .env.example .env   # заполнить, см. ниже
docker compose build
docker compose run --rm migrate
docker compose run --rm --no-deps app terricon-preflight
docker compose up -d app
```

В `.env` обязательно указать `BASE_URL`, `TELEGRAM_BOT_TOKEN`, `GROQ_API_KEY` и свой Telegram ID в `ADMIN_TELEGRAM_IDS`,
`ADMIN_CHAT_ID` и `ALLOWED_TELEGRAM_IDS`. Остальные значения подходят для первого запуска, `DATABASE_URL` внутри Compose
подставляется сам. `terricon-preflight` назовёт неверные поля, не печатая их значений.

`docker compose down` останавливает бота с сохранением данных, `docker compose down -v` удаляет базу. Копии, обновление и
откат описаны в [руководстве по эксплуатации](docs/operations/deployment.md).

## Разработка

Нужен [uv](https://docs.astral.sh/uv/), он сам поставит Python и зависимости.

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest
```

Без `TEST_DATABASE_URL` интеграционные тесты пропускаются. Чтобы запустить все, нужна **отдельная** база: тесты удаляют в
ней все таблицы.

```bash
docker run --rm -d --name terricon-test-db --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 postgres:17-alpine
TEST_DATABASE_URL=postgresql+asyncpg://postgres:test@127.0.0.1:55432/postgres uv run pytest
docker stop terricon-test-db
```

`uv run terricon-api-smoke` проверяет, что публичный API сайта отвечает в ожидаемом виде. Базу и Telegram он не трогает.
