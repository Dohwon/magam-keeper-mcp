"""HTTP 경유 E2E 1바퀴 — 서버를 띄우고 도구만으로 P0 루프를 끝까지 돌린다.

    python3 scripts/smoke_e2e_http.py

수집 → upsert(사실+계획) ×9 → 누적 판단 → 초안 3건 자동 생성 → 승인(2.17h) → 접수 확인(CONFIRMED).
가상 픽스처(§10.1)와 임시 저장소만 쓰므로 실제 계정·파일을 건드리지 않는다.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from magam import collect as C          # noqa: E402
from magam import core, fixtures, server  # noqa: E402
from magam import timeutil as T        # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore  # noqa: E402

SECRET = "local-smoke-secret"


def main() -> int:
    tmp = tempfile.mkdtemp()
    app = server.App(JsonStore(Path(tmp) / "store.json"), FixtureGoogleSources(), token="")
    app.ctx.settings["approval_secret"] = SECRET
    # 이 스크립트는 12/9 시점을 시뮬레이션한다. 승인 만료·미래 제출 시각 판정은 서버 실제 시각을 쓰므로
    # (security_now) 테스트 하니스의 시계를 같은 시점으로 둔다 — 실제 서버에서는 바꾸지 않는다.
    app.ctx.clock = lambda: T.to_ms(2026, 12, 9, 18, 20)
    httpd = server.make_server(app, "127.0.0.1", 0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(name, args):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/tools/{name}",
                                     data=json.dumps(args).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read().decode())
            print(f"   ({name} 실패: {body.get('error')})")
            raise

    now = T.to_iso(T.to_ms(2026, 12, 4, 18, 30))
    later = T.to_iso(T.to_ms(2026, 12, 9, 9, 0))

    got = call("collect_sources", {"now": now})
    print("1 수집", got["counts"])

    exs = {e["source_id"]: e for e in fixtures.extractions()}
    plans = {p["source_id"]: p for p in fixtures.plans()}
    srcs = {s["source_id"]: s for s in fixtures.sources()}
    for sid, ex in exs.items():
        s = srcs[sid]
        res = call("upsert_deadline", {
            "now": now, "extraction": ex, "plan": plans.get(sid),
            "source": {"source_id": sid, "kind": s["kind"],
                       "received_at": s["received_at"], "trust_level": s["trust_level"]}})
        print("2 upsert", sid, res.get("action"))
    doc = app.store.load()
    print("   저장된 마감", len(doc["deadlines"]), "건")

    comp = call("compute_risk_and_schedule", {"now": later})
    worst = comp["cumulative"]["worst"]
    print("3 판단 — 최악 구간", worst["due_label"], f"{worst['deficit']}h 부족",
          f"(전체 {comp['cumulative']['totals']['need']}h vs {comp['cumulative']['totals']['avail']}h)")

    gov = [i for i in comp["items"] if i["name"] == "서류 보완 회신"][0]
    run = call("execute_delegated_task", {"now": later, "deadline_id": gov["deadline_id"],
                                          "action": "run"})
    print("4 초안 생성", run["status"], len(run["artifacts"]), "건")

    # 승인 토큰은 지금 실행(run_id)·결과물 해시·만료에 묶인 1회용이다.
    approval = core.issue_approval(app.store.load(), gov["deadline_id"], SECRET,
                                  now=T.to_ms(2026, 12, 9, 18, 15))
    approved = call("execute_delegated_task", {"now": later, "deadline_id": gov["deadline_id"],
                                               "action": "approve", "approval": approval})
    print("5 승인 — 승인 기준 추정 순절감", approved["net_saved_hours"], "h")

    doc = app.store.load()
    receipt_at = T.to_iso(T.to_ms(2026, 12, 9, 18, 10))     # 제출(17:40) 뒤에 도착한 접수 확인
    C.collect_sources(doc, T.parse_iso(receipt_at), raw_items=[{
        "source_id": "mail:receipt", "kind": "mail", "received_at": receipt_at,
        "from_label": "support@example.org", "trust_level": "official",
        "subject": "[정부지원 과제] 사업계획서 보완 서류 접수 확인",
        "body": "보완 서류를 정상 접수했습니다. 첨부한 사업계획서 예산 산출 근거도 함께 접수되었습니다.",
        "quote": "보완 서류를 정상 접수했습니다."}])
    app.store.save(doc)

    # 접수 확인은 사용자 승인 경계(1회용 토큰)를 지난다 — 승인 비밀키가 설정된 서버에서 필수.
    submitted = T.to_iso(T.to_ms(2026, 12, 9, 17, 40))
    evidence = {"source_id": "mail:receipt", "quote": "보완 서류를 정상 접수했습니다."}
    confirm_approval = core.issue_confirm_approval(
        app.store.load(), gov["deadline_id"], submitted, evidence, SECRET,
        now=T.to_ms(2026, 12, 9, 18, 20))
    confirmed = call("confirm_submission", {
        "now": T.to_iso(T.to_ms(2026, 12, 9, 18, 20)),
        "deadline_id": gov["deadline_id"],
        "submitted_at": submitted,
        "evidence": evidence,
        "approval": confirm_approval})
    print("6 접수 확인", confirmed["status"], "정시" if confirmed["on_time"] else "지연",
          "·", confirmed["evidence_saved"])

    brief = call("send_briefing", {"now": later, "dry_run": True})
    print("7 브리핑(미리보기)", brief.get("counts"), "문구", len(brief.get("text") or ""), "자")

    httpd.shutdown()
    httpd.server_close()
    ok = (confirmed["on_time"] and confirmed.get("user_approval_verified")
          and approved["net_saved_hours"] == 2.17 and len(run["artifacts"]) == 3)
    print("E2E OK" if ok else "E2E FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
