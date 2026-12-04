# API ARC: устройства, файлы и обратные вызовы CI

Все ответы — JSON, если не указано иное. Ошибки возвращаются как `{"detail": "текст"}`.
Устройство передаёт токен в заголовке `Authorization: Bearer <токен>`.

Сервер **не отправляет устройству команды** и не передаёт аргументы запуска. В ответах
нет полей `command`, `install`, `launch` — клиент сам решает, что делать, после явного
действия пользователя.

## Сведения для клиента

### `GET /api/v1/privacy`

Без авторизации. Что клиент показывает пользователю перед регистрацией.

```json
{
  "service": "ARC",
  "base_url": "https://arc.example.org",
  "privacy_url": "https://arc.example.org/privacy",
  "consent_version": "1.0",
  "privacy_notice_version": "1.0",
  "purpose": "Показ каталога приложений, передача файлов и статус ваших загрузок.",
  "collected_fields": ["..."],
  "not_collected": ["Содержимое файлов", "История браузера", "..."],
  "heartbeat_interval_seconds": 300,
  "server_time": "2026-12-04T09:00:00+00:00"
}
```

## Регистрация устройства

### `POST /api/v1/devices/register`

Код не обязателен. Без кода (пустая строка или поле отсутствует) создаётся **гостевое
устройство**: оно видит весь каталог и общие файлы, но не имеет персональных назначений.
С кодом устройство привязывается к аккаунту, как раньше.

Гостевая регистрация:

```json
{
  "device_uid": "64-символьный случайный идентификатор устройства",
  "client_version": "0.4.0"
}
```

С кодом (код действует 15 минут и сгорает после первого успешного использования;
`consent_version` должен совпадать с версией согласия сервера из `/api/v1/privacy`):

```json
{
  "code": "ABCD-EFGH-IJKL",
  "device_uid": "64-символьный случайный идентификатор устройства",
  "name": "Домашний ПК",
  "client_version": "0.4.0",
  "consent": true,
  "consent_version": "1.0"
}
```

Ответ `201`:

```json
{
  "device_id": "…",
  "token": "…",
  "guest": true,
  "heartbeat_interval_seconds": 300,
  "server_time": "2026-12-04T09:00:00+00:00"
}
```

Токен показывается один раз; на сервере хранится только его хеш. Ошибки: `400` (код
недействителен, истёк, уже использован; не передано согласие), `429` (слишком много попыток).
Лимиты: гостевая регистрация — 60 запросов за 5 минут с одного IP; регистрация по коду —
10 запросов за 5 минут и 6 неудачных попыток кода за 15 минут.

### `POST /api/v1/devices/heartbeat`

```json
{"client_version": "0.4.0"}
```

Ответ:

```json
{
  "ok": true,
  "heartbeat_enabled": true,
  "heartbeat_interval_seconds": 300,
  "server_time": "2026-12-04T09:00:00+00:00"
}
```

`heartbeat_enabled: false` означает, что пользователь отключил heartbeat в кабинете —
клиент должен перестать отправлять запросы. Лимит: 30 запросов в минуту.

### `DELETE /api/v1/devices/me`

Отзыв регистрации самим пользователем. Ответ `204`. После отзыва токен недействителен.

## Каталог и назначения

### `GET /api/v1/catalog`

Опубликованный каталог, без регистрации устройства. Лимит: 120 запросов в минуту.

```json
{
  "items": [
    {
      "slug": "demo-app",
      "name": "Демо",
      "summary": "…",
      "category": "Утилиты",
      "publisher": "ARC",
      "publisher_verified": false,
      "website_url": "https://example.org/",
      "license": "MIT",
      "page_url": "/apps/demo-app",
      "latest": {
        "id": "…",
        "version": "1.0.0",
        "published_at": "2026-12-04T09:00:00+00:00",
        "changelog": "…",
        "supported_windows": ["Windows 11"],
        "architectures": ["x64"],
        "file": {
          "filename": "demo.exe",
          "size": 1981,
          "sha256": "…",
          "content_type": "application/octet-stream",
          "download_url": "/d/{sha256}/demo.exe",
          "signature": {"present": true, "verified": true, "signer": "…", "notes": []},
          "antivirus": "not_configured"
        }
      },
      "versions": [
        {
          "id": "…",
          "version": "1.0.0",
          "published_at": "2026-12-04T09:00:00+00:00",
          "changelog": "…",
          "supported_windows": ["Windows 11"],
          "architectures": ["x64"],
          "file": {"filename": "demo.exe", "…": "…"}
        }
      ]
    }
  ]
}
```

`file` равен `null`, если у последней версии нет опубликованного файла (например, приложение
ссылается на официальный источник). `signature.verified` может быть `true`, `false` или
`null` (подпись не проверялась математически — MSI/MSIX).

`versions` — все опубликованные версии приложения, новые первыми, не больше 20. Формат
элемента такой же, как у `latest`; список пуст, если у приложения нет опубликованных версий.

### `GET /api/v1/client/latest`

Последняя опубликованная версия самого клиента ARC — для самообновления. Без авторизации.
Лимит: 120 запросов в минуту. Приложение клиента задаётся переменной `INSTALLER_APP_SLUG`
(по умолчанию `arc-client`).

```json
{
  "available": true,
  "slug": "arc-client",
  "version": {
    "id": "…",
    "version": "0.4.0",
    "published_at": "2026-12-04T09:00:00+00:00",
    "changelog": "…",
    "file": {
      "filename": "arc-client.exe",
      "size": 7397376,
      "sha256": "…",
      "content_type": "application/octet-stream",
      "download_url": "/d/{sha256}/arc-client.exe",
      "signature": {"present": false, "verified": null, "signer": "", "notes": []},
      "antivirus": "not_configured"
    }
  }
}
```

`available: false` и `version: null` — клиент не опубликован или у него нет файла.

### `GET /api/v1/assignments`

Назначенные пользователю приложения. Требует токен устройства. Лимит: 60 запросов в минуту.
Элементы такие же, как в каталоге, плюс `assignment_id`, `assigned_at` и `note`. Гостевое
устройство получает `{"items": []}`.

### `POST /api/v1/install-events`

Статус загрузки или установки — только после явного действия пользователя.

```json
{"version_id": "…", "status": "downloaded", "detail": "пользователь нажал «Скачать»"}
```

Допустимые статусы: `downloaded`, `verified`, `install_started`, `installer_finished`,
`failed`, `cancelled`. Ответ `201`: `{"ok": true, "event_id": "…"}`. Версия должна быть
опубликована, иначе `404`. Лимит: 60 запросов в минуту.

## Общие файлы

Передача файлов любого типа между участниками. Гостевая регистрация подходит.

### `POST /api/v1/files`

`multipart/form-data`: `file` (обязательно), `title` (необязательно), `public` (по умолчанию
`true`). Требует токен устройства. Лимит: 60 запросов в минуту. Ответ `201` — описание файла
(см. ниже) с `"mine": true`. Ошибки: `400` (файл пуст, превышен предел `files.max_size_mb`
или квота хранилища), `401` (нет токена).

### `GET /api/v1/files`

Список общих файлов, новые первыми. Публичные файлы видны всем, закрытые — только
отправителю. Токен необязателен. Параметр `limit` (1–1000, по умолчанию 200). Лимит:
120 запросов в минуту.

```json
{
  "items": [
    {
      "id": "…",
      "filename": "отчёт.ods",
      "title": "Отчёт за ноябрь",
      "size": 48211,
      "sha256": "…",
      "content_type": "application/vnd.oasis.opendocument.spreadsheet",
      "download_url": "https://arc.example.org/f/…/отчёт.ods",
      "created_at": "2026-12-04T09:00:00+00:00",
      "downloads": 3,
      "public": true,
      "mine": true
    }
  ]
}
```

### `GET /api/v1/files/{id}`

Описание файла. Публичный — без авторизации; закрытый — `403` для всех, кроме отправителя и
администратора; `404`, если файл удалён.

### `DELETE /api/v1/files/{id}`

Удалить файл может отправитель или администратор. Ответ `{"ok": true}`; `403` — чужой файл,
`404` — файла нет.

### `GET /f/{id}/{имя-файла}`

Скачивание файла; поддерживается `HEAD`. Публичные файлы доступны без регистрации, закрытые —
только отправителю и администратору (`403` остальным). Счётчик скачиваний увеличивается при
`GET`. Лимит: 240 запросов в минуту.

### `GET /files`

Публичная страница общих файлов (HTML) для браузера.

## Скачивание файлов каталога

`GET /d/{sha256}/{имя-файла}` — постоянный адрес опубликованного файла. Поддерживаются
`HEAD`, `Range: bytes=a-b` (ответ `206`), `If-Range` по ETag; недопустимый диапазон — `416`.
Адрес перестаёт работать (`404`), когда версия или приложение сняты с публикации.

`GET /apps/{slug}/download[?version={id}]` — редирект `302` на адрес файла последней
опубликованной версии.

## Панель администратора

Веб-панель (`/admin`, сессия администратора) дополняет API:

| Действие | Адрес |
|---|---|
| Список общих файлов | `GET /admin/files` |
| Загрузить общий файл | `POST /admin/files/new` (`multipart/form-data`: `file`, `title`, `public`) |
| Удалить общий файл | `POST /admin/files/{id}/delete` |
| Выпустить обновление приложения | `POST /admin/apps/{id}/quick-release` (`multipart/form-data`: `file`, `version`, `changelog`) |

Быстрый выпуск сразу публикует версию: файл сохраняется, версия получает статус
«опубликована» и доступна клиентам без карантина и дополнительных подтверждений. Проверки
подписи и антивируса остаются как справочная информация.

Те же действия доступны в консоли: `release`, `files`, `delete-file`
(см. [console.md](console.md)).

## Обратные вызовы CI

Включены, только если настроена сборка (`CI_WEBHOOK_URL`, `CI_WEBHOOK_SECRET`).
Токены одноразовые: токен исходников действует 6 часов, токен обратного вызова —
6 часов с начала сборки. Сборка, о которой сборщик не сообщил за
`CI_BUILD_TIMEOUT_HOURS`, переводится в «неудачно», а токены снимаются.
Готовый сборщик — `builder/` (см. `docs/builder.md`).

### Задание от ARC к CI

Worker отправляет `POST` на `CI_WEBHOOK_URL` с заголовками
`X-ARC-Event: build.requested` и `X-ARC-Signature` (HMAC-SHA256 тела с `CI_WEBHOOK_SECRET`):

```json
{
  "build_id": "…",
  "app": {"id": "…", "slug": "demo-app", "name": "Демо"},
  "version": "1.2.0",
  "source": {
    "url": "https://arc.example.org/api/ci/builds/{id}/source",
    "header": "X-ARC-Source-Token",
    "token": "…",
    "filename": "src.zip",
    "sha256": "…",
    "size": 12345
  },
  "callback": {
    "artifact_url": "https://arc.example.org/api/ci/builds/{id}/artifact",
    "complete_url": "https://arc.example.org/api/ci/builds/{id}/complete",
    "header": "X-ARC-Callback-Token",
    "token": "…"
  },
  "result_filename": "demo-app.exe"
}
```

CI должен проверить подпись тем же секретом.

### `GET /api/ci/builds/{build_id}/source`

Заголовок `X-ARC-Source-Token`. Отдаёт архив исходников (`application/zip`). Ошибки:
`403` (неверный или истёкший токен; срок — 6 часов), `410` (исходники уже удалены).

### `POST /api/ci/builds/{build_id}/artifact`

Заголовок `X-ARC-Callback-Token`, тело `multipart/form-data` с полем `file`. Пакет
попадает в карантин и проходит те же проверки, что и загруженный вручную. Ответ `201`:

```json
{"ok": true, "artifact_id": "…", "sha256": "…", "size": 1981}
```

### `POST /api/ci/builds/{build_id}/complete`

Заголовок `X-ARC-Callback-Token`.

```json
{
  "status": "success",
  "message": "",
  "run_url": "https://ci.example.org/runs/123",
  "log_tail": "последние строки журнала сборки"
}
```

Ответ: `{"ok": true, "status": "pending_review"}`. Статус `success` без загруженного пакета
переводит сборку в `failed`. После завершения исходники удаляются фоновой задачей.
Автопубликация возможна, только если владелец включил её и подпись подтверждена, а
антивирус вернул `clean`.

## Проверка работоспособности

- `GET /healthz` → `{"status": "ok"}`
- `GET /readyz` → `{"status": "ready", "checks": {"database": true, "storage": true}}`
  (`503`, если проверка не прошла)
