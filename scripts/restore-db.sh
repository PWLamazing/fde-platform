#!/usr/bin/env bash
# FDE Production PostgreSQL Restore Script (verifies SHA256 before restoring)
# Usage: ./scripts/restore-db.sh <backup.sql.gz> [--yes]
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <path/to/fde_control-YYYYMMDD-HHMMSS.sql.gz> [--yes]" >&2
  exit 2
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"
backup_file="$1"
auto_yes="${2:-}"

if [ ! -f "$backup_file" ]; then
  echo "[restore] ERROR: File not found: $backup_file" >&2
  exit 1
fi

if [ -f "${backup_file}.sha256" ]; then
  echo "[restore] Verifying SHA256 checksum..."
  (cd "$(dirname "$backup_file")" && sha256sum -c "$(basename "${backup_file}.sha256")")
fi

if [ "$auto_yes" != "--yes" ]; then
  printf 'WARNING: This will overwrite database fde_control using %s. Continue? [y/N]: ' "$backup_file"
  read -r ans
  if [ "$ans" != "y" ] && [ "$ans" != "Y" ]; then
    echo "[restore] Aborted."
    exit 0
  fi
fi

echo "[restore] Restoring database fde_control..."
gunzip -c "$backup_file" | docker compose -f "$repo_root/docker-compose.yml" exec -T fde-db \
  psql -v ON_ERROR_STOP=1 -U postgres -d fde_control >/dev/null

echo "[restore] Re-applying idempotent grants..."
docker compose -f "$repo_root/docker-compose.yml" run --rm --no-deps fde-schema

echo "[restore] OK: Restore completed successfully."
