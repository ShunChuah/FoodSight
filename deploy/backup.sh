#!/usr/bin/env bash
# The daily database backup on the server, run by cron at 03:00 (after the nightly update):
#   0 3 * * * bash /opt/foodsight/deploy/backup.sh > /dev/null 2>&1
# Saves the whole Postgres database into one file, foodsight_<date>.dump, in BACKUP_DIR,
# keeps the newest KEEP_DAYS days, and writes one line per run to backup.log there.
#
# To put a backup back (it replaces what is in the database):
#   docker compose exec -T postgres pg_restore -U postgres -d food_sight_db \
#       --clean --if-exists --no-owner --no-privileges < /opt/foodsight-backups/foodsight_<date>.dump
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/foodsight-backups}"
KEEP_DAYS="${KEEP_DAYS:-7}"

cd "$(dirname "$0")/.."                # the project folder, with .env and docker-compose.prod.yml
mkdir -p "$BACKUP_DIR"
exec >> "$BACKUP_DIR/backup.log" 2>&1  # everything below goes to the log

file="$BACKUP_DIR/foodsight_$(date +%F).dump"
part="$file.part"
trap 'rm -f "$part"; echo "$(date "+%F %T") backup FAILED"' ERR

# pg_dump runs inside the postgres container, with that container's user and database name.
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$part"
mv "$part" "$file"
echo "$(date "+%F %T") saved $file ($(du -h "$file" | cut -f1))"

# Delete the backups older than KEEP_DAYS days.
find "$BACKUP_DIR" -maxdepth 1 -name 'foodsight_*.dump' -mtime +"$((KEEP_DAYS - 1))" -print -delete |
    while read -r old; do echo "$(date "+%F %T") deleted $old"; done
