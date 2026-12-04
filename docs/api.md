# API ARC: устройства и обратные вызовы CI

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
  "purpose": "Показ назначенных вам приложений и статуса ваших загрузок.",
  "collected_fields": ["..."],
  "not_collected": ["Содержимое файлов", "История браузера", "..."],
  "heartbeat_interval_seconds": 300,
  "server_time": "2026-12-04T09:00:00+00:00"
}
```

## Регистрация устройства

### `POST /api/v1/devices/register`

Одноразовый код пользователь создаёт в личном кабинете («Устройства»). Код действует
15 минут и сгорает после первого успешного использования. `consent_version` должен совпадать
с версией согласия сервера (`consent_version` из `/api/v1/privacy`).

```json
{
  "code": "ABCD-EFGH-IJKL",
  "device_uid": "64-символьный случайный идентификатор устройства",
  "name": "Домашний ПК",
  "client_version": "0.3.0",
  "consent": true,
  "consent_version": "1.0"
}
```

Ответ `201`:

```json
{
  "device_id": "…",
  "token": "…",
  "heartbeat_interval_seconds": 300,
  "server_time": "2026-12-04T09:00:00+00:00"
}
```

Токен показывается один раз; на сервере хранится только его хеш. Ошибки: `400` (код
недействителен, истёк, уже использован; не передано согласие), `429` (слишком много попыток:
10 запросов за 5 минут с одного IP, 6 неудачных попыток кода за 15 минут).

### `POST /api/v1/devices/heartbeat`

```json
{"client_version": "0.3.0"}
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
      }
    }
  ]
}
```

`file` равен `null`, если у последней версии нет опубликованного файла (например, приложение
ссылается на официальный источник). `signature.verified` может быть `true`, `false` или
`null` (подпись не проверялась математически — MSI/MSIX).

### `GET /api/v1/assignments`

Назначенные пользователю приложения. Требует токен устройства. Лимит: 60 запросов в минуту.
Элементы такие же, как в каталоге, плюс `assignment_id`, `assigned_at` и `note`.

### `POST /api/v1/install-events`

Статус загрузки или установки — только после явного действия пользователя.

```json
{"version_id": "…", "status": "downloaded", "detail": "пользователь нажал «Скачать»"}
```

Допустимые статусы: `downloaded`, `verified`, `install_started`, `installer_finished`,
`failed`, `cancelled`. Ответ `201`: `{"ok": true, "event_id": "…"}`. Версия должна быть
опубликована, иначе `404`. Лимит: 60 запросов в минуту.

## Скачивание файлов

`GET /d/{sha256}/{имя-файла}` — постоянный адрес опубликованного файла. Поддерживаются
`HEAD`, `Range: bytes=a-b` (ответ `206`), `If-Range` по ETag; недопустимый диапазон — `416`.
Адрес перестаёт работать (`404`), когда версия или приложение сняты с публикации.

`GET /apps/{slug}/download[?version={id}]` — редирект `302` на адрес файла последней
опубликованной версии.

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
