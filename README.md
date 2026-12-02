# tourism-backend

Сервер КРЫМТРИП: modular monolith на
Python 3.13 и FastAPI.

Стек целиком (local / test / Gemma 4 home lab):
[tourism-platform/docs/stack.md](https://github.com/xotabeach/tourism-platform/blob/main/docs/stack.md).

## Назначение

- HTTP API (`/api/v1`) для мобильного клиента.
- Domain modules с API: `identity`, `geography`, `places`, `routes`,
  `content`, `favorites`, `support`, `notifications`, `admin`, `media`.
- API-модули: `route_builder` (match/generate/AI sessions),
  `route_execution` (start/check/complete/cancel), `subscriptions` (Travel+
  entitlements; self-serve checkout остаётся mock до подключения billing).
- Миграции PostgreSQL/PostGIS через Alembic. Админка `/admin` на SQLAdmin/Jinja:
  адаптивные экраны, дашборд, рабочие очереди и статистика. Администратор
  редактирует права ролей и персональные исключения; доступ проверяется на сервере.

## Требования

- Python 3.13
- [uv](https://docs.astral.sh/uv/)
- Local stack из `tourism-platform` (`make up`)

## Быстрый старт

```bash
# в tourism-platform
make init && make up

# в tourism-backend
cp .env.example .env
uv sync --all-extras --dev
uv run alembic upgrade head
uv run python scripts/seed_crimea.py
uv run tourism-backend
```

По умолчанию local ports: Postgres `5433`, Redis `6380` (см. `.env.example`).
Admin: `http://localhost:8000/admin` (bootstrap login из `.env`).

## Тесты

Тесты нужны PostgreSQL с PostGIS и pgvector и Redis. На базе разработки их
не гоняем: они оставляют записи и зависят от того, что уже лежит в базе.
Одна команда поднимает временную базу того же образа, что в CI, применяет
миграции, заливает данные и запускает pytest:

```bash
scripts/test-with-db.sh                       # весь набор, около 5 минут
scripts/test-with-db.sh tests/unit -k rating  # любые аргументы pytest
TEST_KEEP_DB=1 scripts/test-with-db.sh tests/security/test_admin_security.py
```

Контейнеры `tourism-test-pg` (порт 5544) и `tourism-test-redis` (6390)
остаются между запусками; база пересоздаётся каждый раз, кроме
`TEST_KEEP_DB=1`. Перед MR: `uv run ruff check src tests`,
`uv run ruff format --check src tests`, `uv run mypy src` и весь набор
зелёный. Упавший тест это поломка, а не фон.

## Окружения

`APP_ENV` принимает только `local`, `test`, `staging` или `production`.
Local/test могут использовать локальные placeholder credentials;
staging/production откажутся запускаться с ними.

Коды входа и смены номера проверяются по HMAC с отдельным ключом,
производным от `JWT_SIGNING_KEY`. При смене секрета текущие коды
перестают действовать. Новый код можно запросить после окончания срока
старого кода (не более пяти минут).

При выкладке обновите все экземпляры API до возобновления выдачи SMS:
прежняя версия не умеет проверять новые коды. Новая версия проверяет
ранее выданные коды со старым форматом хеша до их исходного истечения.

В миграции `0100_encrypt_sms_delivery` очередь SMS получает отдельную
колонку шифротекста AES-GCM. Новые записи используют только её. Для
старых записей обработчик читает прежнюю колонку и сохраняет только
шифротекст, если отправку предстоит повторить. После завершения обе
колонки очищаются. Ключ очереди отдельно выводится из `JWT_SIGNING_KEY`.

Перед переходом остановите все старые экземпляры API и фоновые обработчики
SMS, примените миграции до `0100` включительно и запустите новую версию.
Старые обработчики не поддерживают шифротекст. Перед откатом на предыдущую
версию или ротацией `JWT_SIGNING_KEY` приостановите выдачу кодов и
дождитесь завершения ожидающих и отправляемых заданий. При аварийной ротации
ожидающие зашифрованные задания завершаются ошибкой, новые коды можно
запросить после окончания срока прежних. Старые резервные копии
сохраняют поля в том виде, в каком они были записаны на момент снимка.

Контейнерный image содержит Alembic, seed и тестовые media:

```bash
alembic upgrade head
python scripts/seed_crimea.py
```

Проверки (обязательны при lean GitLab CI):

```bash
./scripts/validate.sh
```

Стиль и DX: [окружение](https://github.com/xotabeach/tourism-platform/blob/main/docs/development-environment.md),
[Python code style](https://github.com/xotabeach/tourism-platform/blob/main/docs/python-code-style.md),
[тесты](https://github.com/xotabeach/tourism-platform/blob/main/docs/python-testing-guide.md).

Bulk import:

```bash
uv run python scripts/seed_crimea.py --file data/extra_places.json --places-only
```

OSM/Overpass import foundation (все внешние места создаются только как
`draft`; dry-run по умолчанию):

```bash
uv run python scripts/import_osm_crimea.py \
  --fetch --limit 1000 --output /tmp/crimea-osm-report.json
uv run python scripts/import_osm_crimea.py --fetch --limit 1000 --apply
```

Скрипт хранит source identity/payload/license, честный
`payment_status=unknown|free|paid`, кеширует успешные сетевые батчи и
идемпотентно обновляет OSM records. Публикация требует отдельного
boundary/dedup/editorial quality gate.

На `main` и `gamma` запускается lean GitLab pipeline. Полный pipeline со
стилем, тестами, сканерами и деплоем включается через
`CI_PIPELINE_MODE=full`; локально проверки выполняет `./scripts/validate.sh`.
Ручной локальный способ сборки и развёртывания:

```bash
./scripts/deploy-production-local.sh
```

Скрипт требует registry/SSH variables из локального окружения, собирает
`linux/amd64`, публикует immutable SHA + `production`, затем запускает миграции
на сервере через pinned host key. Импорт 1000 OSM-кандидатов остаётся явной
опцией `--import-osm-crimea`. В lean pipeline registry build доступен как ручная job.

## Endpoints (срез)

OpenAPI: `http://localhost:8000/docs`

| Область | Примеры |
| --- | --- |
| Health | `GET /health/live`, `GET /health/ready` |
| Geography / places | `/api/v1/geography/*`, `/categories`, `/places`, отдельные place reviews + media |
| Auth / me | `/auth/otp/*`, `/auth/refresh`, `/me`, `/me/preferences` |
| Users | `/users/search`, `/users/leaderboard`, `/users/{id}`, `/users/{id}/achievements` |
| Routes | catalog (в т.ч. `place_id`), `/routes/mine`, drafts, submit, reviews + reply context + media, дни/этапы и сложность, `/routes/recommendations/today`, `POST /routes/{id}/recommendation-feedback` |
| Articles | статьи, комментарии и медиа с модерацией |
| Route executions | `/route-executions` (start/list), `/active`, stop complete, complete, cancel; мутации принимают необязательный `{client_event_id, occurred_at}` для offline-повторов |
| Favorites | `/favorites/places/{id}`, `/favorites/routes/{id}` |
| Support | `/support/tickets`, `/support/tickets/{id}/attachments` (до 3 фото) |
| Inbox / FCM | `/me/notifications`, `/me/device-tokens` |
| Admin | `/admin` (cookie session; дашборд, поддержка, контент, маршруты, права сотрудников) |

AI planning sessions и deterministic Route Builder уже подключены в Phase 8B;
OpenAI-compatible LM Studio transport и безопасный smoke probe также доступны.
2ГИС HTTP Routing API проверяется ручным sanitized smoke (ключ не печатается):

```bash
uv run python scripts/check_two_gis_routing.py --configured-only
uv run python scripts/check_two_gis_routing.py
```

``ROUTING_PROVIDER`` может оставаться ``stub``: скрипт вызывает адаптер напрямую.
Ключ — только в env (``TWO_GIS_HTTP_API_KEY`` или алиас ``TWO_GIS_API_KEY``), не в CI.
Каталог мест сверяется dry-run'ом с Places API (без публикации, квота
бережётся ``--max-requests``). ``--apply`` только после ручной проверки отчёта
и всё равно не меняет ``publication_status`` / координаты / название:

```bash
uv run python scripts/enrich_places_2gis.py --limit 20 --output /tmp/2gis-places.json
```
Пользовательская генерация проходит через domain validation. Проверка transport:

```bash
LM_STUDIO_BASE_URL=http://100.x.y.z:1234/v1 \
LM_STUDIO_MODEL='<точный id из /v1/models>' \
LM_STUDIO_API_KEY='<локальный token>' \
uv run python scripts/check_lm_studio.py
```

Токен не коммитить. См. stack.md и `ai-lm-studio-windows-gemma4.md`.

## Структура

```text
src/tourism_backend/
├── api/                 # HTTP layer, errors, /api/v1
├── db/                  # Base, session, Redis
├── modules/             # Domain boundaries (no cross-ORM imports)
├── config.py            # APP_ENV, JWT, admin, optional FCM
├── logging_config.py
└── main.py
alembic/
data/crimea_seed.json
scripts/seed_crimea.py
Dockerfile
```

## Связанные репозитории

- [`tourism-platform`](https://github.com/xotabeach/tourism-platform) — архитектура, Compose, deploy.
- [`tourism-mobile`](https://github.com/xotabeach/tourism-mobile) — Flutter client.

## Лицензия

MIT — см. [LICENSE](LICENSE).

### Оповещения поддержки через VK

`SUPPORT_ALERT_CHANNEL=vk` включает VK, `vk_email` — VK и SMTP,
`all` — VK, Telegram и SMTP. Значения `off`, `telegram`, `email`
и `both` сохраняют прежнее поведение.

Для VK нужны `SUPPORT_ALERT_VK_TOKEN` с правом сообщений сообщества
и `SUPPORT_ALERT_VK_PEER_IDS` в JSON-формате, например `[123,456]`.
Каждый адресат получает отдельную запись доставки и собственные повторы.
Пользователь должен разрешить сообщения от сообщества.
Токен отправляется в теле HTTPS-запроса. В оповещение входят номер,
тип, тема и время создания обращения, первые 1000 символов сообщения
пользователя и ссылка прямо на защищённый диалог в админке.
Вложения и отдельные поля телефона не отправляются. Свободный текст
пользователя не маскируется: он может содержать персональные сведения.
Доступ к каналам оповещений должен оставаться только у операторов.
Событие создаётся и для первого, и для последующих сообщений пользователя;
ответы оператора и автоматическое приветствие не оповещают команду.
Для SMTP `SUPPORT_ALERT_EMAIL_TO` — список адресов через запятую.
Каждый получает отдельное письмо и независимые повторы; хэш адреса в ключе
канала позволяет не писать адрес получателя в журнал повторов.
Отправка старых сообщений при включении автоматически не запускается.

Миграция `0099_support_alerts` ещё не выпущена и теперь создаёт очередь
с ключом `(message_id, channel)`. Если ранее применена черновая версия0099
с ключом `(ticket_id, channel)`, повторный `upgrade` её не изменит;
для такой базы перед обновлением необходима отдельная миграция схемы.
Перед включением проверить исходящие HTTPS/SMTP именно из backend-контейнера,
затем создать обращение через API, отправить продолжение и проверить все
каналы и ссылку после входа в админку.


### Объединение сообщений поддержки

`SUPPORT_ALERT_BATCH_SECONDS=45` задаёт фиксированное окно с момента первого
сообщения чата. Все сообщения в этом окне приходят одним уведомлением на
каждый канал/адресат: количество сообщений, общий фрагмент до 1000 символов
и ссылка на полный диалог. Новые реплики не продлевают окно. Опрос очереди
раз в 10 секунд может добавить до 10 секунд к задержке.

После начала отправки состав пачки фиксирован: новые сообщения создают
следующую пачку. Отказы повторяются отдельно по каждому каналу/адресату,
успешная доставка повторно не запускается. Неоднозначный сетевой сбой после
принятия письма провайдером всё же может дать дубликат при повторе.
`0` отключает объединение для локальных проверок. Это настройка внутренних
оповещений поддержки, не клиентской или рекламной рассылки.

### Интеграция исправлений безопасности перед бетой (BACKEND-79)

Кандидат объединяет отзыв админских сессий, одноразовое потребление и
HMAC-дайджесты SMS-кодов, шифрование очереди SMS, текущие оповещения поддержки
с окном45секунд, приватную раздачу вложений, перепроверку публичности
сохранённых рекомендаций и ограничения приглашений.

Миграция `0102_merge_beta_security` объединяет обе опубликованные ветви:
`0098 → 0099 → 0100` и `0098 → 0101`. Исходные ревизии не переподчиняются;
итоговый head один. Перед обновлением проверить фактическую ревизию и схему.
Переход с0098, с0100 текущей схемы и с0101 должен завершаться на0102.
Если ранее применена самая ранняя черновая0099 с ключом `(ticket_id, channel)`,
одного `upgrade` недостаточно: нужен отдельный переход к message/batch-схеме.

Старые API/SMS-обработчики необходимо остановить перед включением шифрования
очереди по процедуре выше. Изменения не очищают исторические журналы и копии.
Уведомления остаются выключенными по умолчанию: проверка ручной отправки с
хоста не заменяет проверку worker из рабочего контейнера.

Вложения поддержки теперь возвращают защищённый API URL: гость не получает
файл, пользователь читает только свой тикет, админский маршрут требует
`support.read`. Клиент, который отображает эти изображения, должен передавать
токен только доверенному API; существующая публичная ссылка на `/media/support`
больше не является способом просмотра. Согласовать этот контракт при сборке APK.
