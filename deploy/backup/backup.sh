#!/bin/sh
# Щоденний pg_dump о BACKUP_TIME (HH:MM, час сервера), зберігання BACKUP_KEEP_DAYS днів.
set -eu

BACKUP_TIME="${BACKUP_TIME:-02:30}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
BACKUP_DIR=/backups

log() {
    echo "$(date '+%Y-%m-%dT%H:%M:%S%z') backup: $*"
}

seconds_until_next_run() {
    now=$(date +%s)
    target=$(date -d "$(date +%Y-%m-%d) ${BACKUP_TIME}:00" +%s)
    if [ "$target" -le "$now" ]; then
        target=$((target + 86400))
    fi
    echo $((target - now))
}

run_backup() {
    file="${BACKUP_DIR}/dbilling-$(date +%Y%m%d-%H%M%S).dump"
    if pg_dump --format=custom --file="${file}.tmp"; then
        mv "${file}.tmp" "${file}"
        log "створено ${file}"
    else
        rm -f "${file}.tmp"
        log "ПОМИЛКА pg_dump"
        return 1
    fi
    find "${BACKUP_DIR}" -name 'dbilling-*.dump' -type f -mtime "+${BACKUP_KEEP_DAYS}" -print -delete
}

log "старт; щодня о ${BACKUP_TIME}, зберігати ${BACKUP_KEEP_DAYS} дн."
while true; do
    sleep "$(seconds_until_next_run)"
    run_backup || true
done
