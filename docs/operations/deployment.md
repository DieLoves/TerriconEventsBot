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
проверяет точный Alembic revision `0022_event_search` и наличие не менее 27 публичных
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

Если в выпуске есть миграции, приложение останавливается до копии и до миграций: иначе всё, что бот
запишет после копии, пропадёт при откате, а старый код окажется на новой схеме.

1. Пометить образ работающего приложения, чтобы к нему можно было вернуться. Сборка снимает с него
   имя, и Docker может его удалить:

   ```bash
   docker tag terricon-events-bot-app:latest terricon-events-bot-app:previous
   ```

2. Получить утверждённую версию без переписывания истории:

   ```bash
   git fetch origin
   git switch main
   git pull --ff-only origin main
   git rev-parse HEAD
   ```

3. Собрать новый образ. Текущий контейнер продолжает работать на старом:

   ```bash
   docker compose build
   ```

4. Если в выпуске есть миграции, остановить приложение. Оно доводит начатое до конца, это занимает
   до 360 секунд:

   ```bash
   docker compose stop app
   ```

5. Создать backup и проверить его восстановление по той ревизии, которая сейчас в базе:

   ```bash
   export BACKUP_DIR=/var/backups/terricon-events-bot
   backup_path="$(./scripts/backup.sh)"
   revision="$(docker compose exec -T db psql --username terricon --dbname terricon \
     --tuples-only --no-align --command 'SELECT version_num FROM alembic_version')"
   EXPECTED_SCHEMA_REVISION="$revision" ./scripts/restore-smoke.sh "$backup_path"
   ```

6. Применить миграции отдельной одноразовой командой:

   ```bash
   docker compose run --rm migrate
   ```

7. Пересоздать приложение и проверить состояние:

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

8. Выполнить smoke-проверки без платных автоматических запросов:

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
PostgreSQL. Данные остаются в volume, но бот на это время теряет соединение: до миграций его нужно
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

## Образы этапов 2–4 удалены

После выпуска 2.0.0 образы `pre-stage2`, `pre-stage3` и `pre-stage4` удалены с VPS, копии базы в `backups/` остались. Если
откат из разделов ниже всё же понадобится, образ сначала нужно собрать из кода до этого этапа: `3486386` для
`pre-stage2`, `e7f16fa` для `pre-stage3`, `69e979c` для `pre-stage4`. Пример для последнего:

```bash
git worktree add ../terricon-pre-stage4 69e979c
docker build --tag terricon-events-bot-app:pre-stage4 ../terricon-pre-stage4
git worktree remove ../terricon-pre-stage4
```

## Выкатка этапа 2 версии 2.0

Production переходит с ревизии `0013_default_subscriptions` сразу на `0018_hidden_at`, одним запуском
миграций. Старый код не запускается на новой схеме, поэтому откат — это восстановление копии из шага 5
и образ из шага 2. Команды выполняются по порядку из корня репозитория, в одной сессии shell.

1. Проверить, что нет незавершённых рассылок. У рассылки на двух языках, которую прежняя версия успела
   отправить частично, язык получателя не записан, и продолжение может прийти на другом языке:

   ```bash
   docker compose exec -T db psql --username terricon --dbname terricon \
     --command "SELECT id, status FROM broadcasts WHERE status IN ('ready', 'running')"
   ```

   Если строки есть, подождать их завершения и повторить запрос. Новые рассылки до конца выкатки не
   создавать.

2. Пометить текущий образ **до** сборки. `docker compose build` переносит имя на новый образ, и
   Docker может удалить старый: на этапе 1 так и случилось:

   ```bash
   docker compose images app
   docker tag terricon-events-bot-app:latest terricon-events-bot-app:pre-stage2
   docker image inspect --format '{{.Id}}' terricon-events-bot-app:pre-stage2
   ```

   Короткий `IMAGE ID` в первом выводе должен быть началом ID в последнем: помечен образ, на котором
   бот работает сейчас.

3. Получить утверждённую версию и собрать образы. Бот пока работает на старом:

   ```bash
   git fetch origin
   git switch main
   git pull --ff-only origin main
   git rev-parse HEAD
   docker compose build
   ```

4. Остановить приложение, это занимает до 360 секунд, и повторить запрос из шага 1:

   ```bash
   docker compose stop app
   ```

   Если рассылка всё же началась, вернуть прежний контейнер командой `docker compose start app`,
   дождаться её конца и остановить приложение снова.

5. Создать копию в отдельном каталоге, где её не вытеснит ротация из семи файлов, и проверить её по
   прежней ревизии:

   ```bash
   export BACKUP_DIR="$PWD/backups/pre-stage2"
   backup_path="$(./scripts/backup.sh)"
   EXPECTED_SCHEMA_REVISION=0013_default_subscriptions ./scripts/restore-smoke.sh "$backup_path"
   ```

   Дальше идти только после строки `Restore smoke OK`.

6. Применить миграции `0014`–`0018`:

   ```bash
   docker compose run --rm migrate
   ```

   `0016_skipped_delivery` фиксирует предыдущие миграции отдельной транзакцией. При сбое после неё база
   остаётся на последней выполненной ревизии, и повтор этой же команды продолжит с неё.

7. С согласия владельца записать в `.env` строку `SYNC_INTERVAL_HOURS=2`. Значение из `.env` важнее
   значения по умолчанию. Прежнее значение запомнить: оно понадобится при откате.

8. Запустить приложение и проверить его:

   ```bash
   docker compose up -d --wait app
   docker compose ps
   docker compose exec -T app terricon-healthcheck
   docker compose run --rm --no-deps app terricon-api-smoke
   docker compose logs --since=10m app
   ```

   В Telegram проверить `/start`, каталог, архив, `/admin` и `/status`.

Уведомления, собранные прежней версией, отправляются без изменений. Уже скрытые события получают время
последней записи об отмене, а без неё — время последнего изменения строки. Скрытое до своего начала
считается отменённым и пропадает из архива.

### Откат этапа 2

Пока шаг 6 не запускался, база не изменилась: достаточно `docker compose start app`, он запустит прежний
контейнер на прежнем образе. Если миграции запускались, даже неудачно:

1. Остановить приложение и сохранить копию неудачного состояния для разбора:

   ```bash
   docker compose stop app
   BACKUP_DIR="$PWD/backups/failed-stage2" ./scripts/backup.sh
   ```

2. Пересоздать базу и восстановить в неё копию из шага 5. Volume при этом не удаляется:

   ```bash
   backup_path="$(ls -1 "$PWD"/backups/pre-stage2/terricon-*.dump | tail -n 1)"
   docker compose exec -T db dropdb --username terricon --force terricon
   docker compose exec -T db createdb --username terricon terricon
   docker compose exec -T db pg_restore --exit-on-error --no-owner --no-privileges \
     --username terricon --dbname terricon <"$backup_path"
   docker compose exec -T db psql --username terricon --dbname terricon \
     --tuples-only --no-align --command 'SELECT version_num FROM alembic_version'
   ```

   Последняя команда должна вывести `0013_default_subscriptions`.

3. Вернуть в `.env` прежнее значение `SYNC_INTERVAL_HOURS`. Прежняя версия после неполного ответа сайта
   скрывает события и рассылает отмены, и при 2 часах это случится быстрее.

4. Запустить помеченный образ. `--no-deps` обязателен: без него Compose сначала выполнит `migrate` из
   нового образа и снова обновит схему:

   ```bash
   docker tag terricon-events-bot-app:pre-stage2 terricon-events-bot-app:latest
   docker compose up -d --no-build --no-deps --wait app
   docker compose exec -T app terricon-healthcheck
   ```

   Пока откат действует, не запускать `docker compose up` без `--no-deps`: образ `migrate` остаётся новым и
   обновит схему под старым приложением.

Всё, что записано после копии, теряется: новые пользователи, подписки, обращения и отметки об отправке.
Поэтому сообщения, отправленные после копии, могут прийти ещё раз.

## Выкатка этапа 4 версии 2.0

Production переходит с `0018_hidden_at` на `0022_event_search` обычным порядком из раздела «Ручной rollout»,
с остановкой приложения. Отличия:

- текущий образ пометить как `terricon-events-bot-app:pre-stage4`, копию сделать в `backups/pre-stage4`;
- копия проверяется по прежней ревизии: `EXPECTED_SCHEMA_REVISION=0018_hidden_at` и `MIN_PUBLIC_TABLES=26`;
- в Telegram проверить ещё «Пойду», «Мои события» и «Поиск».

Миграции `0019`–`0022` добавляют таблицу `event_attendance`, столбец `users.current_menu_is_photo` и два индекса.
Существующие строки не меняются.

### Откат этапа 4

Восстанавливать копию не нужно: миграции откатываются командой. Теряются отметки «Пойду» и
напоминания, фильтры каталога могут сброситься к начальным. Откат схемы выполняет новый образ, поэтому он идёт до возвращения старого:

```bash
docker compose stop app
BACKUP_DIR="$PWD/backups/failed-stage4" ./scripts/backup.sh
docker compose run --rm migrate alembic downgrade 0018_hidden_at
docker tag terricon-events-bot-app:pre-stage4 terricon-events-bot-app:latest
docker compose up -d --no-build --no-deps --wait app
docker compose exec -T app terricon-healthcheck
```

Как и при откате этапа 2, до следующей выкатки не запускать `docker compose up` без `--no-deps`.

## Выкатка версии 2.0.0

Миграций нет, схема остаётся `0022_event_search`. Порядок — раздел «Ручной rollout» без шагов 4 и 6; копию базы всё равно
сделать. Откат — вернуть образ, помеченный на шаге 1:

```bash
docker tag terricon-events-bot-app:previous terricon-events-bot-app:latest
docker compose up -d --no-build --no-deps --wait app
```

## Массовое пропадание событий

Если из полного ответа `eventsByStage` разом пропало не меньше 5 и больше 10% доступных событий, бот
ничего не скрывает и один раз присылает предупреждение `source_mass_missing` с их числом:

- сбой сайта: делать ничего не нужно, предупреждение закроет первый обычный полный цикл;
- события действительно удалены: проверить сайт и отправить боту команду из предупреждения,
  `/confirm_missing <код>`. Код вычислен по набору пропавших событий. Если с тех пор набор изменился
  или код не указан, бот ничего не подтвердит и назовёт текущее число и точную команду.
  Подтверждённые события скрываются по обычному правилу, после двух учтённых пропусков, и
  подписчики получают отмену. Если событие снова появится в основном или резервном источнике, оно
  уходит из набора, а его подтверждение снимается.

Предупреждение приходит один раз, а набор потом может измениться. Пока события удерживаются, `/status`
показывает их текущее число и команду.
