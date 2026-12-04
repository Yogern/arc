# Установка и развёртывание ARC

Документ описывает установку сервера ARC на Linux. Сервер — обычное Python-приложение,
поэтому теоретически работает и на Windows, но примеры ниже рассчитаны на Linux
(systemd + nginx) и в среде разработки не проверялись.

Для хостинга с веб-панелью (Wispbyte), где доступен только один процесс без systemd,
используйте `deploy/wispbyte/start.py`: см. [docs/wispbyte.md](wispbyte.md).

## 1. Подготовка

```bash
sudo apt update && sudo apt install -y python3.11 python3.11-venv nginx postgresql
sudo adduser --system --group --home /opt/arc arc
sudo -u arc git clone <адрес-репозитория> /opt/arc/app
cd /opt/arc/app
sudo -u arc python3.11 -m venv .venv
sudo -u arc .venv/bin/pip install -e ".[postgres]"
```

Пакеты `.[postgres]` добавляют драйвер `psycopg`. Для разработки достаточно `.[dev]`
(pytest, ruff).

## 2. База данных

PostgreSQL (рекомендуется для production):

```bash
sudo -u postgres psql -c "CREATE ROLE arc LOGIN PASSWORD 'СЛОЖНЫЙ_ПАРОЛЬ';"
sudo -u postgres psql -c "CREATE DATABASE arc OWNER arc;"
```

В `DATABASE_URL` пароль должен быть percent-encoded (например, `@` → `%40`).

SQLite допустим только для разработки: в `production` ARC не подключится к SQLite,
пока вы явно не зададите `ALLOW_SQLITE_IN_PRODUCTION=true`.

## 3. Конфигурация

```bash
sudo -u arc cp .env.example .env
sudo -u arc chmod 600 .env
```

Обязательные значения:

| Переменная | Как получить |
|---|---|
| `ARC_ENV` | `production` |
| `APP_BASE_URL` | публичный HTTPS-адрес, например `https://arc.example.org` |
| `SECRET_KEY` | `python -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `APP_ENCRYPTION_KEY` | `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"` |
| `BACKUP_ENCRYPTION_KEY` | `python -c "import base64,secrets;print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"` |
| `DATABASE_URL` | `postgresql+psycopg://arc:пароль@localhost:5432/arc` |
| `STORAGE_DIR` | абсолютный путь, например `/opt/arc/storage` |

По желанию: `TRUSTED_PROXIES` (IP/CIDR вашего reverse proxy), `ENABLE_HSTS=true`
(только когда HTTPS действительно работает), `MAX_UPLOAD_MB`, `STORAGE_QUOTA_MB`,
`INSTALLER_APP_SLUG`, `AV_SCANNER=clamav`, параметры Google Drive, CI и SMTP —
полный список с комментариями приведён в `.env.example`.

В `production` ARC дополнительно требует HTTPS в `APP_BASE_URL`, `SECRET_KEY` длиной
не менее 32 символов, абсолютный `STORAGE_DIR` и `APP_ENCRYPTION_KEY`.

## 4. Схема и первый владелец

```bash
sudo -u arc bash -c 'set -a; . .env; set +a; .venv/bin/alembic upgrade head'
sudo -u arc bash -c 'set -a; . .env; set +a; ARC_OWNER_PASSWORD="..." .venv/bin/arc create-owner --email owner@example.org'
```

`create-owner` работает один раз: если владелец уже есть, команда откажется.
Пароль должен быть не короче 12 символов, содержать не менее пяти разных символов
и не включать часть адреса электронной почты.

Проверка конфигурации и состояния интеграций (нужна созданная схема):

```bash
sudo -u arc bash -c 'cd /opt/arc/app && set -a && . .env && set +a && .venv/bin/arc check-config'
```

## 5. systemd

`/etc/systemd/system/arc-web.service`:

```ini
[Unit]
Description=ARC web
After=network.target postgresql.service
Requires=postgresql.service

[Service]
User=arc
Group=arc
WorkingDirectory=/opt/arc/app
EnvironmentFile=/opt/arc/app/.env
ExecStart=/opt/arc/app/.venv/bin/uvicorn arc.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/arc/storage
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/arc-worker.service`:

```ini
[Unit]
Description=ARC worker
After=network.target postgresql.service
Requires=postgresql.service

[Service]
User=arc
Group=arc
WorkingDirectory=/opt/arc/app
EnvironmentFile=/opt/arc/app/.env
ExecStart=/opt/arc/app/.venv/bin/python -m arc.worker
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/arc/storage
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now arc-web arc-worker
```

Worker обязателен: без него не создаются резервные копии, не выполняется антивирусное
сканирование, не запускаются сборки и не очищаются старые данные. Панель показывает
состояние обработчика на страницах «Резервные копии» и «Очередь задач».

## 6. nginx и HTTPS

```nginx
server {
    listen 443 ssl http2;
    server_name arc.example.org;

    ssl_certificate     /etc/letsencrypt/live/arc.example.org/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/arc.example.org/privkey.pem;

    client_max_body_size 520m;   # чуть больше MAX_UPLOAD_MB

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

Если файлы должен отдавать nginx, включите `USE_X_ACCEL_REDIRECT=true` и добавьте
`location /arc-internal/ { internal; alias /opt/arc/storage/; }` (ARC отдаёт заголовок
`X-Accel-Redirect: /arc-internal/<ключ-файла>`; ответы с Range в этом режиме отдаёт
Python). В среде разработки этот режим не проверялся.

Не забудьте `TRUSTED_PROXIES=127.0.0.1` — иначе ARC будет игнорировать
`X-Forwarded-*` и видеть IP прокси.

## 7. Обновление

```bash
sudo systemctl stop arc-web arc-worker
sudo -u arc git -C /opt/arc/app pull
sudo -u arc /opt/arc/app/.venv/bin/pip install -e /opt/arc/app
sudo -u arc bash -c 'cd /opt/arc/app && set -a && . .env && set +a && .venv/bin/alembic upgrade head'
sudo systemctl start arc-web arc-worker
```

Перед обновлением сделайте резервную копию (страница «Резервные копии») и сохраните
дамп базы данных и каталог `STORAGE_DIR`.

## 8. Проверка после установки

1. `https://arc.example.org/healthz` → `{"status":"ok"}`, `/readyz` → проверки БД и хранилища.
2. Вход владельца, настройка MFA.
3. Загрузка тестового пакета и публикация.
4. Создание резервной копии из панели — она должна появиться в списке.
5. `arc verify-audit` — цепочка аудита не нарушена.
