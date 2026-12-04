#!/usr/bin/env bash
# 로컬 스모크 — 서버를 잠깐 띄워 6개 도구·/health·/mcp 응답을 확인한다.
#   bash scripts/smoke_http.sh
# 성공 판정: 마지막 줄 "SMOKE OK". 저장 파일은 임시 폴더에 만든다.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

TMPDIR="$(mktemp -d)"
PORT="${MAGAM_PORT:-8791}"
export MAGAM_STORE_BACKEND=json
export MAGAM_STORE_PATH="$TMPDIR/store.json"
export MAGAM_GOOGLE_SOURCE_MODE=fixture
export MAGAM_DEMO_MODE=1
export MAGAM_PORT="$PORT"

python3 -m magam.server --host 127.0.0.1 --port "$PORT" >"$TMPDIR/server.log" 2>&1 &
SERVER_PID=$!
cleanup() { kill "$SERVER_PID" 2>/dev/null || true; wait "$SERVER_PID" 2>/dev/null || true; rm -rf "$TMPDIR"; }
trap cleanup EXIT

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then break; fi
  sleep 0.25
done

now="$(python3 -c 'from magam import timeutil as T; print(T.to_iso(T.to_ms(2026,12,4,18,30)))')"

show() {  # show <label> <curl args...>
  local label="$1"; shift
  local code body
  body="$(curl -sS -w '\n%{http_code}' "$@")"
  code="$(printf '%s' "$body" | tail -n1)"
  body="$(printf '%s' "$body" | sed '$d')"
  printf '%-34s %s  %s\n' "$label" "$code" "$(printf '%s' "$body" | head -c 160)"
  [ "$code" = "200" ] || return 1
}

show "GET /health" "http://127.0.0.1:$PORT/health"
show "GET /tools" "http://127.0.0.1:$PORT/tools"
show "POST /mcp initialize" -X POST "http://127.0.0.1:$PORT/mcp" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}'
show "POST /mcp tools/list" -X POST "http://127.0.0.1:$PORT/mcp" \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

show "POST /agent/run" -X POST "http://127.0.0.1:$PORT/agent/run" \
  -H 'Content-Type: application/json' \
  -d "{\"now\":\"$now\",\"max_items\":6,\"drafts\":1}"

show "POST /tools/collect_sources" -X POST "http://127.0.0.1:$PORT/tools/collect_sources" \
  -H 'Content-Type: application/json' -d "{\"now\":\"$now\"}"

python3 - "$PORT" "$now" <<'PY'
import json, sys, urllib.request
from urllib.error import HTTPError
port, now = sys.argv[1], sys.argv[2]

def call(name, args):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/tools/{name}",
                                 data=json.dumps(args).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except HTTPError as exc:            # 도구 실패는 400 + 계약 JSON
        return json.loads(exc.read().decode())

upsert = call("upsert_deadline", {
    "now": now,
    "extraction": {
        "source_id": "mail:smoke",
        "facts": {"institution": "예시기관", "action": "기획안 제출", "round": None,
                  "target": "기획안", "notice_id": None, "category": "공모전",
                  "due": {"mode": "absolute", "due_local": "2026-12-04T21:00",
                          "received_at": None, "business_days": 0, "relative_text": "12월 4일 21:00"},
                  "loss": {"level": "high", "basis": "마감"}, "recoverable": "unknown"},
        "evidence_quote": "기획안 제출 마감은 12월 4일 21:00입니다.",
    },
    "plan": {"source_id": "mail:smoke", "tasks": [
        {"title": "기획서 PDF", "hours": 2.0, "artifact_kind": "checklist", "origin": "extracted"},
        {"title": "최종 제출", "hours": 1.0, "delegable": False, "origin": "extracted"}],
        "questions": []},
    "source": {"source_id": "mail:smoke", "kind": "mail", "trust_level": "official"},
})
print(f"{'POST /tools/upsert_deadline':<34} {upsert.get('action')}  {upsert.get('deadline', {}).get('due')}")

compute = call("compute_risk_and_schedule", {"now": now})
print(f"{'POST /tools/compute_risk...':<34} items={len(compute['items'])} rows={len(compute['cumulative']['rows'])}")

brief = call("send_briefing", {"now": now, "dry_run": True, "mode": "demo"})
print(f"{'POST /tools/send_briefing (dry)':<34} dry_run={brief.get('dry_run')} "
      f"general={(brief.get('counts') or {}).get('general')} "
      f"urgent={(brief.get('counts') or {}).get('urgent')} reason={brief.get('reason')}")

for name in ("fetch_mail_attachment", "search_drive_files", "read_drive_file"):
    res = call(name, {"message_id": "m-unknown"} if name == "fetch_mail_attachment"
               else {"query": "x"} if name == "search_drive_files" else {"file_id": "f-unknown"})
    code = res.get("error", {}).get("code")
    print(f"{'POST /tools/' + name:<34} code={code}")
PY

echo "SMOKE OK"
