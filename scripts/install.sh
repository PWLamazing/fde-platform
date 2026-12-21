#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"
compose=(docker compose -f "$repo_root/docker-compose.yml")
check_only=false
build_flag=(--build)

while (($#)); do
    case "$1" in
        --check-only) check_only=true ;;
        --with-platform) compose+=(--profile platform) ;;
        --with-feishu) compose+=(--profile feishu) ;;
        --no-build) build_flag=() ;;
        --start) ;;
        -h|--help)
            printf '%s\n' 'Usage: ./scripts/install.sh [--check-only | --start] [--with-feishu] [--with-platform] [--no-build]'
            exit 0 ;;
        *) printf 'Unknown argument: %s\n' "$1" >&2; exit 2 ;;
    esac
    shift
done

"${compose[@]}" config --quiet
if [ "$check_only" = true ]; then
    printf 'Docker Compose configuration check passed.\n'
    exit 0
fi

if [ "${#build_flag[@]}" -gt 0 ]; then
    docker compose -f "$repo_root/docker-compose.yml" --profile sandbox build fde-v2-sandbox
fi
"${compose[@]}" up -d "${build_flag[@]}" --wait --wait-timeout 240
console_origin="${FDE_CONSOLE_PUBLIC_ORIGIN:-http://127.0.0.1:${FDE_CONSOLE_PORT:-18095}}"
printf '\n[OK] FDE is up and healthy!\n'
printf 'Web Console: %s\n' "$console_origin"
printf 'Admin User : admin\n'
printf 'Get Password: docker compose -f "%s/docker-compose.yml" exec fde-product-console cat /etc/fde/setup/admin-password\n' "$repo_root"
