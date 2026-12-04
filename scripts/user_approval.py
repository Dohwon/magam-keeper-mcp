#!/usr/bin/env python3
"""사용자 승인 UI용 로컬 도구 — 승인 토큰 **발급**만 담당한다(v0.4.1).

서버(MCP)는 토큰을 발급하지 않고 **검증만** 한다. 비밀키(MAGAM_APPROVAL_SECRET)는
서버 환경변수와 이 도구를 실행하는 사용자 승인 화면(로컬 셸·대시보드 버튼)에만 있고,
모델·도구 응답으로는 나가지 않는다. 이 스크립트는 MCP 도구로 등록되어 있지 않다.

쓰는 법
    # 1) 접수 확인 전에 사용자가 직접 끝낸(비제출) 작업 ID를 확인한다
    python3 scripts/user_approval.py tasks --store state/store.json --deadline-id DL-...

    # 2) 사용자가 화면에서 '접수 확인 승인'을 누르면 그 목록 그대로 토큰을 발급한다
    python3 scripts/user_approval.py confirm --store state/store.json --deadline-id DL-... \
        --submitted-at 2026-12-09T17:40:00+09:00 --source-id mail:r1 \
        --quote "보완 서류를 정상 접수했습니다." \
        --completed-task-id DL-...-t1 --completed-task-id DL-...-t2

    # 3) 위임 결과물 승인 토큰도 같은 방식으로 발급한다
    python3 scripts/user_approval.py approve --store state/store.json --deadline-id DL-...

출력은 JSON 한 줄이며 `approval` 객체(=`{"token":..., "scope":..., "approved_by":"user"}`)를
도구 호출의 `approval` 인자로 그대로 넘긴다. 비밀키는 출력에 포함하지 않는다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import core, schema  # noqa: E402
from magam.adapters import JsonStore  # noqa: E402


def _secret() -> str:
    secret = os.environ.get("MAGAM_APPROVAL_SECRET", "").strip()
    if not secret:
        raise SystemExit("MAGAM_APPROVAL_SECRET이 없습니다. 승인 UI를 실행하는 환경에만 설정하세요.")
    return secret


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="마감지킴이 사용자 승인 토큰 발급(로컬 전용)")
    parser.add_argument("action", choices=["tasks", "confirm", "approve"])
    parser.add_argument("--store", default=os.environ.get("MAGAM_STORE_PATH", "state/store.json"))
    parser.add_argument("--deadline-id", required=True)
    parser.add_argument("--submitted-at", help="실제 제출 일시(ISO 8601). 추정 금지")
    parser.add_argument("--source-id", help="접수 근거 source_id")
    parser.add_argument("--quote", help="접수 확인 문장(원문 그대로)")
    parser.add_argument("--completed-task-id", action="append", default=[],
                        help="사용자가 직접 끝낸 비제출 작업 ID(반복 지정)")
    parser.add_argument("--ttl-minutes", type=int, default=core.DEFAULT_APPROVAL_TTL_MINUTES)
    args = parser.parse_args(argv)

    store = JsonStore(Path(args.store))
    doc = store.load()
    deadline = schema.find_deadline(doc, args.deadline_id)
    if deadline is None:
        raise SystemExit(f"마감을 찾을 수 없습니다: {args.deadline_id}")

    if args.action == "tasks":
        blocking = [t for t in core.open_blocking_tasks(deadline)]
        submission = [t for t in core.open_submission_tasks(deadline)]
        print(json.dumps({
            "ok": True,
            "deadline_id": args.deadline_id,
            "title": deadline.get("name"),
            "open_blocking_tasks": [{"task_id": t.get("task_id"), "title": t.get("title"),
                                     "hours": t.get("hours")} for t in blocking],
            "open_submission_tasks": [{"task_id": t.get("task_id"), "title": t.get("title")}
                                      for t in submission],
            "submitted_at": deadline.get("submitted_at_ms"),
            "note": ("비제출 작업은 사용자가 직접 끝냈다는 확인(completed_task_ids)이 있어야 접수 확인됩니다. "
                     "제출·접수 확인 작업은 검증된 접수 근거로만 완료됩니다."),
        }, ensure_ascii=False))
        return 0

    if args.action == "confirm":
        if not args.submitted_at or not args.source_id or not args.quote:
            raise SystemExit("confirm에는 --submitted-at·--source-id·--quote가 모두 필요합니다.")
        approval = core.issue_confirm_approval(
            doc, args.deadline_id, args.submitted_at,
            {"source_id": args.source_id, "quote": args.quote},
            _secret(), ttl_minutes=args.ttl_minutes,
            completed_task_ids=args.completed_task_id)
        print(json.dumps({"ok": True, "action": "confirm", "approval": approval},
                         ensure_ascii=False))
        return 0

    approval = core.issue_approval(doc, args.deadline_id, _secret(), action="approve",
                                   ttl_minutes=args.ttl_minutes)
    print(json.dumps({"ok": True, "action": "approve", "approval": approval}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
