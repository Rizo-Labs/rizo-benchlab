#!/usr/bin/env bash
# Return a native installation to the previously installed release, optionally restoring a database backup.
#   sudo deploy/linux/rollback-server.sh [--restore /var/lib/benchlab/backups/pre-upgrade-<version>-<stamp>.db]
# Restoring is required when the newer release migrated the schema (the older release refuses a newer schema).
set -euo pipefail
RESTORE=""
case "${1:-}" in "") ;; --restore) RESTORE=${2:?backup file}; ;; *) echo "usage: rollback-server.sh [--restore FILE]" >&2; exit 2 ;; esac
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
PREV=$(cat /opt/rizo-benchlab/previous 2>/dev/null || true)
[ -n "$PREV" ] && [ -d "$PREV" ] || { echo "no previous release recorded" >&2; exit 1; }
CUR=$(readlink /opt/rizo-benchlab/current)
systemctl stop benchlab.service
if [ -n "$RESTORE" ]; then
  [ -s "$RESTORE" ] || { echo "backup $RESTORE not found" >&2; exit 1; }
  sqlite3 "$RESTORE" 'PRAGMA integrity_check;' | grep -qx ok || { echo "backup failed its integrity check" >&2; exit 1; }
  install -m 0600 -o benchlab -g benchlab /var/lib/benchlab/benchlab.db /var/lib/benchlab/backups/before-rollback-$(date +%Y%m%d%H%M%S).db
  rm -f /var/lib/benchlab/benchlab.db-wal /var/lib/benchlab/benchlab.db-shm
  install -m 0600 -o benchlab -g benchlab "$RESTORE" /var/lib/benchlab/benchlab.db
fi
ln -sfn "$PREV" /opt/rizo-benchlab/current.new && mv -T /opt/rizo-benchlab/current.new /opt/rizo-benchlab/current
echo "$CUR" > /opt/rizo-benchlab/previous
systemctl start benchlab.service
echo "rolled back to $PREV"
