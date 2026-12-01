# dBilling

Внутрішній веб-сервіс для керування доступом ПК в інтернет через MikroTik (RouterOS 7): DHCP lease, ARP, address-list, обмеження швидкості (simple queue / PCQ), маршрутизація через ISP (mangle). Замінює Ubilling.

Вимоги та архітектура: [docs/SPEC.md](docs/SPEC.md).

## Склад

| Сервіс | Призначення |
|---|---|
| `nginx` | TLS (сертифікат AD CS), єдина точка входу, порти 80/443 |
| `app` | веб-інтерфейс (FastAPI + Jinja2) |
| `worker` | фонові задачі: синхронізація з MikroTik, заплановані дії |
| `migrate` | одноразово застосовує міграції БД перед стартом `app` і `worker` |
| `postgres` | PostgreSQL 17, доступна лише у внутрішній мережі compose |
| `backup` | щоденний `pg_dump` у `./backups` |

## Розгортання (CentOS Stream 10)

### 1. Docker CE

```sh
sudo dnf -y install dnf-plugins-core git
sudo dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
```

### 2. Код і конфігурація

```sh
sudo mkdir -p /opt/dbilling && sudo chown "$USER" /opt/dbilling
git clone <репозиторій> /opt/dbilling
cd /opt/dbilling
cp .env.example .env
chmod 600 .env
```

Заповніть у `.env`:
- `DBL_DB_PASSWORD` — `openssl rand -hex 24`
- `DBL_SECRET_KEY` — `openssl rand -hex 32`

### 3. Сертифікат

Покладіть `server.crt` (сертифікат + проміжні CA) і `server.key` у `deploy/nginx/certs/` (див. [README там](deploy/nginx/certs/README.md)).

### 4. Запуск

```sh
mkdir -p backups
docker compose up -d --build
docker compose ps
```

Перевірка: `https://<ім'я сервера>/` показує стан БД і фонового процесу, `https://<ім'я сервера>/healthz` повертає JSON.

### 5. Firewall

```sh
sudo firewall-cmd --permanent --add-service=http --add-service=https
sudo firewall-cmd --reload
```

## Оновлення

```sh
cd /opt/dbilling
git pull
docker compose up -d --build
```

Міграції БД застосовуються автоматично (сервіс `migrate`).

## Резервні копії

Створюються щодня о `DBL_BACKUP_TIME` у `DBL_BACKUP_DIR` (за замовчуванням `./backups`), старші за `DBL_BACKUP_KEEP_DAYS` днів видаляються. Каталог варто додатково копіювати на інший сервер.

Відновлення:

```sh
docker compose stop app worker
docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < backups/dbilling-YYYYMMDD-HHMMSS.dump
docker compose start app worker
```

## Логи

```sh
docker compose logs -f app worker
```

Логи застосунку — JSON, один запис на рядок. Відправка в Graylog (GELF / Syslog) налаштовується в інтерфейсі (етап 3).

## Розробка

Потрібен [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Тести з позначкою `postgres` (міграції, запис у БД) виконуються лише за наявності тестової БД, інакше пропускаються. Ім'я БД має містити `test`, її схему буде очищено:

```sh
DBL_TEST_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/dbilling_test uv run pytest
```

Нова міграція після зміни моделей:

```sh
uv run alembic revision --autogenerate -m "опис"
```
