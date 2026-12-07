"""저장 스키마 — 핵심 업무 19속성 + 내부 메타데이터 (청사진 §3).

- Deadlines 10속성 + Tasks 9속성 = 19속성만 업무 속성으로 쓴다.
- 우선순위 점수·가용 시간·구간 부족·권장 착수일은 **저장하지 않는다**(실행 시 계산).
- 발송 한도·실행 이력·병합키는 내부 메타데이터(doc["meta"])에만 둔다.
"""
from __future__ import annotations

import copy
import hashlib

from . import timeutil as T

# --------------------------------------------------------------------------- 생명주기 11
STATUS = {
    "DISCOVERED": "발견",
    "PLANNED": "계획",
    "IN_PROGRESS": "진행",
    "AWAITING_APPROVAL": "승인대기",
    "VERIFIED": "검증",
    "SUBMITTED": "제출",
    "CONFIRMED": "접수확인",
    "HOLD": "보류",
    "OVERDUE": "마감초과",
    "DROPPED": "포기",
    "CLOSED": "종료",
    # v0.5 — 접수 근거가 없어 사용자가 '확인 완료(근거 없음)'으로 처리한 상태.
    # 병목 계산·브리핑에서 빠지고, '접수 확정(CONFIRMED)'과 구분해 집계한다.
    "USER_CONFIRMED": "사용자확인완료",
}
STATUS_KO = {v: k for k, v in STATUS.items()}

MAIN_STATUS = ("DISCOVERED", "PLANNED", "IN_PROGRESS", "AWAITING_APPROVAL", "VERIFIED", "SUBMITTED", "CONFIRMED")
ACTIONABLE = ("DISCOVERED", "PLANNED", "IN_PROGRESS", "AWAITING_APPROVAL", "VERIFIED")
USER_ONLY_STATUS = ("HOLD", "DROPPED", "CLOSED")
# 완료로 보는 상태 — 사용자 확인 완료(근거 없음)는 접수 확정과 따로 센다.
DONE_STATUS = ("CONFIRMED", "USER_CONFIRMED")

TASK_STATUS = ("todo", "running", "awaiting_review", "done")
TASK_STATUS_KO = {"todo": "대기", "running": "실행중", "awaiting_review": "승인대기", "done": "완료"}
TASK_STATUS_FROM_KO = {v: k for k, v in TASK_STATUS_KO.items()}
OWNER_KO = {"user": "사용자", "agent": "Agent"}

CATEGORIES = ("공모전", "채용", "구독", "행정", "앱심사", "기타")
TRUST_LEVELS = ("official", "verified", "unverified")
TRUST_LABEL = {
    "official": "기관·기업 공식 도메인",
    "verified": "본인 캘린더·직접 입력",
    "unverified": "출처 미확인(커뮤니티 등)",
}
TRUST_RANK = {"official": 3, "verified": 2, "unverified": 1}
LOSS_LEVELS = ("high", "mid", "low")
RECOVERABLE = ("no", "unknown", "yes")
DUE_MODES = ("absolute", "date_only", "business", "next_week", "unknown")
ARTIFACT_KINDS = ("budget", "mail", "review", "checklist", "generic")

MAX_SENDS_PER_DAY = 3           # 일반 브리핑 한도
MAX_ITEMS = 40                  # collect_sources 상한
MAX_TASKS_PER_DEADLINE = 20
MAX_ARTIFACTS_PER_RUN = 5
DAILY_LIMIT_MIN = 1             # 하루 제출·신청 횟수 제한의 허용 범위
DAILY_LIMIT_MAX = 10
MAX_CONSTRAINTS = 3             # 마감에 붙는 문장형 제약(하루 2회 배분 규칙 등) 상한
MAX_CONSTRAINT_CHARS = 160
MAX_BODY_EXCERPT = 1500

# --------------------------------------------------------------------------- 기본 소요시간(§12.1)
DEFAULT_TASK_HOURS = {
    "기획서·제안서 초안": 2.0,
    "증빙·첨부 정리": 1.0,
    "데모·산출물 점검": 1.0,
    "경력기술서": 3.0,
    "포트폴리오 정리": 2.0,
    "자기소개서·지원서 초안": 3.0,
    "누락 항목 대조": 0.3,
    "예산·산출 근거": 1.5,
    "회신 메일 초안": 0.7,
    "회신·제출 발송": 0.3,
    "접수 확인": 0.2,
    "신청서 작성": 2.0,
    "수수료 납부": 1.0,
    "접수(창구·시스템)": 1.0,
    "면접 준비": 1.0,
}
# 발송·제출·결제·서명·로그인은 위임 불가(자동 실행 금지)
NON_DELEGABLE_HINTS = ("발송", "제출", "납부", "결제", "서명", "로그인", "접수(창구", "직접")


# --------------------------------------------------------------------------- 19속성 매핑
# (Notion/Sheets 속성명, 내부 키, 타입)  — 타입: title|text|date|select|checkbox|number|richtext
DEADLINE_ATTRS = (
    ("마감ID", "deadline_id", "text"),
    ("마감명", "name", "title"),
    ("마감일시", "due_ms", "date"),
    ("상태", "status", "select"),
    ("출처ID", "source_ids", "text"),
    ("근거문장", "evidence_quote", "richtext"),
    ("출처신뢰도", "trust", "select"),
    ("확인필요", "needs_confirm", "checkbox"),
    ("제출일시", "submitted_at_ms", "date"),
    ("접수근거", "confirm_evidence", "richtext"),
)
TASK_ATTRS = (
    ("작업ID", "task_id", "text"),
    ("마감ID", "deadline_id", "text"),
    ("작업명", "title", "title"),
    ("예상소요h", "hours", "number"),
    ("담당자", "owner", "select"),
    ("상태", "status", "select"),
    ("자동실행가능", "auto_run", "checkbox"),
    ("결과물", "artifact_md", "richtext"),
    ("완료근거", "evidence", "richtext"),
)
META_KEYS = ("merge", "history", "notify", "runs", "settings", "approval_used", "audit",
             "send_journal", "lastError")

# 검토 시간 한도 — 음수·비정상 값(폭주)을 계약에서 막는다.
REVIEW_MINUTES_MIN = 0.0
REVIEW_MINUTES_MAX = 240.0


def review_minutes_ok(value) -> bool:
    """검토 분이 0~240 사이의 유한한 수인지. bool(True=1)은 값으로 쓰지 않는다."""
    if value is None or isinstance(value, bool):
        return value is None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if number != number or number in (float("inf"), float("-inf")):
        return False
    return REVIEW_MINUTES_MIN <= number <= REVIEW_MINUTES_MAX


def new_doc(daily_hours: float = 4.0, timezone: str = "Asia/Seoul") -> dict:
    """빈 저장 문서. 어댑터(JSON/Notion/Sheets)가 같은 구조를 공유한다."""
    return {
        "v": 1,
        "timezone": timezone,
        "deadlines": [],
        "sources": [],            # 수집 원문(본문 아님: 인용·해시·신뢰도만)
        "meta": {
            "merge": {},          # deadline_id -> {key, key_hash, content_hashes[], user_edited}
            "history": {},        # deadline_id -> [{at, type, text}] 최근 20
            "notify": {
                "dayKey": "",
                "generalSent": 0,
                "urgentSent": 0,
                "sentSigs": [],
                "lastSentAt": None,
                "bands": {},
                "reqSigs": {},
            },
            "runs": {},           # deadline_id -> {run_id, task_ids, status, started_at, finished_at, recovered}
            # 승인 토큰(1회용) 사용 기록 — raw 토큰이 아니라 해시만 남긴다.
            "approval_used": [],
            # 보안 감사 로그(승인 사용·발송·접수 확인) — 서버 실제 시각으로 남긴다.
            "audit": [],
            # 발송 성공 뒤 저장이 실패한 경우의 복구 기록(재발송 방지).
            "send_journal": [],
            "settings": {
                "daily_hours": daily_hours,
                "timezone": timezone,
                "demo_mode": True,
                # 동의(consent)는 '사용자가 켠 값'만 유효하다. 아래 값이 없으면 초안 자동 실행·발송은 차단된다.
                "consent": {
                    "sources": ["mail", "calendar"],
                    "auto_run": True,              # ▣ 초안 자동 실행(사용자 클릭 없이 생성)에 대한 사전 동의
                    "draft_kinds": ["review", "budget", "mail", "checklist", "generic"],
                    "briefing": {"channel": "email", "channels": ["email"],
                                 "at": "07:30", "max_per_day": MAX_SENDS_PER_DAY},
                },
                # 도메인·출처별 신뢰도 수동 지정(서버 설정). 예: {"mail:m4": "official"}
                "trust_overrides": {},
                # 본인 브리핑 발송에 승인 토큰을 요구할지(외부 발송 경로를 켤 때 필수 권장)
                "require_send_approval": False,
                "kst_fixed": True,
            },
            "lastError": None,
        },
    }


# --------------------------------------------------------------------------- 객체 생성
def make_task(title: str, hours: float, owner: str = "user", *, task_id: str | None = None,
              artifact_kind: str = "generic", delegable: bool | None = None,
              auto_run: bool | None = None, status: str = "todo",
              review_minutes: float = 8.0, origin: str = "agent_inferred") -> dict:
    """작업 객체. delegable=False(발송·제출·결제·서명·로그인)면 auto_run도 강제로 False."""
    hours = float(hours or 0.5)
    if delegable is None:
        delegable = not any(h in title for h in NON_DELEGABLE_HINTS)
    if not delegable:
        auto_run = False
    if auto_run is None:
        auto_run = bool(delegable)
    return {
        "task_id": task_id,
        "title": title,
        "hours": round(hours, 2),
        "owner": owner,
        "status": status,
        "delegable": bool(delegable),
        "auto_run": bool(auto_run),
        "artifact_kind": artifact_kind if artifact_kind in ARTIFACT_KINDS else "generic",
        "origin": origin,
        "review_minutes": float(review_minutes),
        "artifact": None,
        "evidence": None,
        "delegate_selected": False,
        "delegated_at": None,
        "done_at": None,
    }


def default_tasks(deadline_id: str) -> list[dict]:
    """§4.2 4단계 — 새 마감에 요건 정보가 없을 때: 요건 확인 0.5·준비 1.0·제출 0.5(자동실행 ☐)."""
    tasks = [
        make_task("요건 확인", 0.5, artifact_kind="review", origin="agent_inferred"),
        make_task("준비", 1.0, artifact_kind="generic", origin="agent_inferred"),
        make_task("제출", 0.5, artifact_kind="generic", delegable=False, auto_run=False, origin="agent_inferred"),
    ]
    for i, t in enumerate(tasks, start=1):
        t["task_id"] = f"{deadline_id}#t{i}"
    return tasks


def make_deadline(deadline_id: str, key: str, name: str, due_ms: int | None, *,
                  institution: str | None = None, action: str = "", round: str = "", target: str = "",
                  notice_id: str = "", receipt_id: str = "", category: str = "기타",
                  loss: str = "mid", recoverable: str = "unknown", trust: str = "unverified",
                  due_mode: str = "unknown", due_text: str = "", needs_confirm: bool = True,
                  tasks: list[dict] | None = None,
                  daily_limit: int | None = None,
                  constraints: list[str] | None = None) -> dict:
    """마감 1건. `notice_id`(공고 번호)와 `receipt_id`(접수 번호)는 **별도 필드**다(접수 검증에 쓴다).

    `daily_limit`은 하루 제출·신청 횟수 제한(예: AI 경진대회 1일 2회), `constraints`는
    그 제한의 시간 배분 규칙 같은 문장형 제약이다(최대 MAX_CONSTRAINTS개). 둘 다 19속성 밖의
    판단 재료지만, 마감 자체에 붙여 두어 가용시간 계산·계획·브리핑이 함께 읽는다.
    """
    return {
        "deadline_id": deadline_id,
        "merge_key": key,
        "name": name,
        "institution": institution,
        "action": action,
        "round": round,
        "target": target,
        "notice_id": notice_id,
        "receipt_id": receipt_id,
        "category": category,
        "due_ms": due_ms,
        "due_text": due_text,
        "due_mode": due_mode,
        "status": "DISCOVERED",
        "source_ids": [],
        "evidence_quote": "",
        "trust": trust,
        "needs_confirm": needs_confirm,
        "loss": loss,
        "recoverable": recoverable,
        "submitted_at_ms": None,
        "confirm_evidence": "",
        "on_time": None,
        "conflict": [],
        "questions": [],
        # 하루 횟수 제한과 그 배분 규칙 — 없으면 None/빈 배열(기존 마감과 동일).
        "daily_limit": int(daily_limit) if daily_limit else None,
        "constraints": ([str(c).strip() for c in (constraints or []) if str(c).strip()]
                        [:MAX_CONSTRAINTS]),
        "tasks": tasks or [],
        "user_edited": False,
        "applied": {},
        # v0.5 — 두 버전을 나눈다.
        #   계획 버전: 작업시간·마감 시각을 고치면 오른다(기존 초안 승인은 유지).
        #   초안 내용 버전: 초안 본문·대상 작업이 바뀌면 오른다(그때만 승인이 무효).
        "plan_version": 0,
        "draft_version": 0,
        "draft_hash": "",
    }


def find_deadline(doc: dict, deadline_id: str) -> dict | None:
    for d in doc.get("deadlines", []):
        if d.get("deadline_id") == deadline_id:
            return d
    return None


def find_task(deadline: dict, task_id: str) -> dict | None:
    for t in deadline.get("tasks", []):
        if t.get("task_id") == task_id:
            return t
    return None


def renumber_tasks(deadline: dict) -> None:
    for i, t in enumerate(deadline.get("tasks", []), start=1):
        if not t.get("task_id"):
            t["task_id"] = f"{deadline['deadline_id']}#t{i}"


def history_push(doc: dict, deadline_id: str, now: int, kind: str, text: str, limit: int = 20) -> None:
    """감사 로그는 DB 속성이 아니라 meta에만 남긴다(§3.3)."""
    h = doc["meta"]["history"].setdefault(deadline_id, [])
    h.append({"at": T.to_iso(now), "type": kind, "text": text})
    if len(h) > limit:
        del h[:-limit]


def add_source_id(deadline: dict, source_id: str) -> None:
    if source_id and source_id not in deadline["source_ids"]:
        deadline["source_ids"].append(source_id)


def content_hash(text: str, source_id: str = "") -> str:
    return hashlib.sha256((source_id + "\n" + (text or "")).encode("utf-8")).hexdigest()[:16]


def deadline_name(institution: str | None, action: str, round_text: str = "") -> str:
    """`기관 + 행위 (+ 회차)` — 기관이 없으면 행위만(§3.1 #2)."""
    base = f"{institution} {action}".strip() if institution else (action or "이름 없는 마감")
    if round_text:
        return f"{base} ({round_text})"
    return base


# --------------------------------------------------------------------------- 평면 행(Sheets/CSV)
def deadline_to_row(d: dict) -> dict:
    row = {}
    for label, key, _kind in DEADLINE_ATTRS:
        if key == "due_ms":
            row[label] = T.to_iso(d.get("due_ms")) or ""
        elif key == "submitted_at_ms":
            row[label] = T.to_iso(d.get("submitted_at_ms")) or ""
        elif key == "status":
            row[label] = STATUS.get(d.get("status"), d.get("status"))
        elif key == "source_ids":
            row[label] = ",".join(d.get("source_ids") or [])
        else:
            row[label] = d.get(key, "")
    return row


def task_to_row(d: dict, t: dict) -> dict:
    row = {}
    for label, key, _kind in TASK_ATTRS:
        if key == "deadline_id":
            row[label] = d.get("deadline_id", "")
        elif key == "owner":
            row[label] = OWNER_KO.get(t.get("owner"), t.get("owner"))
        elif key == "status":
            row[label] = TASK_STATUS_KO.get(t.get("status"), t.get("status"))
        elif key == "artifact_md":
            art = t.get("artifact") or {}
            row[label] = art.get("body_markdown", "")
        else:
            row[label] = t.get(key, "")
    return row


def doc_to_rows(doc: dict) -> tuple[list[dict], list[dict]]:
    deadlines = [deadline_to_row(d) for d in doc.get("deadlines", [])]
    tasks = []
    for d in doc.get("deadlines", []):
        for t in d.get("tasks", []):
            tasks.append(task_to_row(d, t))
    return deadlines, tasks


def clone(obj):
    return copy.deepcopy(obj)
