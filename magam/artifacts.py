"""저위험 초안 생성 — 요건 대조·예산 근거·회신 메일·체크리스트 (R5-1).

원칙
  - 초안은 외부로 나가지 않는다. '승인 대기'로만 넘긴다.
  - 숫자·금액·일정은 원문 또는 사용자 입력에 있는 값만 쓴다. 없으면 "확인 필요", 예시는 "(가정)".
  - 골격 고정: ① 제목과 대상 마감 ② 근거(source_id·원문 인용) ③ 본문 ④ 확인 필요 N곳 ⑤ 최종 확인.
  - 600단어 이내 Markdown.
"""
from __future__ import annotations

from . import schema
from . import timeutil as T

MAX_WORDS = 600

_TITLE = {
    "budget": "예산 산출 근거 초안",
    "mail": "회신 메일 초안",
    "review": "요건 대조표",
    "checklist": "제출 전 체크리스트",
    "generic": "작업 초안",
}


TEMPLATE_NOTICE = ("※ 이 초안은 **고정 양식**입니다 — 수집 자료(메일·첨부·Drive)를 반영하지 않았습니다. "
                   "자료 기반 초안이 아닙니다.")


def _header(deadline: dict, kind: str) -> list[str]:
    return [
        f"**{_TITLE.get(kind, '작업 초안')}** · {deadline.get('name', '')}",
        "",
        TEMPLATE_NOTICE,
        "",
        f"- 대상 마감: {T.fmt_datetime_ko(deadline.get('due_ms'))}"
        + (f" ({deadline.get('due_text')})" if deadline.get("due_text") else ""),
        f"- 현재 상태: {schema.STATUS.get(deadline.get('status'), deadline.get('status'))}",
    ]


def _evidence(deadline: dict, source_refs: list[str]) -> list[str]:
    quote = (deadline.get("evidence_quote") or "").strip()
    if not quote:
        quote = "확인 필요 — 원문 인용이 저장되어 있지 않습니다."
    refs = ", ".join(source_refs) if source_refs else "확인 필요"
    return ["", "**근거**", f"- 참조: {refs}", f"- 원문 인용: \"{quote}\""]


def _footer(verify_points: list[str]) -> list[str]:
    lines = ["", f"**확인 필요 {len(verify_points)}곳**"]
    if verify_points:
        for i, v in enumerate(verify_points, start=1):
            lines.append(f"{i}. {v}")
    else:
        lines.append("없음 — 원문과 저장된 값만 사용했습니다.")
    lines += [
        "",
        "**사용자가 최종 확인할 것**",
        "- 이 초안은 발송·제출되지 않았습니다. 내용을 확인하고 승인해 주세요.",
        "- 승인 전에는 어떤 외부 상태도 바뀌지 않습니다.",
    ]
    return lines


def _budget_body(deadline: dict) -> tuple[list[str], list[str], list[str]]:
    lines = [
        "",
        "**본문 — 예산 산출 근거**",
        "",
        "| 항목 | 산출식 | 금액(원) |",
        "| --- | --- | --- |",
        "| 인건비 | 참여 인원 × 단가 × 기간 | 확인 필요 |",
        "| 외주 용역비 | 견적 평균 | 확인 필요 |",
        "| 홍보·마케팅 | 집행 계획 기준 | 확인 필요 |",
        "| 예비비·간접비 | 총사업비의 (비율) | 확인 필요 |",
        "",
        "- 총사업비: 확인 필요 (원문에 금액 없음)",
        "- 산출 기준: 원문에 기준표가 없어 (가정) 표기를 쓰지 않았습니다. 기준표를 받은 뒤 채웁니다.",
    ]
    verify = [
        "인건비 단가 — 협약 기준 단가표와 대조",
        "외주 용역비 — 견적서 2곳 이상 첨부 여부",
        "총사업비 상한 — 공고문의 지원 한도 확인",
    ]
    return lines, verify, ["금액은 원문·사용자 입력에 있는 값만 채웁니다(현재는 전부 '확인 필요')."]


def _mail_body(deadline: dict) -> tuple[list[str], list[str], list[str]]:
    who = deadline.get("institution") or "담당자"
    action = deadline.get("action") or "회신"
    round_text = f" ({deadline['round']})" if deadline.get("round") else ""
    lines = [
        "",
        "**본문 — 회신 메일 초안**",
        "",
        f"- 수신: {who} 담당자 (원문 발신 주소는 마스킹 유지)",
        f"- 제목: [{who}] {action}{round_text} 회신",
        "",
        "안녕하세요. 요청 주신 사항에 대해 회신드립니다.",
        "",
        "1. 요청 내용: " + (deadline.get("evidence_quote") or "확인 필요"),
        "2. 회신 내용: 확인 필요 — 첨부할 자료의 최종본을 지정해 주세요.",
        "3. 첨부: 확인 필요",
        "",
        "추가로 필요한 서류가 있으면 알려 주시기 바랍니다. 감사합니다.",
    ]
    verify = [
        "첨부할 최종본 파일 버전",
        "회신 본문에 넣을 담당자 이름·연락처(원문에 없으면 비움)",
        "수신 주소가 원문 발신자와 같은지",
    ]
    return lines, verify, ["수신 주소·개인정보는 초안에 원문 그대로 쓰지 않습니다."]


def _review_body(deadline: dict) -> tuple[list[str], list[str], list[str]]:
    lines = [
        "",
        "**본문 — 요건 대조표**",
        "",
        "| 원문 요건 | 현재 상태 | 판정 |",
        "| --- | --- | --- |",
    ]
    for t in deadline.get("tasks", []):
        state = "완료" if t.get("status") == "done" else "미착수"
        lines.append(f"| {t.get('title')} | {state} | 확인 필요 |")
    if not deadline.get("tasks"):
        lines.append("| (요건 미상) | — | 확인 필요 |")
    lines += [
        "",
        "- 원문에 항목이 적혀 있지 않은 부분은 '요건 미상'으로 두었습니다. 지어내지 않았습니다.",
    ]
    verify = [
        "원문에 없는 요건이 있는지 — 공고 원문 대조",
        "완료 처리된 항목의 산출물 위치",
    ]
    return lines, verify, ["요건은 원문 표기만 옮겼습니다."]


def _checklist_body(deadline: dict) -> tuple[list[str], list[str], list[str]]:
    lines = ["", "**본문 — 제출 전 체크리스트**", ""]
    for t in deadline.get("tasks", []):
        mark = "x" if t.get("status") == "done" else " "
        owner = "Agent" if t.get("owner") == "agent" else "사용자"
        lines.append(f"- [{mark}] {t.get('title')} · {owner} · {t.get('hours')}h")
    if not deadline.get("tasks"):
        lines.append("- [ ] (요건 미상) 원문에서 제출 서류 목록을 확인")
    lines += ["", "- 제출·발송·결제 항목은 사용자가 직접 합니다."]
    verify = [
        "제출 서류 파일명·형식(PDF 여부)",
        "제출 마감 시각과 접수 링크",
    ]
    return lines, verify, ["체크 항목은 저장된 작업 목록에서만 만들었습니다."]


def _generic_body(deadline: dict) -> tuple[list[str], list[str], list[str]]:
    lines = [
        "",
        "**본문**",
        f"- 요청 내용: {deadline.get('action') or '확인 필요'}",
        f"- 대상: {deadline.get('target') or '확인 필요'}",
        "- 정리한 내용: 원문과 저장된 작업에서 확인한 범위까지만 적었습니다.",
        "- 남은 판단(제출 여부·금액·일정)은 사용자가 확인해야 합니다.",
    ]
    verify = ["원문에 없는 값은 비워 두었습니다 — 필요한 값을 알려 주세요."]
    return lines, verify, ["원문에 없는 값을 만들지 않았습니다."]


_BUILDERS = {
    "budget": _budget_body,
    "mail": _mail_body,
    "review": _review_body,
    "checklist": _checklist_body,
    "generic": _generic_body,
}


def build_artifact(task: dict, deadline: dict, source_refs: list[str] | None = None,
                   constraints: dict | None = None) -> dict:
    """작업 1건의 초안. 반환 dict는 Task.결과물(메타: kind/title/body/확인항목)."""
    kind = task.get("artifact_kind") or "generic"
    if kind not in _BUILDERS:
        kind = "generic"
    source_refs = list(source_refs or deadline.get("source_ids") or [])
    body_lines, verify, assumptions = _BUILDERS[kind](deadline)
    lines = _header(deadline, kind) + _evidence(deadline, source_refs) + body_lines + _footer(verify)
    body = "\n".join(lines).strip()

    max_words = int((constraints or {}).get("max_words") or MAX_WORDS)
    words = body.split()
    if len(words) > max_words:
        body = " ".join(words[:max_words]) + " …(생략)"

    return {
        "task_id": task.get("task_id"),
        "kind": kind,
        "title": f"{_TITLE.get(kind, '작업 초안')} — {task.get('title')}",
        "body_markdown": body,
        "assumptions": assumptions,
        "verify_points": verify,
        "source_refs": source_refs,
        "generated_at": None,      # 호출자가 채운다
        "approved": False,
        # 자료 기반 동적 초안(material_draft)과 구분한다 — 이 경로는 고정 양식이다.
        "generation_mode": "template",
        "insufficient_materials": True,
        "quote_verified": None,
        "facts_verified": False,
        "unverified_facts": [],
        "verification": "고정 양식 — 자료 대조 없음",
        "material_based": False,
        "draft_status": "template",
        "notice": TEMPLATE_NOTICE,
    }
