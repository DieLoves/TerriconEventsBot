<!-- handoff-v2
{
  "body_sha256": "2a7ebcfddf75dd2887b12cb0a1b8427420b80616f24e5434857b39fdfcbb4afb",
  "saved_at": "2026-12-24T16:55:00Z",
  "snapshot": {
    "files": {
      "docs/operations/deployment.md": {
        "kind": "file",
        "sha256": "f4542c77fcc6e9c9e38583138717eb65932c0656d7fc2fdab45aefaf8387681f"
      },
      "docs/plans/v2-stage-3.md": {
        "kind": "file",
        "sha256": "55ecb366dba2d42883bae88f1e45ca52cfc41f3098448809a9000c9e52bd0a4a"
      },
      "docs/plans/v2.md": {
        "kind": "file",
        "sha256": "f66c49ca879e3265c4347feb10f34d898dabe245bb62af7e09281c110f69a6d8"
      },
      "docs/specs/v2.md": {
        "kind": "file",
        "sha256": "8184ce598937ab3028a8791862ac298b7d0ce0bb349a2aa0d34cc8b7db770c41"
      },
      "src/terricon_events_bot/application/catalog.py": {
        "kind": "file",
        "sha256": "76a83d0632fadc893811fa61372a40bf6fbd545d1fa933e05a1b9719b47c0706"
      },
      "src/terricon_events_bot/application/notifications/assembly.py": {
        "kind": "file",
        "sha256": "b96be962fb262aae650f2735ef756a50d87c7f961e66ef82b7757cba37e3a910"
      },
      "src/terricon_events_bot/application/notifications/audience.py": {
        "kind": "file",
        "sha256": "7995e3eee4c9ee58a5b3988ff14fee2c33e9734cfe0fb9a75baca0cdf0e7c5fb"
      },
      "src/terricon_events_bot/application/notifications/digest.py": {
        "kind": "file",
        "sha256": "908c28e7f84eaa66aaea6950c3cff8451350809cd6fab0e575fc76f0599b3627"
      },
      "src/terricon_events_bot/application/notifications/payload.py": {
        "kind": "file",
        "sha256": "37cbe8603eac53000ed5fad111a786819b97cf6d30ba988509049a33e08f436c"
      },
      "src/terricon_events_bot/application/notifications/worker.py": {
        "kind": "file",
        "sha256": "bb2f52be2bfad34df62a66b476cf4fa7c5c01996ef237d1b76c1853203cd7e96"
      },
      "src/terricon_events_bot/application/operations.py": {
        "kind": "file",
        "sha256": "92b845dec9402c77b102c75ae6d1f5c70ad831d1a93137b5f8f522f751a1be2a"
      },
      "src/terricon_events_bot/telegram/router.py": {
        "kind": "file",
        "sha256": "a6732dea9ef9c20a3158d780368901b345427c203f622f49d4def9ff9270a6e9"
      },
      "src/terricon_events_bot/telegram/views/__init__.py": {
        "kind": "file",
        "sha256": "aae289619fcaa85807567a3a50f5a3037e40241374b7df09d3b76f167e968ca3"
      }
    },
    "repository": {
      "branch": "v2/stage-4-features",
      "dirty": false,
      "head": "9115c060ca59f940968ddde8351ae007e03b72bb",
      "kind": "git",
      "status_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    }
  },
  "status_paths": [],
  "version": 2
}
-->

# Handoff

## Objective

Terricon Events Bot 2.0 («ремастер»). Этапы 0–3 закончены и работают в production. Следующая сессия начинает
**этап 4: новые функции** — «было → стало» в уведомлениях, «Пойду» с напоминаниями, поиск, мелочи интерфейса.
Пользователь прямо сказал начать в новой сессии.

План и состав этапов: `docs/plans/v2.md`. Требования этапа 4: `docs/specs/v2.md`, раздел 7.

## Current state

- Production: код `69e979c` (`main`), схема `0018_hidden_at`, выкачен 2026-12-24 в 20:53 по времени VPS. Перезапуск
  занял меньше минуты.
- Ветка `v2/stage-4-features` создана от `main`; в ней один коммит документации. Код этапа 4 не начат, ветка не отправлена
  на GitHub.
- Приёмка этапов 2 и 3 в Telegram пользователем не подтверждена: список экранов выдан, ответа о результате не было.
- Незавершённых фоновых процессов и временных контейнеров этой работы нет.

## Completed

- Этап 0: спецификация и план. Этап 1, PR #1: эксплуатация, CI. Этап 2, PR #2: баги B1–B14 и E5.
- Этап 3, PR #3: разделение модулей и четыре хвоста этапа 2. Структура, коммиты и чем проверено —
  `docs/plans/v2-stage-3.md`.

## Key decisions

**Решения пользователя**
- Цель: бот для себя и знакомых плюс портфолио. Публичный запуск отложен.
- После каждого этапа показать результат и ждать «дальше». Push, слияние и выкатка — по отдельному разрешению.
- Способ работы выбирает агент: сам, субагенты или Codex.

**Решения агента, которые легко нарушить на этапе 4**
- Дайджест собирается перед первой отправкой и потом не меняется. Повтор продолжает по количеству
  `telegram_message_ids`. Формат `payload` должен читать записи, поставленные в очередь прежней версией.
- Доставка ждёт, пока у события есть нематериализованное изменение или более раннее сообщение о нём ещё в пути
  (`notifications/conditions.py`). На этом держатся порядок и отсутствие потерь.
- Данные события, его тексты и признак ожидания читаются одним SQL-запросом (`assembly.py`, `_batch_rows`).
- Порядок блокировок: `events` → `event_classifications`, внутри таблицы по возрастанию `id`; синхронизация и
  `reclassify` берут `FOR NO KEY UPDATE`. Держит `tests/integration/test_lock_order.py`.
- Два непредвиденных сбоя отправки подряд — `failed`; для отчёта о рассылке то же, счётчик в памяти `BroadcastWorker`.
- В лог плановых задач и обработчика ошибок не пишется текст исключений: `failure_details` в `telegram/errors.py`.
- Режимы ввода хранятся в `fsm_states` (`feedback`, `admin_reply`, `broadcast_draft`, `catalog`);
  `admin_reply` и `broadcast_draft` привязаны к чату. Поиску понадобится свой `scope`.

## Rejected approaches

- Репозитории поверх SQLAlchemy, Redis, отдельный worker, переписывание с нуля: лишнее для этого масштаба.
- Напоминания через outbox с пустым `delivery_ids`: `payload_chunks` в `notifications/payload.py` это запрещает, нужен
  отдельный тип содержимого.
- Напоминание за час должно приходить и в тихие часы, а `DeliveryWorker._claim` сейчас не берёт в это время ничего:
  понадобится исключение по типу содержимого.
- Настройка PostgreSQL ради скорости тестов ничего не дала: предел — процессор VPS.

## Relevant files

- `src/terricon_events_bot/application/notifications/digest.py` — `DigestEntry.changes` уже несёт сведённые
  `{поле: {old, new}}`, но не показывается: это основа «было → стало».
- `application/notifications/audience.py` — получатели изменения; сюда добавятся отметившиеся «Пойду».
- `application/notifications/worker.py`, `payload.py`, `outbox.py`, `assembly.py` — путь напоминаний.
- `telegram/views/` — `TelegramViews` собран из классов экранов; новый раздел — новый класс.
- `telegram/router.py`, `application/catalog.py` — поиск, «Мои события», пустой каталог.
- `application/operations.py` (`SCHEMA_REVISION`) — менять с каждой миграцией, вместе с `scripts/restore-smoke.sh`,
  `docs/operations/deployment.md` и тестами, где ревизия названа.
- `docs/operations/deployment.md` — порядок выкатки. На этапе 4 будут миграции: бот останавливается до копии базы.

## Repository state

- Ветка `v2/stage-4-features`, HEAD `9115c06`, поверх `69e979c`. До сохранения handoff дерево чистое; изменения
  `docs/handoffs/` не закоммичены, их удобно включить в первый коммит этапа 4.
- `main` совпадает с `origin/main`. Ветки этапов 0–3 слиты, не удалены.
- Репозиторий публичный: в документы не писать личных данных и секретов.

## Validation

| Проверка | Итог | Когда и на чём |
|---|---|---|
| CI на GitHub: `checks`, `image` | PASSED | 2026-12-24, PR #3, `fa0524c`; дерево слияния совпадает |
| 565 тестов одной командой с `CI=true`, ruff, mypy | PASSED | 2026-12-24, локально на коде этапа 3 |
| Старая и новая синхронизация на 351 случайном цикле | PASSED | 2026-12-24, таблицы и порядок SQL совпали |
| Копия `backups/pre-stage3/` и её восстановление | PASSED | 2026-12-24, перед выкаткой |
| `terricon-preflight`, `terricon-healthcheck` | PASSED | 2026-12-24, production |
| `terricon-api-smoke` | UNKNOWN | видны последние 4 endpoint из 8, все `ok`; код выхода не сохранён |
| Первая синхронизация | PASSED | 612 записей, 0 изменений |
| Предупреждения и ошибки в логе | PASSED | 0 примерно за час после выкатки, контейнер `healthy` |
| Приёмка этапов 2 и 3 в Telegram | NOT RUN | смотрит пользователь |
| Независимое ревью этапа 3 | NOT RUN | — |

## Known issues / blockers

- **Открытый вопрос пользователю:** где хранить вторую копию базы вне VPS. Предложено ежедневно забирать её на
  Windows-компьютер, ответа нет. Ошибки ночной копии видны только в `backups/daily/backup.log`.
- Обычное сообщение в группе регистрирует автора как пользователя с подпиской на всё. Безвредно из-за allowlist,
  исправить до публичного запуска.
- Возможная взаимная блокировка `BroadcastWorker._block` с уведомлениями и бесконечные попытки отчёта админу, который
  заблокировал бота: описаны в `docs/plans/v2-stage-3.md`, были и раньше.
- Откат этапа 3 — образ `terricon-events-bot-app:pre-stage3`, база не меняется. Откат этапа 2 — образ `pre-stage2` и
  дамп `backups/pre-stage2/`. Не удалять до приёмки.
- Новые казахские строки требуют проверки носителем языка.
- VPS: 2 vCPU, ~4 ГБ, диск занят на 89% (свободно 10 ГБ). Чужие контейнеры не трогать.

## Remaining work

1. Получить от пользователя итог приёмки этапов 2 и 3; найденное исправить до функций.
2. Этап 4: «было → стало», «Пойду» с напоминаниями, поиск, мелочи интерфейса.
3. Этап 5: README для портфолио, ревью, версия 2.0.0.

**Как запускать полный набор.** Одноразовый `postgres:17-alpine` с tmpfs, порт только на `127.0.0.1`, адрес в
`TEST_DATABASE_URL` (`postgresql+asyncpg://…`). Фикстура делает `downgrade base`, то есть удаляет таблицы: боевую базу не
указывать. Быстрее всего (около 70 с) — юнит-тесты и две части интеграционных параллельно, у каждой части своя база;
больше частей не ускоряет. Перед push один раз запустить всё одной командой `pytest` с `CI=true`.

**Перед сборкой боевого образа** пометить текущий отдельным тегом: `docker compose build` снимает тег со старого.

## Next recommended step

Спросить пользователя об итоге приёмки этапов 2 и 3 и, если замечаний нет, написать `docs/plans/v2-stage-4.md` в ветке
`v2/stage-4-features`: задачи по разделу 7 спецификации, схема таблицы отметок, тип содержимого напоминаний в outbox,
порядок миграций, первой — «было → стало» (миграция ей не нужна).
Критерий: план закоммичен, у каждого требования раздела 7 есть задача и тест.
