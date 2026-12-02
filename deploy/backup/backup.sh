#!/bin/sh
# Резервні копії dBilling (виконується в контейнері backup).
#
#   backup.sh        — щодня о BACKUP_TIME (HH:MM, час сервера), зберігати BACKUP_KEEP_DAYS днів;
#   backup.sh now    — одна копія зараз (наприклад, перед оновленням):
#                      docker compose exec backup sh /backup.sh now
#
# Кожна копія — два файли з однаковою позначкою часу:
#   dbilling-YYYYMMDD-HHMMSS.dump        — pg_dump (custom format), перевірений pg_restore --list;
#   dbilling-config-YYYYMMDD-HHMMSS.tgz  — .env і сертифікати (без них дамп не відновити повністю:
#                                          паролі роутерів зашифровані ключем з DBL_SECRET_KEY).
# Обидва містять секрети: права 0600, власник — власник каталогу копій на хості.
# Стан останньої спроби — у .status (без секретів), його показує сторінка «Стан».
set -eu

BACKUP_TIME="${BACKUP_TIME:-02:30}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
BACKUP_DIR="${BACKUP_DIR:-/backups}"
CONFIG_DIR="${CONFIG_DIR:-/config}"
STATUS="${BACKUP_DIR}/.status"

log() {
    echo "$(date '+%Y-%m-%dT%H:%M:%S%z') backup: $*"
}

write_status() {
    # key=value; атомарна заміна, щоб веб-інтерфейс не прочитав половину файлу.
    tmp="${STATUS}.tmp"
    {
        echo "time=$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        echo "result=$1"
        echo "file=$2"
        echo "message=$3"
    } > "$tmp"
    chmod 644 "$tmp"
    mv "$tmp" "$STATUS"
}

seconds_until_next_run() {
    now=$(date +%s)
    target=$(date -d "$(date +%Y-%m-%d) ${BACKUP_TIME}:00" +%s)
    if [ "$target" -le "$now" ]; then
        target=$((target + 86400))
    fi
    echo $((target - now))
}

backup_config() {
    archive="$1"
    # Лише те, що змонтовано; відсутній каталог (наприклад, без LDAP) не помилка.
    set --
    for item in env nginx-certs ldap; do
        [ -e "${CONFIG_DIR}/${item}" ] && set -- "$@" "$item"
    done
    if [ "$#" -eq 0 ]; then
        log "конфігурацію не змонтовано, пропускаю архів конфігурації"
        return 0
    fi
    tar -czf "${archive}.tmp" -C "$CONFIG_DIR" "$@"
    mv "${archive}.tmp" "$archive"
}

run_backup() {
    umask 077
    stamp=$(date +%Y%m%d-%H%M%S)
    dump="${BACKUP_DIR}/dbilling-${stamp}.dump"
    config="${BACKUP_DIR}/dbilling-config-${stamp}.tgz"
    if ! pg_dump --format=custom --file="${dump}.tmp"; then
        rm -f "${dump}.tmp"
        log "ПОМИЛКА pg_dump"
        write_status error "" "pg_dump завершився з помилкою (див. docker compose logs backup)"
        return 1
    fi
    # Дамп, який не читається, гірший за відсутній: про нього ніхто не знає до відновлення.
    if ! pg_restore --list "${dump}.tmp" > /dev/null; then
        rm -f "${dump}.tmp"
        log "ПОМИЛКА: дамп не читається pg_restore"
        write_status error "" "дамп пошкоджений (pg_restore --list)"
        return 1
    fi
    mv "${dump}.tmp" "$dump"
    if ! backup_config "$config"; then
        rm -f "${config}.tmp"
        log "ПОМИЛКА архіву конфігурації"
        write_status error "$(basename "$dump")" "дамп створено, але архів конфігурації — ні"
        return 1
    fi
    # Власник — той, хто створив каталог копій на хості (щоб копіювати їх без sudo); права 0600.
    owner=$(stat -c '%u:%g' "$BACKUP_DIR")
    for f in "$dump" "$config"; do
        [ -f "$f" ] && chown "$owner" "$f" 2>/dev/null || true
    done
    size=$(du -h "$dump" | cut -f1)
    log "створено ${dump} (${size})"
    write_status ok "$(basename "$dump")" "$size"
    find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'dbilling-*.dump' -o -name 'dbilling-config-*.tgz' \) \
        -mtime "+${BACKUP_KEEP_DAYS}" -print -delete
}

if [ "${1:-}" = "now" ]; then
    run_backup
    exit $?
fi

log "старт; щодня о ${BACKUP_TIME}, зберігати ${BACKUP_KEEP_DAYS} дн."
while true; do
    sleep "$(seconds_until_next_run)"
    run_backup || true
done
