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

## Вхід через AD

1. Покладіть CA AD CS у `deploy/ldap/ca.crt` (див. [README там](deploy/ldap/README.md)).
2. Заповніть у `.env` блок `DBL_LDAP_*` (контролери домену, base DN, сервісний акаунт з правом лише читання).
3. Перезапустіть: `docker compose up -d`.
4. Перевірте вхід і групи свого облікового запису (пароль не відображається і не логується):

   ```sh
   docker compose exec app dbilling ldap-test
   ```

5. Задайте групу адміністраторів (далі ролі можна змінювати в інтерфейсі, «Ролі AD»):

   ```sh
   docker compose exec app dbilling roles add "CN=dBilling-Admins,OU=Groups,DC=corp,DC=local" admin --check
   docker compose exec app dbilling roles add "CN=dBilling-Viewers,OU=Groups,DC=corp,DC=local" viewer --check
   docker compose exec app dbilling roles list
   ```

Ролі визначаються при вході з урахуванням вкладених груп: admin-група важливіша за viewer. Сесія діє 12 годин від входу, після чого потрібен повторний вхід.

### Break-glass адміністратор

Локальний обліковий запис на випадок недоступності AD. Вимкнений, поки не задано хеш:

```sh
docker compose run --rm --no-deps --build app dbilling hash-password
```

Вставте результат у `DBL_LOCAL_ADMIN_PASSWORD_HASH` у `.env` і виконайте `docker compose up -d`. Кожен його вхід потрапляє в журнал. Щоб вимкнути — очистіть хеш.

## Підключення MikroTik

dBilling працює з RouterOS 7 через REST API (HTTPS). На роутері:

```
# Група з мінімальними правами і окремий користувач для dBilling
/user group add name=dbilling policy=read,write,api,rest-api
/user add name=dbilling group=dbilling password=<пароль> address=<IP сервера dBilling>/32

# HTTPS (www-ssl) з сертифікатом, доступ лише з сервера dBilling
/ip service set www-ssl certificate=<сертифікат> disabled=no address=<IP сервера dBilling>/32

# Правило-якір у mangle: правила dBilling ставитимуться одразу після нього
/ip firewall mangle add chain=prerouting action=passthrough comment=dbl:anchor
```

Далі в інтерфейсі: «Роутери» → «Додати роутер» → «Перевірити підключення» → «Імпортувати з роутера» (DHCP-сервери: тут же задається діапазон автопризначення для кожного) → «Додати ISP».

Щоб IP отримували лише хости dBilling, переведіть DHCP-сервер у режим лише статичних lease:

```
/ip dhcp-server set <ім'я> address-pool=static-only
```

Підмережу і шлюз dBilling бере з `/ip dhcp-server network` (за адресою роутера на інтерфейсі сервера), а якщо network немає — з `/ip address` цього інтерфейсу.

Кнопка «Хости без IP» у формі хоста показує MAC-адреси, які просили IP у DHCP-серверів dBilling, але не отримали його (немає ні хоста в dBilling, ні lease на роутері). dBilling читає їх з логу роутера (`/log`), тому треба журналювати тему `dhcp,debug`. Буфер у пам'яті не зношує flash:

```
/system logging action add name=DHCP target=memory memory-lines=1000
/system logging add topics=dhcp,debug,!packet,!state action=DHCP
```

Підходить і дія з `target=disk`: `/log` показує найновіші записи з неї. Пристрої, що надсилають client-id не на основі MAC (DUID), у список не потрапляють.

### Синхронізація

Увімкнений роутер синхронізується фоновим процесом: за кілька секунд після зміни в dBilling і повністю раз на інтервал «Повна перевірка роутерів» (за замовчуванням 300 с). Цей інтервал, повтори після помилок (30 с, далі вдвічі довше, до 600 с) і таймаут задаються в «Налаштування» → «Синхронізація з MikroTik». Кожна перевірка — кілька запитів REST API, і MikroTik записує кожен у лог як вхід і вихід, тож більший інтервал означає менше записів. dBilling змінює лише свої об'єкти (comment `dbl:<id>:...`), а розбіжності на них виправляє автоматично й записує в журнал (`drift.corrected`).

- Роутер, який ще не треба чіпати, вимкніть у його налаштуваннях («Роутер увімкнено») — тоді на нього нічого не пишеться.
- Чужі записи з IP чи MAC хоста (наприклад, від Ubilling) dBilling не змінює: синхронізація такого хоста завершується помилкою з їхнім переліком. Приберіть їх на роутері вручну — наступна перевірка все виправить. Перелік видно в картці хоста → «Записи на роутері».
- Стан — на сторінці роутера (кнопка «Синхронізувати зараз») і на головній сторінці; у списку хостів — фільтр «Синхронізація: помилка».
- Після вимкнення хоста dBilling скидає його відкриті з'єднання скриптом через `/rest/execute`. Якщо в журналі біля операції `conntrack` є помилка — групі користувача dBilling на роутері бракує прав на виконання скриптів.

- Сертифікат роутера перевіряється. Якщо його підписано AD CS, вставте CA у полі «CA-сертифікат». Ім'я чи IP в адресі мають збігатися з сертифікатом.
- Пароль роутера зберігається в БД зашифрованим ключем, похідним від `DBL_SECRET_KEY`. **Не змінюйте `DBL_SECRET_KEY`** і зберігайте копію `.env` разом із бекапами: без нього паролі роутерів доведеться вводити заново.

### Заплановані дії

У картці хоста («Заплановані дії» → «Запланувати») можна вимкнути чи увімкнути хост у заданий час або через N хвилин / годин / днів, з приміткою. Час — у часовому поясі `DBL_TIMEZONE` (за замовчуванням `Europe/Kyiv`). Фоновий процес перевіряє дії кожні 10 секунд і виконує їх від імені `scheduler`; далі зміна йде на роутер звичайною синхронізацією. Загальний список — пункт меню «Заплановані»; у списку хостів — фільтр «Стан: із запланованими діями» і позначка ⏱. Архівування хоста скасовує його заплановані дії.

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

Логи застосунку — JSON, один запис на рядок.

### Graylog

Налаштовується в інтерфейсі: «Логування» (лише адміністратори). Підтримуються GELF (UDP/TCP) і Syslog RFC 5424 (UDP/TCP), можна обидва одночасно. Кнопка «Надіслати тестове повідомлення» перевіряє налаштування до збереження.

- Події журналу відправляються завжди, технічні логи — від вибраного рівня (за замовчуванням WARNING).
- Поля подій: `actor`, `actor_role`, `actor_ip`, `action`, `object_type`, `object_id`, `object_label`, `result`, `details`, а також `kind=audit`, `process` (web / worker). У GELF вони мають префікс `_`, у Syslog — structured data `[dbilling@32473 ...]`.
- TCP-input GELF у Graylog: розділювач — нульовий байт (типово). Syslog TCP: розділювач — новий рядок.
- Якщо Graylog недоступний, повідомлення відкидаються (у БД журнал лишається повним), а в лог контейнера раз на хвилину пишеться попередження.

### Термін зберігання журналу

Там само, «Зберігати журнал, днів» (0 — безстроково). Фоновий процес раз на годину видаляє старіші події і записує в журнал, скільки видалено.

## Розробка

Потрібен [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Більшість тестів працює на SQLite у пам'яті. Тести з позначкою `postgres` (міграції, специфічні для PostgreSQL запити) виконуються лише за наявності тестової БД, інакше пропускаються. На сервері їх зручно запускати в окремих контейнерах, не чіпаючи робочу БД:

```sh
docker compose -f docker-compose.test.yml run --rm --build tests
docker compose -f docker-compose.test.yml down -v
```

Або з власною тестовою БД (ім'я має містити `test`, її схему буде очищено):

```sh
DBL_TEST_DATABASE_URL=postgresql+psycopg://user:pass@host:5432/dbilling_test uv run pytest
```

Нова міграція після зміни моделей:

```sh
uv run alembic revision --autogenerate -m "опис"
```
