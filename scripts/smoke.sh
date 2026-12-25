#!/usr/bin/env bash
# 一键冒烟：启动本地服务 -> 建会话 -> 发消息看 SSE -> abort -> 删除 -> 关服务
set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-12340}"
BASE="http://127.0.0.1:${PORT}"
PY=".venv/bin/python"

LISTEN="127.0.0.1:${PORT}" DB_PATH="/tmp/smoke_retire_$$.db" MODEL_ENABLED=false \
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --log-level warning &
SRV=$!
trap 'kill $SRV 2>/dev/null || true; wait $SRV 2>/dev/null || true' EXIT

for _ in $(seq 1 40); do
  curl -sf -o /dev/null "$BASE/healthz" && break
  sleep 0.25
done

echo "== healthz =="
curl -s "$BASE/healthz"; echo

SID=$(curl -s -X POST "$BASE/contest/v1/chat/sessions" \
  -H 'Content-Type: application/json' -d '{"title":"冒烟"}' \
  | "$PY" -c 'import sys,json;print(json.load(sys.stdin)["data"]["sessionId"])')
echo "== sessionId: $SID =="

TEXT="${1:-我在鄂州，已经退休了，账户封存，能提取公积金吗？}"
echo "== ask: $TEXT =="
curl -sN -X POST "$BASE/contest/v1/chat/sessions/$SID/messages" \
  -H 'Content-Type: application/json' \
  -d "{\"text\":\"$TEXT\",\"client_req_id\":\"smoke-1\"}"

echo; echo "== abort =="
curl -s -X POST "$BASE/contest/v1/chat/sessions/$SID/abort" -H 'Content-Type: application/json' -d '{}'; echo
echo "== delete =="
curl -s -X DELETE "$BASE/contest/v1/chat/sessions/$SID"; echo
echo "== done =="
