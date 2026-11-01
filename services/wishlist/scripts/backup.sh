#!/usr/bin/env bash
# Wishlist backup — consistent SQLite backup + uploads, 14-day retention.
# Usage: ./backup.sh
# Safe to run while the container is running (SQLite online backup API).
set -euo pipefail

SOURCE_DIR="/mnt/monarch/appdata/wishlist"
DB="${SOURCE_DIR}/data/prod.db"
UPLOADS="${SOURCE_DIR}/uploads"
BACKUP_ROOT="/hive/backups/wishlist"
RETENTION_DAYS=14
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="${BACKUP_ROOT}/${STAMP}"

umask 077

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

if [[ ! -f "$DB" ]]; then
  log "ERROR: database not found: $DB"
  exit 1
fi

if ! command -v sqlite3 >/dev/null 2>&1; then
  log "ERROR: sqlite3 is required on the host"
  exit 1
fi

mkdir -p "$BACKUP_ROOT"
exec 9>"${BACKUP_ROOT}/.backup.lock"
if ! flock -n 9; then
  log "ERROR: another backup is already running"
  exit 1
fi

mkdir -p "$DEST"
log "Starting backup to $DEST"

# SQLite online backup: consistent even while the app is writing.
sqlite3 "$DB" ".backup '${DEST}/prod.db'"
INTEGRITY="$(sqlite3 "${DEST}/prod.db" 'PRAGMA integrity_check;')"
if [[ "$INTEGRITY" != "ok" ]]; then
  log "ERROR: restored database failed integrity_check: $INTEGRITY"
  rm -rf "$DEST"
  exit 1
fi

if [[ -d "$UPLOADS" ]]; then
  cp -a "$UPLOADS" "${DEST}/uploads"
else
  mkdir -p "${DEST}/uploads"
fi

{
  echo "timestamp=${STAMP}"
  echo "source=${SOURCE_DIR}"
  echo "database_sha256=$(sha256sum "${DEST}/prod.db" | awk '{print $1}')"
  echo "image=$(docker inspect --format '{{.Config.Image}}' wishlist 2>/dev/null || echo unknown)"
  echo "image_id=$(docker inspect --format '{{.Image}}' wishlist 2>/dev/null || echo unknown)"
} > "${DEST}/manifest.txt"

chmod -R go-rwx "$DEST"
log "Backup complete: $(du -sh "$DEST" | awk '{print $1}')"

# Prune old backups (backup directory only).
find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' -mtime +"$RETENTION_DAYS" -print0 \
  | while IFS= read -r -d '' old; do
      log "Pruning $old"
      rm -rf "$old"
    done
