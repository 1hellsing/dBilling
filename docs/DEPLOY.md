# Розгортання і обслуговування dBilling

Інструкція для CentOS Stream 10: встановлення, оновлення, резервні копії, відновлення
(у тому числі на новому сервері) і перевірка на тестовому стенді.
Налаштування AD, MikroTik і Graylog — у [README](../README.md).

Усі команди — з каталогу проєкту (`/opt/dbilling`), якщо не сказано інше.

## 1. Вимоги

- CentOS Stream 10, 2 vCPU, 2–4 ГБ RAM, 20 ГБ диска (+ місце під резервні копії).
- DNS-ім'я сервера і сертифікат AD CS для нього (`.crt` з ланцюжком + `.key`).
- Синхронізація часу (`chronyd`, увімкнена в CentOS за замовчуванням). Від точного часу залежать
  TLS, LDAPS і заплановані дії: `timedatectl` має показувати `System clock synchronized: yes`.
- Мережевий доступ із сервера:
  - до контролерів домену — TCP 636 (LDAPS);
  - до роутерів MikroTik — порт `www-ssl` (REST API, типово 443);
  - до Graylog — порти GELF / Syslog, якщо налаштовано.
- До сервера: HTTPS-порт (`DBL_HTTPS_PORT`, наприклад 50443) з мереж адміністраторів.

## 2. Встановлення

### 2.1. Docker CE

```sh
sudo dnf -y install dnf-plugins-core git
sudo dnf config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
# Щоб запускати docker без sudo (після цього перелогіньтесь). Група docker = права root.
sudo usermod -aG docker "$USER"
```

Docker запускається разом із системою, а контейнери dBilling — разом із Docker
(`restart: unless-stopped`), тому після перезавантаження сервера все піднімається саме.

### 2.2. Код і конфігурація

```sh
sudo mkdir -p /opt/dbilling && sudo chown "$USER" /opt/dbilling
git clone <репозиторій> /opt/dbilling
cd /opt/dbilling
cp .env.example .env
chmod 600 .env
mkdir -p backups
```

У `.env` обов'язково:

| Змінна | Значення |
|---|---|
| `DBL_DB_PASSWORD` | `openssl rand -hex 24` |
| `DBL_SECRET_KEY` | `openssl rand -hex 32`. **Ніколи не змінюйте** після запуску: ним зашифровані паролі роутерів |
| `DBL_HTTPS_PORT` | зовнішній HTTPS-порт, наприклад `50443` |
| `DBL_LDAP_*` | див. «Вхід через AD» у README |

Решта має робочі значення за замовчуванням.

### 2.3. Сертифікати

- `deploy/nginx/certs/server.crt` і `server.key` — сертифікат сервера ([докладніше](../deploy/nginx/certs/README.md));
- `deploy/ldap/ca.crt` — CA AD CS для LDAPS ([докладніше](../deploy/ldap/README.md)).

### 2.4. Запуск

```sh
docker compose up -d --build
docker compose ps
```

Усі сервіси мають бути `running` (`migrate` — `exited (0)`: він лише застосовує міграції).
Відкрийте `https://<ім'я сервера>:<DBL_HTTPS_PORT>/`; `/healthz` повертає JSON зі станом.

### 2.5. Firewall

```sh
sudo firewall-cmd --permanent --add-port=50443/tcp   # ваш DBL_HTTPS_PORT
sudo firewall-cmd --reload
```

Docker публікує порти через власні правила, тож firewalld може їх не обмежувати.
Доступ до порту dBilling обмежуйте ще й на мережевому обладнанні.

### 2.6. Перший вхід

1. Перевірте AD: `docker compose exec app dbilling ldap-test`.
2. Додайте групу адміністраторів: `docker compose exec app dbilling roles add "<DN групи>" admin --check`.
3. Задайте break-glass адміністратора (README, «Break-glass адміністратор») — на випадок недоступності AD.
4. Увійдіть, додайте роутер (README, «Підключення MikroTik»).

## 3. Оновлення

```sh
cd /opt/dbilling
docker compose exec backup sh /backup.sh now   # копія перед оновленням
git pull
docker compose up -d --build
docker compose ps
docker image prune -f                          # прибрати старі образи
```

Міграції БД застосовуються автоматично (сервіс `migrate`) перед стартом `app` і `worker`.
Версія показана внизу кожної сторінки.

### Відкат

Міграції змінюють БД, тому повернення до старої версії — це старий код **разом із** копією БД,
зробленою перед оновленням:

```sh
git log --oneline            # знайдіть коміт, з якого оновлювались
git checkout <коміт>
sh deploy/backup/restore.sh backups/dbilling-<копія перед оновленням>.dump
```

Скрипт збирає образ із поточного (старого) коду, тож міграції нової версії не застосуються.

Повернутися на актуальну версію: `git checkout main && git pull && docker compose up -d --build`.

## 4. Резервні копії

Сервіс `backup` щодня о `DBL_BACKUP_TIME` (час сервера, типово 02:30) створює в `DBL_BACKUP_DIR`
(типово `./backups`) пару файлів:

| Файл | Що всередині |
|---|---|
| `dbilling-YYYYMMDD-HHMMSS.dump` | уся БД (`pg_dump`, custom format); після створення перевіряється `pg_restore --list` |
| `dbilling-config-YYYYMMDD-HHMMSS.tgz` | `.env` і сертифікати (`deploy/nginx/certs`, `deploy/ldap`) |

- Копії старші за `DBL_BACKUP_KEEP_DAYS` днів (типово 14) видаляються.
- **Файли містять секрети** (`DBL_SECRET_KEY`, паролі БД і LDAP, ключ сертифіката): права 0600,
  власник — власник каталогу `backups` на хості. Зберігайте їх так само обережно, як `.env`.
- Без `.env` з тим самим `DBL_SECRET_KEY` дамп відновиться, але паролі роутерів доведеться ввести заново.
- Стан копій — на сторінці «Стан»: дата й розмір останньої, кількість, помилка останньої спроби.
  Якщо копія старша за 26 годин — «застаріла».
- Копія вручну: `docker compose exec backup sh /backup.sh now`.
- Журнал сервісу: `docker compose logs backup`.

### Копія на інший сервер

Копії на тому ж диску не захищають від втрати сервера. Приклад щоденного копіювання з іншої
машини (cron користувача з SSH-ключем, о 03:30 — після створення копії):

```sh
30 3 * * * rsync -a --delete /opt/dbilling/backups/ backup-host:/srv/backups/dbilling/
```

`--delete` синхронізує і видалення старих копій; приберіть його, якщо на іншому сервері
копії мають зберігатися довше.

## 5. Відновлення

### 5.1. На тому самому сервері

```sh
sh deploy/backup/restore.sh backups/dbilling-YYYYMMDD-HHMMSS.dump
```

Скрипт:
1. перевіряє, що дамп читається;
2. просить підтвердження (`yes`);
3. зупиняє `app` і `worker`;
4. зберігає поточну БД у `backups/pre-restore-<час>.dump` (її ротація не видаляє);
5. відновлює дамп у нову порожню БД і лише після успіху підміняє нею поточну — при помилці поточна БД лишається як була;
6. збирає образ з поточного коду, застосовує міграції (якщо копія від старішої версії) і запускає сервіси.

> **Увага: роутери приводяться до стану з копії.** Після відновлення worker синхронізує роутери
> з відновленими даними: хости, додані після створення копії, зникнуть з роутерів (втратять
> доступ), а зміни, зроблені після копії, буде скасовано. Тому відновлюйте найсвіжішу копію,
> а після відновлення перевірте журнал подій і список хостів.

### 5.2. На новому сервері (сервер втрачено)

1. Встановіть Docker (розділ 2.1) і склонуйте код (2.2, без `cp .env.example`).
2. Розпакуйте архів конфігурації тієї ж дати, що й дамп:

   ```sh
   cd /opt/dbilling
   mkdir -p /tmp/dbl-config
   tar -xzf dbilling-config-YYYYMMDD-HHMMSS.tgz -C /tmp/dbl-config
   install -m 600 /tmp/dbl-config/env .env
   cp -a /tmp/dbl-config/nginx-certs/. deploy/nginx/certs/
   cp -a /tmp/dbl-config/ldap/. deploy/ldap/
   rm -rf /tmp/dbl-config
   ```

   Якщо в нового сервера інше ім'я — потрібен новий сертифікат (2.3).
3. Покладіть дамп у `backups/` і відновіть:

   ```sh
   mkdir -p backups
   cp dbilling-YYYYMMDD-HHMMSS.dump backups/
   sh deploy/backup/restore.sh backups/dbilling-YYYYMMDD-HHMMSS.dump
   ```

4. Налаштуйте firewall (2.5). Якщо змінилась IP-адреса сервера — оновіть на роутерах
   `address=` користувача dBilling і `www-ssl` (README, «Підключення MikroTik»).
5. Перевірте сторінку «Стан», вхід через AD і синхронізацію роутерів.

## 6. Перевірка на тестовому стенді

Перед першим запуском у роботу і після великих оновлень пройдіть на тестовому сервері:

- [ ] Встановлення з нуля за розділом 2; `docker compose ps` — усе `running`, сторінка «Стан» — БД і фоновий процес працюють.
- [ ] Вхід через AD адміністратором і переглядачем; переглядач не бачить кнопок змін.
- [ ] Break-glass вхід працює, подія є в журналі.
- [ ] Тестовий роутер: перевірка підключення, імпорт DHCP-серверів, ISP.
- [ ] Хост: створення, зміна IP, вимкнення / увімкнення (на роутері зникає / з'являється в `ALLOW`), архів.
- [ ] Заплановане вимкнення через 1 хв виконується, у журналі — «за розкладом».
- [ ] Запланована зміна швидкості виконується: на роутері змінюється черга хоста.
- [ ] Хост «без виходу в інтернет»: IP у `NO-INTERNET-ACCESS` і не в `ALLOW`, черги немає, інтернету немає, з ПК до пристрою доступ є.
- [ ] «Невідповідності»: пристрій з ручним lease видно з чергою й записом `ALLOW`; «Внести в БД» відкриває заповнену форму; «Видалити» на іншому тестовому пристрої прибирає його lease, чергу й запис `ALLOW`, а `internal_networks` і правила dBilling лишаються.
- [ ] Примусовий перезапис: створіть вручну lease, simple queue і запис у `ALLOW` для тестового ПК, додайте хост з тим самим MAC/IP і галочкою — чужі lease і черга замінені на `dbl:`, запис `ALLOW` той самий, але з comment `dbl:`, інтернет на ПК не переривався.
- [ ] Події надходять у Graylog (кнопка «Надіслати тестове повідомлення»).
- [ ] `docker compose exec backup sh /backup.sh now` — на сторінці «Стан» з'являється нова копія.
- [ ] Відновлення: змініть щось, відновіть копію (5.1), зміна зникла; `pre-restore-*.dump` створено.
- [ ] Відновлення на «новому сервері» (5.2) з архіву конфігурації: паролі роутерів працюють без повторного введення.
- [ ] `sudo reboot` — після перезавантаження все піднялось само.

## 7. Обслуговування

- Логи: `docker compose logs -f app worker` (обмежені: 5 файлів по 10 МБ на контейнер).
- Місце на диску: `df -h /opt/dbilling /var/lib/docker`, `docker system df`.
- Після оновлень: `docker image prune -f`.
- Стан і помилки синхронізації — сторінка «Стан» і журнал подій (фільтр «Результат: помилка»).
