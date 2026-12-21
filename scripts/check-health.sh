#!/usr/bin/env bash
# FDE Production Health & Readiness Inspection Script
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd -- "$script_dir/.." && pwd)"
console_origin="${FDE_CONSOLE_PUBLIC_ORIGIN:-http://127.0.0.1:${FDE_CONSOLE_PORT:-18095}}"

echo "=== 1. Docker Containers ==="
docker compose -f "$repo_root/docker-compose.yml" ps

echo ""
echo "=== 2. Console Readiness (/readyz) ==="
curl -fsS "${console_origin}/readyz"
echo ""

echo ""
echo "=== 3. Durable v2 Worker Queue Health ==="
docker compose -f "$repo_root/docker-compose.yml" exec -T fde-v2-worker \
  python3 -B -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=3).read().decode())"

echo ""
echo "=== 4. Sandbox Image Check (Python3 + Node) ==="
sandbox_img="${FDE_V2_SANDBOX_IMAGE:-fde-v2-sandbox:local}"
docker run --rm --network none --read-only "$sandbox_img" sh -c 'echo "python=$(python3 --version) node=$(node --version)"'

echo ""
echo "[OK] All production health checks passed."
