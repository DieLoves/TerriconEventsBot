# Эксплуатация и ручной rollout

Команды выполняются на VPS из корня репозитория. В `.env` должны находиться production-значения;
файл не копируется в Git и не выводится в логи. PostgreSQL volume нельзя удалять командой
`docker compose down -v`.

## Ежедневный backup

На боевом VPS копии создаются автоматически: cron пользователя `dev`, ежедневно в 02:15 по времени
сервера (`Asia/Almaty`), каталог `backups/daily` в корне репозитория (не попадает в Git), вывод — в
`backups/daily/backup.log`. Проверить: `crontab -l` и `ls -l backups/daily`. Вторая копия вне VPS пока
не настроена.

Host-скрипт запускает `pg_dump` внутри PostgreSQL-контейнера, атомарно сохраняет custom-format
архив вне database volume и оставляет семь последних архивов:

```bash
BACKUP_DIR=/var/backups/terricon-events-bot ./scripts/backup.sh
```

Каталог должен быть доступен только системному пользователю приложения. Скрипт выставляет режим
`0700` для каталога и `0600` для нового архива. Архивы называются
`terricon-YYYYMMDDTHHMMSSNNNNNNNNNZ-PID.dump`.

Пример для другой установки, ежедневно в 02:15 по времени сервера:

```cron
15 2 * * * cd /opt/terricon-events-bot && BACKUP_DIR=/var/backups/terricon-events-bot ./scripts/backup.sh >>/var/log/terricon-backup.log 2>&1
```

Пользователь cron должен иметь доступ к Docker daemon. После изменения cron нужно вручную
запустить команду один раз и убедиться, что создан непустой архив.

## Проверка восстановления

Проверка поднимает изолированный временный PostgreSQL 17 на `tmpfs`, восстанавливает архив,
проверяет точный Alembic revision `0018_hidden_at` и наличие не менее 26 публичных
таблиц, затем всегда удаляет контейнер. Production database и её volume не изменяются.

Последний архив из `BACKUP_DIR`:

```bash
BACKUP_DIR=/var/backups/terricon-events-bot ./scripts/restore-smoke.sh
```

Конкретный архив:

```bash
./scripts/restore-smoke.sh /var/backups/terricon-events-bot/terricon-20260919T021500Z-1234.dump
```

Свежий backup считается проверенным только после строки `Restore smoke OK`. Проверку восстановления
нужно выполнять после настройки backup, затем регулярно и перед production rollout.

## Ручной rollout

1. Создать backup текущей базы и проверить его восстановление:

   ```bash
   export BACKUP_DIR=/var/backups/terricon-events-bot
   backup_path="$(./scripts/backup.sh)"
   ./scripts/restore-smoke.sh "$backup_path"
   ```

2. Получить утверждённую версию без переписывания истории:

   ```bash
   git fetch origin
   git switch main
   git pull --ff-only origin main
   git rev-parse HEAD
   ```

3. Собрать новый образ, не останавливая текущий контейнер:

   ```bash
   docker compose build
   ```

4. Применить миграции отдельной одноразовой командой:

   ```bash
   docker compose run --rm migrate
   ```

5. Пересоздать приложение и проверить состояние:

   ```bash
   docker compose up -d --wait app
   docker compose ps
   docker compose exec -T app terricon-healthcheck
   ```

   `terricon-healthcheck` должен вывести `database`, `schema` и `heartbeat` со значением `true`.
   Запускать его нужно после `--wait`: в БД может ещё лежать свежий heartbeat прежнего контейнера.
   Сам контейнер проверяется проще: файл `HEARTBEAT_FILE` должен быть не старше 90 секунд, а бот
   обновляет его только после записи heartbeat в БД. `unhealthy` появляется после трёх неудачных
   проверок подряд, то есть до трёх минут после последней записи.

6. Выполнить smoke-проверки без платных автоматических запросов:

   ```bash
   docker compose run --rm --no-deps app terricon-api-smoke
   docker compose logs --since=10m app
   ```

   В Telegram вручную проверить `/start`, каталог, `/admin` и `/status`. Реальные Groq-вызовы и
   массовые рассылки не используются как автоматический smoke.

## Переход существующей установки на Groq

Сверить `.env` с новым `.env.example`: обязательный `GROQ_API_KEY`, модель
`GROQ_MODEL=openai/gpt-oss-120b`, остальные AI-настройки также имеют префикс `GROQ_`.
Значения старых `OPENAI_*` больше не используются. Ключи между провайдерами несовместимы.
На Free цены токенов нулевые; при платном тарифе задать реальные цены для учёта бюджета.

Для SDK (этап9) миграция не требовалась: ledger/enum сохраняют прежние SQL-имена.
Этап10 добавляет `0011_groq_shared_quota` с двумя таблицами общих квот. Перед новым
preflight выполнить upgrade head; очистка таблиц/volume не нужна. Сверить новые
`GROQ_RPM/RPD/TPM/TPD` и общий `GROQ_QUOTA_SCOPE` с `.env.example`; значения должны
оставлять запас относительно реальных organization limits. Usage неизвестного
вызова сохраняет полный token reserve до истечения окна. Сброс quota-таблиц или
смена scope при рестарте обходят ограничения и для штатной эксплуатации не нужны.
Использовать обычный порядок
backup/build/migrate/preflight; сам production restart выполняется отдельно.
Проверки: [этап9 smoke](groq-smoke-2026-10-21.md),
[этап10 и общие квоты](groq-stage10-2026-10-21.md).

## Гибридный источник (2026-10-26)

Миграция `0012_hybrid_source` добавляет источник цикла, вид события, подписку на
программы и ключи endpoint `stage`/`legacy`. Перед её применением backup проверяется
ещё по прежней ревизии:

```bash
EXPECTED_SCHEMA_REVISION=0011_groq_shared_quota ./scripts/restore-smoke.sh "$backup_path"
```

Новые настройки необязательны: `STAGE_URL` по умолчанию — соседний с `BASE_URL`
`…/eventsByStage`, `SOURCE_FALLBACK_ALERT_HOURS=24`. `terricon-api-smoke` проверяет
8 endpoint (6 `getAllEvents` + 2 `eventsByStage`). Первый цикл после выкатки добавляет
записи `eventsByStage` (~81) без уведомлений о прошедших; в `/status` строка
«Источник: eventsByStage (основной)».

## Проверка здоровья и логи (этап 1 версии 2.0)

В `compose.yaml` изменён healthcheck сервиса `db`, поэтому первая выкатка пересоздаст контейнер
PostgreSQL. Данные остаются в volume, но бот на это время теряет соединение: перед шагом 4 его нужно
остановить командой `docker compose stop app`.

`apscheduler` и `httpx` пишут в лог только предупреждения и ошибки. Каждая
синхронизация, в том числе неудачная, оставляет одну строку `Sync finished` с источником и статусом,
успешная — ещё и с числом изменений:

```bash
docker compose logs --since=24h app | grep "Sync finished"
```

## Beta и public mode

Закрытая beta работает с `ACCESS_MODE=allowlist`. Перед public mode KZ-файл должен не содержать
`TODO`; автоматический readiness-gate проверяется без изменения сохранённого `.env`:

```bash
docker compose run --rm --no-deps -e ACCESS_MODE=public app terricon-preflight
```

Только после успешного preflight изменить в `.env` одну настройку на `ACCESS_MODE=public` и
пересоздать app через `docker compose up -d app`. Изменение кода или удаление database volume для
перехода в public mode не требуется.

## Подписка по умолчанию (2026-10-29)

Миграция `0013_default_subscriptions` только с данными: каждому пользователю без
подписки ставит «Все новые мероприятия». Backup перед ней проверяется по прежней ревизии:

```bash
EXPECTED_SCHEMA_REVISION=0012_hybrid_source ./scripts/restore-smoke.sh "$backup_path"
```

Downgrade ничего не делает — подписки по умолчанию неотличимы от выбранных вручную.

## Защита от неполного ответа сайта (этап 2 версии 2.0)

Миграция `0014_mass_missing` добавляет в `sync_state` списки `suspected_missing_ids` и
`confirmed_missing_ids`. Backup перед ней проверяется по прежней ревизии:

```bash
EXPECTED_SCHEMA_REVISION=0013_default_subscriptions ./scripts/restore-smoke.sh "$backup_path"
```

Миграция `0015_active_batch_key` оставляет `batch_key` уникальным только среди неотправленных
пакетов (`pending`, `retry_wait`, `processing`). Backup перед ней проверяется по ревизии
`0014_mass_missing`:

```bash
EXPECTED_SCHEMA_REVISION=0014_mass_missing ./scripts/restore-smoke.sh "$backup_path"
```

Её downgrade дописывает номер строки к повторяющимся ключам старых пакетов и ничего не удаляет.

Миграция `0016_skipped_delivery` добавляет статус `skipped` для уведомлений, которые устарели до
отправки. Backup перед ней проверяется по ревизии `0015_active_batch_key`:

```bash
EXPECTED_SCHEMA_REVISION=0015_active_batch_key ./scripts/restore-smoke.sh "$backup_path"
```

Она фиксирует предыдущие миграции того же запуска отдельной транзакцией: при сбое после неё база
остаётся на последней выполненной ревизии, повторный `upgrade head` продолжит с этого места.
Уведомления, собранные прежней версией, отправляются без изменений. Прежняя версия не умеет
отправлять пакеты, созданные новой, поэтому откат — восстановление дампа. Downgrade превращает
`skipped` в `sent`, чтобы прежняя версия не отправила их и не посчитала ошибкой.

Миграция `0017_broadcast_locale` добавляет в `broadcast_deliveries` язык получателя. Backup перед
ней проверяется по ревизии `0016_skipped_delivery`:

```bash
EXPECTED_SCHEMA_REVISION=0016_skipped_delivery ./scripts/restore-smoke.sh "$backup_path"
```

Язык записывается при первой попытке доставки. У доставок, начатых прежней версией, он пуст и
берётся из профиля при следующей попытке. Downgrade удаляет только эту колонку.

Миграция `0018_hidden_at` добавляет в `events` время скрытия. Backup перед ней проверяется по
ревизии `0017_broadcast_locale`:

```bash
EXPECTED_SCHEMA_REVISION=0017_broadcast_locale ./scripts/restore-smoke.sh "$backup_path"
```

Уже скрытые события получают время последней записи об отмене, а без неё — время последнего
изменения строки. Скрытое до своего начала считается отменённым и пропадает из архива. Downgrade
удаляет только эту колонку.

Синхронизация по умолчанию идёт раз в 2 часа, но значение из боевого `.env` важнее значения по
умолчанию. При выкатке, после миграции и до пересоздания приложения (шаг 5), изменить в `.env`
строку на `SYNC_INTERVAL_HOURS=2`. С версией без этой защиты интервал не уменьшать: после
неполного ответа она скрывает события и рассылает отмены, и при 2 часах это случится втрое быстрее.

Если из полного ответа `eventsByStage` разом пропало не меньше 5 и больше 10% доступных событий, бот
ничего не скрывает и один раз присылает предупреждение `source_mass_missing` с их числом:

- сбой сайта: делать ничего не нужно, предупреждение закроет первый обычный полный цикл;
- события действительно удалены: проверить сайт и отправить боту команду из предупреждения,
  `/confirm_missing N`, где `N` — число событий. Если с тех пор набор изменился или число не указано,
  бот ничего не подтвердит и назовёт текущее число и точную команду. Подтверждённые события
  скрываются по обычному правилу, после двух учтённых пропусков, и подписчики получают отмену.
  Если событие снова появится в основном или резервном источнике, его подтверждение снимается.
