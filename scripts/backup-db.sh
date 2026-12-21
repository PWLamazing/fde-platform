#!/usr/bin/env bash
# FDE Production PostgreSQL Backup Script (with SHA256 & 14-copy retention)
# Usage: ./scripts/backup-db.sh [backup_dir]
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"
backup_dir="${1:-$repo_root/backups}"
keep_count="${FDE_BACKUP_KEEP:-14}"
ts="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$backup_dir"
out_file="$backup_dir/fde_control-${ts}.sql.gz"

echo "[backup] Dumping PostgreSQL database 'fde_control' -> $out_file"
docker compose -f "$repo_root/docker-compose.yml" exec -T fde-db \
  pg_dump -U postgres --clean --if-exists --no-owner fde_control \
  | gzip -9 > "$out_file"

if [ ! -s "$out_file" ]; then
  rm -f "$out_file"
  echo "[backup] ERROR: Backup file is empty!" >&2
  exit 1
fi

sha256sum "$out_file" > "${out_file}.sha256"
echo "[backup] OK: $(du -h "$out_file" | cut -f1)  SHA256=$(cut -d' ' -f1 "${out_file}.sha256")"

# Rolling retention: keep newest $keep_count backups
ls -1t "$backup_dir"/fde_control-*.sql.gz 2>/dev/null | tail -n +"$((keep_count + 1))" | while read -r old; do
  rm -f "$old" "${old}.sha256"
  echo "[backup] Pruned old backup: $(basename "$old")"
done
