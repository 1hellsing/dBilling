#!/bin/sh
# Відновлення БД dBilling з резервної копії. Запускати на сервері з каталогу проєкту:
#
#   sh deploy/backup/restore.sh backups/dbilling-YYYYMMDD-HHMMSS.dump
#
# Що робить:
#   1. перевіряє, що дамп читається;
#   2. зупиняє app і worker (щоб ніхто не писав у БД і на роутери);
#   3. робить страхувальну копію поточної БД: <каталог бекапів>/pre-restore-<час>.dump;
#   4. відновлює дамп у нову БД і лише після успіху підміняє нею поточну;
#   5. збирає образ з поточного коду, застосовує міграції (якщо дамп від старішої
#      версії) і запускає сервіси.
#
# Після відновлення worker синхронізує роутери з відновленими даними.
set -eu

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo "Використання: sh deploy/backup/restore.sh <файл .dump> [-y]" >&2
    exit 2
fi
DUMP="$1"
ASSUME_YES="${2:-}"

if [ ! -f "$DUMP" ]; then
    echo "Файл не знайдено: $DUMP" >&2
    exit 1
fi
if [ ! -f docker-compose.yml ] || [ ! -f .env ]; then
    echo "Запускайте з каталогу проєкту (де docker-compose.yml і .env)." >&2
    exit 1
fi

# Файли передаються копіюванням, а не через stdin/stdout: custom-формат pg_dump
# надійно відновлюється лише з файлу, у якому можна переходити між блоками.
TMP_IN=/tmp/dbilling-restore.dump
TMP_SAFETY=/tmp/dbilling-pre-restore.dump

compose() {
    docker compose "$@"
}

say() {
    echo ">>> $*"
}

cleanup() {
    compose exec -T postgres rm -f "$TMP_IN" "$TMP_SAFETY" > /dev/null 2>&1 || true
}

say "Запускаю PostgreSQL (якщо ще не запущено)"
compose up -d --wait postgres
trap cleanup EXIT

say "Перевіряю дамп"
compose cp "$DUMP" "postgres:$TMP_IN"
if ! compose exec -T postgres pg_restore --list "$TMP_IN" > /dev/null; then
    echo "Дамп не читається pg_restore — відновлення скасовано." >&2
    exit 1
fi

if [ "$ASSUME_YES" != "-y" ]; then
    echo
    echo "Поточну БД буде ЗАМІНЕНО вмістом $DUMP."
    echo "Перед цим буде створено страхувальну копію поточної БД."
    echo "Після запуску роутери буде приведено до стану з копії: хости, додані пізніше,"
    echo "втратять доступ, зміни після копії буде скасовано."
    printf "Продовжити? Введіть yes: "
    read -r answer
    if [ "$answer" != "yes" ]; then
        echo "Скасовано."
        exit 1
    fi
fi

say "Зупиняю app і worker"
compose stop app worker

BACKUP_DIR=$(sed -n 's/^DBL_BACKUP_DIR=//p' .env | tail -n 1)
BACKUP_DIR="${BACKUP_DIR:-./backups}"
mkdir -p "$BACKUP_DIR"
SAFETY="$BACKUP_DIR/pre-restore-$(date +%Y%m%d-%H%M%S).dump"
say "Страхувальна копія поточної БД: $SAFETY"
compose exec -T postgres sh -c "pg_dump -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" --format=custom --file=$TMP_SAFETY"
compose cp "postgres:$TMP_SAFETY" "$SAFETY"
chmod 600 "$SAFETY"

say "Відновлюю $DUMP"
# Дамп відновлюється в НОВУ порожню БД і лише після успіху підміняє поточну.
# (pg_restore --clean у наявну БД лишив би таблиці новішої версії, яких немає в дампі,
# і наступне оновлення зламалося б на «таблиця вже існує».)
if ! compose exec -T -e TMP_IN="$TMP_IN" postgres sh -s <<'IN_CONTAINER'
set -eu
NEW="${POSTGRES_DB}_restore"
OLD="${POSTGRES_DB}_before_restore"
admin() {
    psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d postgres -c "$1"
}
admin "DROP DATABASE IF EXISTS \"$NEW\""
admin "CREATE DATABASE \"$NEW\" OWNER \"$POSTGRES_USER\""
if ! pg_restore -U "$POSTGRES_USER" -d "$NEW" --no-owner --single-transaction --exit-on-error "$TMP_IN"; then
    admin "DROP DATABASE IF EXISTS \"$NEW\""
    exit 1
fi
admin "DROP DATABASE IF EXISTS \"$OLD\""
admin "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$POSTGRES_DB' AND pid <> pg_backend_pid()" > /dev/null
admin "ALTER DATABASE \"$POSTGRES_DB\" RENAME TO \"$OLD\""
admin "ALTER DATABASE \"$NEW\" RENAME TO \"$POSTGRES_DB\""
admin "DROP DATABASE \"$OLD\""
IN_CONTAINER
then
    echo "Відновлення не вдалося; поточну БД не змінено." >&2
    echo "app і worker зупинені. Запустити як було: docker compose up -d" >&2
    exit 1
fi

say "Збираю образ, застосовую міграції і запускаю сервіси"
# --build: образ має відповідати поточному коду (важливо при відкаті на старішу версію).
compose up -d --build

say "Готово. Перевірте сторінку «Стан» і журнал подій."
echo "Якщо щось не так — так само відновіть страхувальну копію: $SAFETY"
