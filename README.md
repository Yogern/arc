# ARC

ARC — каталог приложений для Windows: публичный магазин, защищённая админ-панель,
добровольная регистрация устройств **без канала команд**, резервные копии и журнал аудита.

Сервер написан на Python (FastAPI + SQLAlchemy 2 + Alembic + Jinja2). Windows-клиент написан
на Rust (egui) и лежит в `client/`; сервер предоставляет для него JSON API
(см. [docs/api.md](docs/api.md)). Готовая сборка `arc-client.exe` — в файлах релиза.

## Что умеет

| Область | Реализация |
|---|---|
| Публичный каталог | карточки приложений и версий, поиск, фильтры, неизменяемые адреса файлов `/d/{sha256}/{имя}`, докачка (HTTP Range), ETag |
| Публикация | карантин → проверка (SHA-256, подпись, антивирус) → публикация; подтверждение прав распространения |
| Проверка пакетов | определение типа по содержимому (PE, MSI, MSIX, ZIP), защита от zip-бомб и выхода за пределы архива, подпись Authenticode (`arcverify`) |
| Аккаунты | серверные сессии, Argon2id, TOTP MFA и коды восстановления, роли (владелец, редактор, наблюдатель, пользователь), приглашения, повторный ввод пароля для важных действий |
| Устройства | регистрация по одноразовому коду, heartbeat, статусы загрузки и установки; сервер не отправляет команды и не запускает программы |
| Сборка | необязательная сборка на отдельном сервере (`builder/`, без зависимостей): webhook с HMAC-подписью, одноразовые токены, автопубликация только при подтверждённой подписи и чистом антивирусе |
| Резервные копии | метаданные и настройки (без секретов и файлов), шифрование AES-256-GCM, Google Drive по желанию, восстановление с контрольной копией |
| Аудит | цепочка хешей, триггеры БД «только добавление», проверка и очистка по сроку хранения |
| Фоновые задачи | очередь в БД, отдельный процесс `python -m arc.worker` |

## Требования

- Python **3.11** или новее (проверено на 3.11.2).
- SQLite для разработки; PostgreSQL для production (проверено на 16.2, драйвер `psycopg`).
- Постоянный каталог для файлов (`STORAGE_DIR`): карантин, публичные файлы, резервные копии.
- Rust 1.76+ и MSVC — только для сборки Windows-клиента из исходников.

## Быстрый старт

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"          # при PostgreSQL: ".[dev,postgres]"
cp .env.example .env                       # заполнить SECRET_KEY и APP_ENCRYPTION_KEY

.venv/bin/alembic upgrade head             # схема БД
.venv/bin/arc create-owner --email owner@example.org
.venv/bin/arc check-config

.venv/bin/uvicorn arc.main:app --host 0.0.0.0 --port 8000   # сайт и админ-панель
.venv/bin/python -m arc.worker                              # фоновый обработчик (отдельный процесс)
```

После первого входа владелец настраивает MFA: пока настройка
`security.require_mfa_for_admins` включена (по умолчанию), админ-панель недоступна без MFA.

Подробная установка и развёртывание: [docs/installation.md](docs/installation.md).
Для хостинга с одной точкой запуска (Wispbyte): [docs/wispbyte.md](docs/wispbyte.md).

## Windows-клиент

Клиент показывает назначенные приложения, скачивает файлы с проверкой SHA-256 и передаёт
статус установки. Сервер не присылает команд: клиент только отображает каталог и выполняет
то, что выбрал пользователь.

Готовая сборка — `arc-client.exe` в файлах релиза (x86_64, без цифровой подписи: Windows
SmartScreen может показать предупреждение). Рядом с ней лежат `arc-client.json` (адрес
сервера; по умолчанию `https://fog.wisp.uno`) и `arc-client-README.txt`. Подробности:
[docs/client.md](docs/client.md). Сборка из исходников:

```bash
cd client
cargo build --release
```

Команды без окна: `arc-client --help`, `status`, `privacy`,
`register <код> --accept-consent`, `assignments`, `catalog`, `download <slug>`,
`heartbeat`, `logout`, `revoke`.

Проверка вёрстки без окна: `cargo run --release --example shots -- <папка>` сохраняет
снимки всех экранов в BMP.

## Проверка

```bash
.venv/bin/python -m pytest -q           # тесты сервера (SQLite) и сборщика
.venv/bin/python -m ruff check arc arcverify tests scripts deploy builder
.venv/bin/python -m ruff format --check arc arcverify tests scripts deploy builder
.venv/bin/alembic check                  # схема совпадает с моделями

.venv/bin/python -m pytest builder/tests -q   # тесты сборщика отдельно (зависимостей нет)

cd client                                 # Windows-клиент
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo test --lib
```

Весь набор тестов можно прогнать на PostgreSQL:

```bash
ARC_TEST_DATABASE_URL="postgresql+psycopg://arc:пароль@localhost:5432/arc_test" \
  .venv/bin/python -m pytest -q
```

## Документация

- [docs/installation.md](docs/installation.md) — установка, PostgreSQL, nginx, systemd, обновление.
- [docs/operations.md](docs/operations.md) — ежедневная работа: каталог, роли, резервные копии, аудит, задачи, настройки.
- [docs/security.md](docs/security.md) — модель безопасности, приватность, ограничения.
- [docs/api.md](docs/api.md) — API устройств и обратные вызовы CI.
- [docs/client.md](docs/client.md) — Windows-клиент: адрес сервера, файл настроек, команды.
- [docs/builder.md](docs/builder.md) — отдельный сервер сборки: установка, рецепты, диагностика.
- [docs/releases.md](docs/releases.md) — сборка версий, архивы, папки на Google Drive.
- [docs/wispbyte.md](docs/wispbyte.md) — развёртывание на хостинге Wispbyte одним файлом запуска.

## Структура проекта

```
arc/                 приложение: модели, маршруты, шаблоны, статика
  routers/           public, auth, account, api, admin/
  packages/          разбор и проверка Windows-пакетов
  integrations/      Google Drive, сборка во внешнем сборщике
arcverify/           проверка подписи Authenticode (PE)
client/              Windows-клиент на Rust (egui)
builder/             отдельный сервер сборки (только стандартная библиотека Python)
deploy/wispbyte/     файл запуска и шаблон настроек для хостинга Wispbyte
alembic/             миграции БД
tests/               тесты (pytest)
scripts/build_icons.py   сборка SVG-спрайта иконок
scripts/package_release.py   сборка релизных архивов (tar.xz, максимальное сжатие)
dist/                собранные версии (в git не хранятся)
```

## Релизы

Каждая версия собирается в `dist/v<версия>/` и сохраняется в свою папку `ARC/v<версия>/`
на Google Drive. В папке версии лежат `arc-v<версия>-full.tar.xz` (весь проект),
`arc-v<версия>-server.tar.xz` (серверная часть), `arc-v<версия>-client.tar.xz`
(Windows-клиент), `arc-v<версия>-builder.tar.xz` (сборщик), ZIP-архивы для панели
хостинга, `arc-client.exe` с файлом настроек и инструкцией, `SHA256SUMS.txt` и `RELEASE.txt`.
Архивы — `tar + xz` с максимальным сжатием. Сборка: `python scripts/package_release.py`.

## Что проверено, а что нет

Проверено автоматически и вручную в среде разработки:

- 116 тестов сервера на SQLite и на PostgreSQL 16.2 (регистрация, вход, MFA, роли, каталог,
  загрузки, устройства, назначения, резервные копии, worker, аудит, настройки, ошибки,
  миграции, сборка релизных архивов);
- 151 тест сборщика: конфигурация, безопасная распаковка, рецепты и песочница сценариев,
  разбор задания, история, полный цикл сборки с подставным сервером ARC, HTTP-сервер и
  точка входа;
- миграции `upgrade head` → `alembic check` → `downgrade base` → `upgrade head` на обеих СУБД;
- `ruff check` и `ruff format --check`;
- реальный запуск `uvicorn` + `arc.worker`: вход, загрузка пакета, публикация, скачивание
  (включая Range), резервная копия, восстановление с контрольной копией, проверка аудита;
- Windows-клиент: `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`,
  43 модульных теста и запуск собранной программы на Linux (выбор адреса сервера).

Не проверялось в этой среде (требует внешних систем):

- подпись и разбор **реальных** MSI/MSIX и сертификатов из интернета — тесты используют
  синтетический подписанный PE-файл; ветка MSI проверена только на отказах;
- OAuth Google Drive с реальным аккаунтом, отправка почты по SMTP, антивирус ClamAV
  (проверен только режим «сканер не настроен»);
- развёртывание на Wispbyte: панель недоступна из среды разработки, проверен только
  локальный цикл запуска;
- работа сборщика с настоящим сервером ARC: проверен подставной сервер с тем же протоколом;
- поведение Windows-клиента на Windows и сборка релизного `arc-client.exe` в этой среде.

## Лицензия

MIT — см. [LICENSE](LICENSE). Иконки [Lucide](https://lucide.dev) (ISC), текст лицензии:
`arc/static/icons/LUCIDE-LICENSE.txt`.
