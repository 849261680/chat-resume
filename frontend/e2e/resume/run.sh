#!/usr/bin/env bash
# 使用已构建的前端、临时 SQLite 和独立上传目录运行回归。
set -euo pipefail
cd "$(dirname "$0")/../.."
RESUME_E2E_DIR=$(mktemp -d)
export RESUME_E2E_DIR
export NEXT_PUBLIC_API_URL=http://127.0.0.1:18080
export BASE_URL=http://127.0.0.1:13000
export FRONTEND_URL=$BASE_URL BACKEND_CORS_ORIGINS=$BASE_URL
export DATABASE_URL="sqlite:///$RESUME_E2E_DIR/test.db" UPLOAD_DIR="$RESUME_E2E_DIR/uploads"
export SECRET_KEY=isolated-resume-e2e-test-only-signing-key DEEPSEEK_API_KEY=fixture OPENAI_AGENTS_PROVIDER=deepseek
export RESUME_PARSER_PROVIDER=deepseek OPENAI_AGENTS_MODEL=deepseek-flash
export PATH="$PWD/../backend/.venv/bin:$PATH"

# 只清理本次测试启动的服务和生成的临时文件。
cleanup() {
  for pid in ${api:-} ${web:-}; do
    kill "$pid" 2>/dev/null || true
    wait "$pid" || true
  done
  if [[ -n "$pg" ]]; then docker stop "$pg" >/dev/null; fi
  rm -rf "$RESUME_E2E_DIR"
}
pg=''
unset RESUME_FAULT_API
trap cleanup EXIT
if [[ ${1:-} == --fault-api ]]; then
  shift
  set -- --restart-api "$@"
  export RESUME_FAULT_API=1
  POSTGRES_PASSWORD=$(python -c 'import secrets; print(secrets.token_hex(20))')
  export POSTGRES_PASSWORD
  pg=$(docker run --rm -d -e POSTGRES_PASSWORD -p 127.0.0.1::5432 postgres:16-alpine)
  port=$(docker port "$pg" 5432/tcp)
  export DATABASE_URL="postgresql://postgres:$POSTGRES_PASSWORD@$port/postgres"
  timeout 30 bash -c 'until docker exec "$1" pg_isready -h 127.0.0.1 -U postgres >/dev/null; do sleep 1; done' _ "$pg"
fi
if [[ ${1:-} == --restart-api ]]; then
  python e2e/resume/restart.py check
fi
(cd ../backend && python -m alembic upgrade head)
node_modules/.bin/next start --hostname 127.0.0.1 --port 13000 &
web=$!
# 重启场景由 Playwright 自己管理 API 子进程，只终止本用例启动的实例。
if [[ ${1:-} == --restart-api ]]; then
  shift
  curl --retry 10 --retry-connrefused --retry-delay 1 -fsS "$BASE_URL/zh/register" -o /dev/null
  kill -0 "$web"
  RESUME_RESTART_API=1 npm run e2e -- "resume/${RESUME_FAULT_API:+fault.}restart.spec.ts" "$@"
  exit
fi
(cd ../backend && exec env PYTHONPATH=. python ../frontend/e2e/resume/fixture.py serve) &
api=$!
curl --retry 25 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:18080/health
curl --retry 10 --retry-connrefused --retry-delay 1 -fsS "$BASE_URL/zh/register" -o /dev/null
kill -0 "$api" "$web"
npm run e2e -- resume/import.spec.ts resume/layout.spec.ts resume/membership.spec.ts resume/rights.spec.ts "$@"
