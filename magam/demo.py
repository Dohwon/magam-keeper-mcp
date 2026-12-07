"""데모 테넌트 · 브라우저 세션 · 연결 코드 · 웹 승인 요청 (v0.5).

경계(기획안 v5 §2)
  - **승인은 LLM 바깥의 웹페이지에서만** 이뤄진다. 승인 상태를 만드는 MCP 도구는 없다.
  - 승인 권한은 **브라우저 세션 쿠키**(`HttpOnly; Secure; SameSite=Lax`)에 묶는다.
    세션 쿠키·CSRF 토큰·승인 토큰 원문은 어떤 MCP 도구 응답에도 담기지 않는다.
  - 연결 코드(6자, 혼동 문자 0·O·1·l·I 제외)는 테넌트를 이어 주기만 하며 승인 권한이 없다.
    그래서 모델 문맥에 들어가도 된다. 코드가 없거나 틀리면 상태를 바꾸지 않고 고정 문구로 거절한다.
  - **세대(generation)**: reset마다 1 오른다. 이전 세대에서 시작한 저장은 save 단계에서 거부되어
    새 세대 상태를 바꾸지 못한다. 초기화 전에 만든 승인 요청도 세대가 달라 거부된다.
  - 승인 요청은 이 모듈(서버 메모리)에만 둔다 — 저장 문서에는 업무 데이터만 남는다.

승인 요청이 묶는 것(§2): 테넌트·행위 종류·내용 해시·대상 task_id·세션·세대·초안 내용 버전·만료·1회 사용.
"""
from __future__ import annotations

import hashlib
import html
import secrets
import tempfile
import threading
from pathlib import Path

from . import collect as collect_mod
from . import core, schema, tools
from . import timeutil as T
from .adapters import JsonStore
from .errors import (E_APPROVAL_REQUIRED, E_INPUT, E_MATCH_FAILED, E_NO_EVIDENCE,
                     E_NOT_FOUND, E_STALE_GENERATION, MagamError)

# 혼동 문자(0/O, 1/l/I) 제외 — 6자 연결 코드
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_LEN = 6
SESSION_COOKIE = "magam_demo_session"
LINK_CODE_ERROR = tools.LINK_CODE_ERROR

ACTION_KO = {
    "draft_approval": "초안 승인",
    "confirm_submission": "접수 확정",
    "user_confirm_no_evidence": "사용자 확인 완료(근거 없음)",
}
STATUS_KO = {"pending": "승인 대기", "approved": "승인 완료", "invalidated": "무효(내용 변경)",
             "expired": "만료", "rejected": "반려"}
DEFAULT_TTL_MINUTES = 30
DEFAULT_DAILY_HOURS = 13.0          # 09:00~22:00 작업창과 같게 두어 '가용 시간 = 실제 시간'이 된다.
DEMO_DAY = (2026, 12, 9)            # 합성 데이터 기준일(수)
DEMO_START_HOUR = 9
# 시드에서 이미 분석을 마친 원문 — 재수집 대상에서 빼서 같은 공지가 중복 마감으로 생기지 않게 한다.
SEED_ANALYZED_SOURCES = ("mail:demo-c-notice",)


# =========================================================================== 테넌트
class Tenant:
    """데모 테넌트 하나 — 저장소·세션·연결 코드·세대·승인 요청을 가진다."""

    name = "합성 데이터 데모"

    def __init__(self, tenant_id: str, session_token: str, code: str, store: JsonStore,
                 base_now: int, daily_hours: float, approval_secret: str, generation: int = 1):
        self.tenant_id = tenant_id
        self.session_token = session_token
        self.code = code
        self.store = store
        self.base_now = int(base_now)
        self.daily_hours = float(daily_hours)
        self.approval_secret = approval_secret
        self.generation = int(generation)
        self.created_at = T.to_iso(T.now_ms())
        self.lock = threading.RLock()
        self.approvals: dict[str, dict] = {}
        self.admin_csrf = secrets.token_urlsafe(18)
        self.source_items: list[dict] = []
        # 에이전트 한 바퀴가 **다시 추출할** 원문 — 시드가 이미 두 창(1차·2차)으로 나눠 분석한
        # 공지는 빼 둔다(규칙 폴백이 같은 공지를 다른 마감으로 하나 더 만들지 않게).
        self.replay_items: list[dict] = []
        self.sources = DemoSources(self)

    # ---------------------------------------------------------------- 시각·설정
    def now_ms(self) -> int:
        """데모 계산 기준 시각(고정) — 화면의 위험 수치가 매번 같은 값이 되게 한다."""
        return int(self.base_now)

    def now_for(self, submitted_at) -> int:
        """제출·접수 계산 시각 — 고정 기준시각과 제출 시각 중 늦은 쪽(최소 +2분)."""
        parsed = T.parse_iso(submitted_at)
        if parsed is None:
            return self.now_ms()
        return max(self.now_ms(), parsed + 2 * T.MINUTE_MS)

    def settings(self) -> dict:
        return {
            "approval_secret": self.approval_secret,
            "require_confirm_approval": True,
            "require_send_approval": False,
            "sender": None,
            "demo_mode": True,
            "daily_hours": self.daily_hours,
            "public_base_url": "",
            "demo_tenant": self.tenant_id,
        }

    def context(self, base: tools.ToolContext | None = None) -> tools.ToolContext:
        """이 테넌트에 묶인 도구 컨텍스트 — 호출 시점의 세대 번호를 함께 기억한다."""
        settings = dict(base.settings if base is not None else {})
        settings.update(self.settings())
        settings["public_base_url"] = (base.settings.get("public_base_url") if base else "") or ""
        # 계산 기본 시각은 테넌트의 **고정 기준시각** — 호출자가 now를 빠뜨려도 같은 수치가 나온다.
        # 보안 판정(승인 토큰 만료)은 서버 실제 시각을 그대로 쓴다.
        return tools.ToolContext(self.store, self.sources,
                                 clock=lambda: self.now_ms(),
                                 security_clock=(base.clock if base is not None else T.now_ms),
                                 settings=settings, tenant=self, generation=int(self.generation))

    # ---------------------------------------------------------------- 시드
    def seed(self) -> None:
        """기준 09:00 합성 데이터 — A(10:00 마감, 1.5h) · B(12:00 마감, 1h) · C(하루 2회 제한, 11:30/21:00).

        전체로는 필요 2.5h 대 가용 3h(0.5h 여유)이지만, A까지는 가용 1h 대 1.5h로 **0.5h 부족**하다.
        C는 **하루 제출 2회 제한**이 걸린 AI 경진대회다. 같은 날 두 번(11:30 1차 · 21:00 2차)만 낼 수 있어
        오전에 1차를 내고 결과를 확인한 뒤 밤에 2차를 다듬어 내는 식으로 시간을 나눠야 한다.
        두 제출 창을 **별도 마감(1차·2차)** 으로 두어, 가용시간·누적 표가 11:30과 21:00을 따로 계산하고
        `daily_limit`·`constraints`가 계획·브리핑에 함께 표시된다. 합계 부담(약 5.0h)은 하루 가용(13h) 안이라
        A의 0.5h 부족이라는 기존 시연 줄기는 바뀌지 않는다.
        """
        now = self.now_ms()
        d0 = T.start_of_day(now)
        doc = self.store.load()
        settings = doc["meta"]["settings"]
        settings["daily_hours"] = self.daily_hours
        settings["demo_mode"] = True
        settings["consent"] = {
            "sources": ["mail", "calendar"],
            "auto_run": True,
            "draft_kinds": ["review", "budget", "mail", "checklist", "generic"],
            "briefing": {"channel": "email", "channels": ["email"],
                         "at": "07:30", "max_per_day": schema.MAX_SENDS_PER_DAY},
        }

        def at(h, mi=0):
            return d0 + h * T.HOUR_MS + mi * T.MINUTE_MS

        self.source_items = [
            {
                "source_id": "mail:demo-a-notice", "kind": "mail", "trust_level": "official",
                "received_at": T.to_iso(at(8, 10)), "from_label": "notice@codesamo.example",
                "subject": "[코드나무] 2026-3기 콘텐츠 공모전 기획안 접수 안내",
                "body": (f"2026-3기 콘텐츠 공모전 기획안 접수 마감은 {T.fmt_date_ko(at(10))} 10:00입니다. "
                         "제출 서류는 기획서 PDF와 증빙 자료입니다. 공고번호: KN-2026-3"),
                "quote": f"2026-3기 콘텐츠 공모전 기획안 접수 마감은 {T.fmt_date_ko(at(10))} 10:00입니다.",
            },
            {
                "source_id": "mail:demo-b-notice", "kind": "mail", "trust_level": "official",
                "received_at": T.to_iso(at(8, 20)), "from_label": "hr@opentech.example",
                "subject": "[오픈테크] 서류전형 지원 마감 안내",
                "body": (f"오픈테크 서류전형 지원 마감은 {T.fmt_date_ko(at(12))} 12:00입니다. "
                         "공고번호: OT-2026-H2"),
                "quote": f"오픈테크 서류전형 지원 마감은 {T.fmt_date_ko(at(12))} 12:00입니다.",
            },
            {
                "source_id": "mail:demo-c-notice", "kind": "mail", "trust_level": "official",
                "received_at": T.to_iso(at(8, 30)), "from_label": "submit@hanbitwater.example",
                "subject": "[한빛물공단] AI 챌린지 예선 제출 안내 — 일일 2회 제한",
                "body": ("한빛물공단 AI 챌린지 예선은 하루 제출 2회로 제한됩니다. "
                         f"오늘 1차 제출은 {T.fmt_date_ko(at(11, 30))} 11:30까지, "
                         "2차(마지막) 제출은 같은 날 21:00까지입니다. "
                         "1차 제출 결과를 확인한 뒤 2차에 반영해 주세요. 공고번호: HB-2026-AI"),
                "quote": (f"한빛물공단 AI 챌린지 예선은 하루 제출 2회로 제한됩니다. "
                          f"오늘 1차 제출은 {T.fmt_date_ko(at(11, 30))} 11:30까지, "
                          "2차(마지막) 제출은 같은 날 21:00까지입니다."),
            },
            {
                "source_id": "mail:demo-a-receipt", "kind": "mail", "trust_level": "official",
                "received_at": T.to_iso(at(9, 5)), "from_label": "notice@codesamo.example",
                "subject": "[코드나무] 2026-3기 콘텐츠 공모전 기획안 접수 확인",
                "body": ("코드나무 2026-3기 콘텐츠 공모전 기획안이 정상 접수되었습니다. "
                         "공고번호: KN-2026-3. 접수번호: KN-2026-3-0042"),
                "quote": "코드나무 2026-3기 콘텐츠 공모전 기획안이 정상 접수되었습니다.",
            },
            {
                "source_id": "mail:demo-b-receipt", "kind": "mail", "trust_level": "official",
                "received_at": T.to_iso(at(9, 10)), "from_label": "hr@opentech.example",
                "subject": "[오픈테크] 다른 공고 접수 확인",
                "body": "오픈테크 서류전형 지원이 정상 접수되었습니다. 공고번호: OT-2026-9",
                "quote": "오픈테크 서류전형 지원이 정상 접수되었습니다.",
            },
            {
                "source_id": "mail:demo-a-receipt-noid", "kind": "mail", "trust_level": "official",
                "received_at": T.to_iso(at(9, 15)), "from_label": "notice@codesamo.example",
                "subject": "[코드나무] 제출 서류 접수 안내",
                "body": "제출하신 서류가 정상 접수되었습니다. 별도 접수번호는 발급되지 않았습니다.",
                "quote": "제출하신 서류가 정상 접수되었습니다.",
            },
        ]
        collected = collect_mod.collect_sources(
            doc, now, raw_items=self.source_items, max_items=schema.MAX_ITEMS)
        # 하루 2회 제한 공지는 시드에서 이미 두 제출 창으로 분석됐다 — 수집 기록은 남기되
        # 분석 완료로 두어, 다음 에이전트 실행이 같은 공지를 새 마감으로 중복 생성하지 않게 한다.
        self.replay_items = [i for i in self.source_items if i["source_id"] not in SEED_ANALYZED_SOURCES]
        for record in doc.get("sources", []):
            if record.get("source_id") in SEED_ANALYZED_SOURCES:
                record["analysis_status"] = collect_mod.ANALYSIS_ANALYZED
                record["analyzed_at"] = T.to_iso(now)
        exs = [
            {
                "source_id": "mail:demo-a-notice",
                "facts": {
                    "institution": "코드나무", "action": "콘텐츠 공모전 기획안 제출",
                    "round": "2026-3기", "target": "기획안", "notice_id": "KN-2026-3",
                    "category": "공모전",
                    "due": {"mode": "absolute", "due_local": T.to_local_min(at(10)),
                            "relative_text": f"{T.fmt_date_ko(at(10))} 10:00"},
                    "loss": {"level": "high", "basis": "접수 마감입니다."},
                    "recoverable": "no",
                },
                "evidence_quote": f"2026-3기 콘텐츠 공모전 기획안 접수 마감은 {T.fmt_date_ko(at(10))} 10:00입니다.",
                "confidence": 0.96,
            },
            {
                "source_id": "mail:demo-b-notice",
                "facts": {
                    "institution": "오픈테크", "action": "서류전형 지원",
                    "round": "2026-하반기", "target": "지원서", "notice_id": "OT-2026-H2",
                    "category": "채용",
                    "due": {"mode": "absolute", "due_local": T.to_local_min(at(12)),
                            "relative_text": f"{T.fmt_date_ko(at(12))} 12:00"},
                    "loss": {"level": "high", "basis": "지원 마감입니다."},
                    "recoverable": "no",
                },
                "evidence_quote": f"오픈테크 서류전형 지원 마감은 {T.fmt_date_ko(at(12))} 12:00입니다.",
                "confidence": 0.95,
            },
            {
                # 하루 2회 제한 시나리오 — 같은 공지에서 나온 두 제출 창(1차 11:30 · 2차 21:00).
                "source_id": "mail:demo-c-notice", "plan_key": "mail:demo-c-notice#t1",
                "facts": {
                    "institution": "한빛물공단", "action": "AI 챌린지 1차 제출",
                    "round": "2026 예선", "target": "모델 결과물", "notice_id": "HB-2026-AI",
                    "category": "공모전",
                    "due": {"mode": "absolute", "due_local": T.to_local_min(at(11, 30)),
                            "relative_text": f"{T.fmt_date_ko(at(11, 30))} 11:30"},
                    "loss": {"level": "high", "basis": "1차 제출을 놓치면 오늘 2회 중 1회를 버립니다."},
                    "recoverable": "no",
                    "daily_limit": 2,
                    "constraints": [
                        "하루 2회 제한 중 1차 — 11:30까지 제출, 2차는 21:00",
                        "1차 결과(점수·오류)를 확인해 2차에 반영해야 함"],
                },
                "evidence_quote": (f"한빛물공단 AI 챌린지 예선은 하루 제출 2회로 제한됩니다. "
                                   f"오늘 1차 제출은 {T.fmt_date_ko(at(11, 30))} 11:30까지, "
                                   "2차(마지막) 제출은 같은 날 21:00까지입니다."),
                "confidence": 0.95,
            },
            {
                "source_id": "mail:demo-c-notice", "plan_key": "mail:demo-c-notice#t2",
                "facts": {
                    "institution": "한빛물공단", "action": "AI 챌린지 2차 제출",
                    "round": "2026 예선", "target": "모델 결과물", "notice_id": "HB-2026-AI",
                    "category": "공모전",
                    "due": {"mode": "absolute", "due_local": T.to_local_min(at(21, 0)),
                            "relative_text": f"{T.fmt_date_ko(at(21, 0))} 21:00"},
                    "loss": {"level": "high", "basis": "2차가 오늘 마지막 제출입니다."},
                    "recoverable": "no",
                    "daily_limit": 2,
                    "constraints": [
                        "하루 2회 제한 중 2차(마지막) — 3회째 제출 불가",
                        "1차 제출 결과를 반영해 21:00까지 다시 제출"],
                },
                "evidence_quote": ("2차(마지막) 제출은 같은 날 21:00까지입니다. "
                                   "1차 제출 결과를 확인한 뒤 2차에 반영해 주세요."),
                "confidence": 0.95,
            },
        ]
        plans = {
            "mail:demo-a-notice": {"source_id": "mail:demo-a-notice", "tasks": [
                {"title": "기획안 초안 작성", "hours": 1.0, "artifact_kind": "review",
                 "delegable": True, "auto_run": True, "origin": "agent_inferred",
                 "review_minutes": 15},
                {"title": "요건 대조 정리", "hours": 0.5, "artifact_kind": "checklist",
                 "delegable": False, "auto_run": False, "origin": "agent_inferred"},
            ]},
            "mail:demo-b-notice": {"source_id": "mail:demo-b-notice", "tasks": [
                {"title": "회신 메일 초안 작성", "hours": 1.0, "artifact_kind": "mail",
                 "delegable": True, "auto_run": True, "origin": "agent_inferred"},
            ]},
            # 1차(11:30) — 1차는 점검·제출만(사람 손)이라 위임 없이 0.5h로 잡아 오전 창에 넣는다.
            "mail:demo-c-notice#t1": {"source_id": "mail:demo-c-notice", "tasks": [
                {"title": "1차 제출 파일 점검", "hours": 0.3, "artifact_kind": "checklist",
                 "delegable": True, "auto_run": True, "origin": "agent_inferred",
                 "review_minutes": 5},
                {"title": "1차 제출", "hours": 0.2, "artifact_kind": "generic",
                 "delegable": False, "auto_run": False, "origin": "agent_inferred"},
            ]},
            # 2차(21:00) — 1차 결과를 받아 개선안을 만든 뒤 마지막 제출을 한다.
            "mail:demo-c-notice#t2": {"source_id": "mail:demo-c-notice", "tasks": [
                {"title": "1차 결과 분석·개선안 정리", "hours": 1.5, "artifact_kind": "review",
                 "delegable": True, "auto_run": True, "origin": "agent_inferred",
                 "review_minutes": 10},
                {"title": "2차 제출 파일 점검", "hours": 0.3, "artifact_kind": "checklist",
                 "delegable": True, "auto_run": True, "origin": "agent_inferred",
                 "review_minutes": 5},
                {"title": "2차 제출", "hours": 0.2, "artifact_kind": "generic",
                 "delegable": False, "auto_run": False, "origin": "agent_inferred"},
            ]},
        }
        for ex in exs:
            sid = ex["source_id"]
            record = next((s for s in doc.get("sources", []) if s.get("source_id") == sid), {})
            # 한 원문에서 두 제출 창(1차·2차)을 만들 수 있으므로 계획 키를 따로 받는다.
            core.upsert_deadline(doc, ex,
                                 {"source_id": sid, "kind": "mail",
                                  "received_at": record.get("received_at"),
                                  "trust_level": record.get("trust_level") or "official"},
                                 now, plan=plans.get(ex.get("plan_key") or sid))
        for deadline in doc.get("deadlines", []):
            if deadline.get("status") == "DISCOVERED":
                deadline["status"] = "PLANNED"
            deadline["plan_version"] = 0
            deadline["draft_version"] = 0
            deadline["draft_hash"] = ""
        doc["meta"]["settings"]["demo"] = {"tenant_id": self.tenant_id,
                                           "base_now": T.to_iso(self.base_now),
                                           "generation": self.generation}
        self.store.save(doc)

    def deadline_ids(self) -> list[str]:
        return [d["deadline_id"] for d in self.store.load().get("deadlines", [])]

    def find_deadline(self, deadline_id: str) -> dict | None:
        return schema.find_deadline(self.store.load(), deadline_id)


class DemoSources:
    """테넌트 고정 원문 어댑터 — 외부 계정 없이 같은 시연을 반복한다(읽기 전용)."""

    name = "fixture"

    def __init__(self, tenant: Tenant):
        self.tenant = tenant

    def collect(self, now=None, mail_days: int = 14, calendar_days: int = 30,
                max_items: int = schema.MAX_ITEMS) -> dict:
        items = list(self.tenant.replay_items)[:max_items]
        return {"items": items, "failures": [], "mode": "fixture",
                "counts": {"mail": len(items), "calendar": 0, "web": 0},
                "windows": {"mail_days": mail_days, "calendar_days": calendar_days}}

    def _deny(self):
        raise MagamError(E_INPUT, "데모 모드에서는 첨부·Drive를 읽지 않습니다(합성 데이터).")

    def list_attachments(self, message_id: str) -> dict:
        self._deny()

    def fetch_attachment(self, message_id: str, attachment_id: str, name=None, download=True) -> dict:
        self._deny()

    def search_drive(self, query, max_results: int = 10, include_folders: bool = False) -> dict:
        self._deny()

    def read_drive_file(self, file_id: str, fmt: str = "txt") -> dict:
        self._deny()

    def holiday_dates(self, now=None, months: int = 6, calendar_id=None, payload=None) -> dict:
        return {"ok": True, "mode": "fixture", "count": 0, "dates": [], "filtered_anniversaries": 0}

    def busy_intervals(self, now=None, days: int = 14, calendar_id=None, payload=None) -> dict:
        return {"ok": True, "mode": "fixture", "count": 0, "intervals": []}


# =========================================================================== 관리자
class DemoManager:
    """데모 테넌트 묶음 — 생성·조회·초기화·승인 요청·웹페이지 렌더."""

    def __init__(self, root: str | Path | None = None, base_now: int | None = None,
                 daily_hours: float = DEFAULT_DAILY_HOURS,
                 ttl_minutes: int = DEFAULT_TTL_MINUTES, clock=None,
                 public_base_url: str = ""):
        self.root = Path(root) if root else Path(tempfile.mkdtemp(prefix="magam-demo-"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.base_now = int(base_now if base_now is not None else T.to_ms(*DEMO_DAY, DEMO_START_HOUR, 0))
        self.daily_hours = float(daily_hours)
        self.ttl_minutes = int(ttl_minutes)
        self.clock = clock or T.now_ms
        self.public_base_url = (public_base_url or "").rstrip("/")
        self.lock = threading.RLock()
        self._tenants: dict[str, Tenant] = {}
        self._by_session: dict[str, Tenant] = {}
        self._by_code: dict[str, Tenant] = {}
        self._bindings: dict[str, str] = {}

    # ---------------------------------------------------------------- 유틸
    def security_now(self) -> int:
        return int(self.clock())

    def _new_code(self) -> str:
        for _ in range(1000):
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
            if code not in self._by_code:
                return code
        raise MagamError(E_INPUT, "연결 코드를 만들 수 없습니다. 잠시 뒤 다시 시도해 주세요.")

    def base_url(self) -> str:
        return self.public_base_url

    # ---------------------------------------------------------------- 생성·조회
    def create(self) -> Tenant:
        with self.lock:
            tenant_id = "demo-" + secrets.token_hex(6)
            session = secrets.token_urlsafe(32)
            code = self._new_code()
            store = JsonStore(self.root / tenant_id / "store.json", daily_hours=self.daily_hours)
            tenant = Tenant(tenant_id, session, code, store, self.base_now, self.daily_hours,
                            approval_secret=secrets.token_urlsafe(24))
            tenant.seed()
            self._tenants[tenant_id] = tenant
            self._by_session[session] = tenant
            self._by_code[code] = tenant
            return tenant

    def by_session(self, token: str | None) -> Tenant | None:
        if not token:
            return None
        return self._by_session.get(str(token))

    def by_code(self, code: str | None) -> Tenant | None:
        if not code:
            return None
        value = str(code).strip().upper().replace(" ", "")
        return self._by_code.get(value)

    def get(self, tenant_id: str) -> Tenant | None:
        return self._tenants.get(tenant_id)

    def find_any(self, request_id: str | None) -> dict | None:
        """요청 ID로만 찾는다(쿠키 없는 화면의 요약용 — 테넌트 일치 검사는 apply가 한다)."""
        if not request_id:
            return None
        for tenant in self._tenants.values():
            req = tenant.approvals.get(str(request_id))
            if req is not None:
                return req
        return None

    # ---------------------------------------------------------------- 대화 바인딩
    def bound(self, conversation: str | None) -> Tenant | None:
        if not conversation:
            return None
        tid = self._bindings.get(str(conversation))
        return self._tenants.get(tid) if tid else None

    def bind(self, conversation: str, tenant: Tenant) -> None:
        if conversation:
            self._bindings[str(conversation)] = tenant.tenant_id

    # ---------------------------------------------------------------- 초기화
    def reset(self, tenant: Tenant) -> dict:
        with tenant.lock:
            invalidated = [r for r in tenant.approvals.values() if r.get("status") == "pending"]
            tenant.generation += 1
            tenant.approvals.clear()
            tenant.admin_csrf = secrets.token_urlsafe(18)
            tenant.store.reset()
            tenant.seed()
            doc = tenant.store.load()
            doc["meta"]["settings"]["demo"] = {"tenant_id": tenant.tenant_id,
                                               "base_now": T.to_iso(tenant.base_now),
                                               "generation": tenant.generation}
            tenant.store.save(doc)
            core.audit(doc, "demo_reset", self.security_now(), tenant_id=tenant.tenant_id,
                       generation=tenant.generation, invalidated=len(invalidated))
            tenant.store.save(doc)
        return {
            "ok": True, "action": "reset", "generation": tenant.generation,
            "invalidated_requests": len(invalidated),
            "tenant": self._tenant_view(tenant),
            "approval_inbox_url": self.page_url("/demo"),
            "message": ("데모를 초기화했습니다. 세대가 올라가 이전 승인 요청과 늦게 끝난 초안 생성은 "
                        "새 상태를 바꾸지 못합니다."),
        }

    def session_status(self, tenant: Tenant, action: str = "status") -> dict:
        doc = tenant.store.load()
        pending = [r for r in tenant.approvals.values() if r.get("status") == "pending"]
        return {
            "ok": True, "action": "linked" if action == "link" else "status",
            "tenant": self._tenant_view(tenant),
            "deadline_count": len(doc.get("deadlines") or []),
            "approval_pending": len(pending),
            "approval_inbox_url": self.page_url("/demo"),
            "note": ("연결 코드는 대화를 이 데모에 이어 주기만 하며 승인 권한은 없습니다. "
                     "승인은 브라우저의 데모 시작 페이지 승인함에서만 이뤄집니다."),
        }

    def _tenant_view(self, tenant: Tenant) -> dict:
        return {"tenant_id": tenant.tenant_id, "name": tenant.name,
                "generation": tenant.generation, "demo_now": T.to_iso(tenant.now_ms()),
                "daily_hours": tenant.daily_hours}

    # ---------------------------------------------------------------- 승인 요청
    def page_url(self, path: str) -> str:
        return f"{self.public_base_url}{path}" if self.public_base_url else path

    def _expires_at(self) -> int:
        return self.security_now() + max(1, self.ttl_minutes) * T.MINUTE_MS

    def _find_pending(self, tenant: Tenant, action: str, deadline_id: str,
                      content_hash: str, draft_version: int | None) -> dict | None:
        for req in tenant.approvals.values():
            if (req.get("status") == "pending" and req.get("action") == action
                    and req.get("deadline_id") == deadline_id
                    and req.get("content_hash") == content_hash
                    and (draft_version is None or int(req.get("draft_version") or 0) == int(draft_version))
                    and int(req.get("generation") or 0) == int(tenant.generation)):
                return req
        return None

    def _open_request(self, tenant: Tenant, action: str, deadline_id: str, deadline: dict,
                      content_hash: str, draft_version: int | None,
                      payload: dict | None = None, title: str = "") -> dict:
        req = {
            "request_id": secrets.token_hex(8),
            "tenant_id": tenant.tenant_id,
            "session_id": tenant.session_token,
            "action": action,
            "action_ko": ACTION_KO.get(action, action),
            "deadline_id": deadline_id,
            "deadline_name": (deadline or {}).get("name") or deadline_id,
            "title": title or (deadline or {}).get("name") or deadline_id,
            "run_id": (payload or {}).get("run_id") or "",
            "task_ids": list((payload or {}).get("task_ids") or []),
            "task_titles": list((payload or {}).get("task_titles") or []),
            "content_hash": content_hash,
            "draft_version": int(draft_version or 0),
            "plan_version": int((deadline or {}).get("plan_version") or 0),
            "generation": int(tenant.generation),
            "status": "pending",
            "created_at": self.security_now(),
            "expires_at": self._expires_at(),
            "csrf": secrets.token_urlsafe(24),
            "payload": dict(payload or {}),
            "approved_at": None,
        }
        tenant.approvals[req["request_id"]] = req
        return req

    def open_draft_requests(self, tenant: Tenant) -> list[dict]:
        """승인 대기 초안(run awaiting_review)마다 승인 요청을 만들거나 같은 요청을 재사용한다."""
        doc = tenant.store.load()
        self.invalidate_stale(tenant, doc)
        out: list[dict] = []
        with tenant.lock:
            for did, run in (doc.get("meta", {}).get("runs") or {}).items():
                if not isinstance(run, dict) or run.get("status") != "awaiting_review":
                    continue
                deadline = schema.find_deadline(doc, did)
                if deadline is None:
                    continue
                bodies, titles, tids = {}, [], []
                for tid in run.get("task_ids") or []:
                    task = schema.find_task(deadline, tid) or {}
                    bodies[str(tid)] = ((task.get("artifact") or {}).get("body_markdown") or "")
                    titles.append(task.get("title") or str(tid))
                    tids.append(str(tid))
                digest = core.artifact_digest(bodies)
                dv = int(deadline.get("draft_version") or 0)
                req = self._find_pending(tenant, "draft_approval", did, digest, dv)
                if req is None:
                    req = self._open_request(
                        tenant, "draft_approval", did, deadline, digest, dv,
                        payload={"run_id": run.get("run_id") or "", "task_ids": tids,
                                 "task_titles": titles},
                        title=deadline.get("name") or did)
                out.append(self.public(req))
        return out

    def open_confirm_request(self, tenant: Tenant, doc: dict, args: dict, now: int) -> dict:
        """접수 확인 요청 — 먼저 서버가 근거를 검증하고, 완료는 **웹 승인** 뒤에만 기록한다.

        · 근거가 어긋나면(다른 공고ID·회차) 차단하고 승인 요청을 만들지 않는다.
        · 근거가 없으면(식별 정보 미기재) '사용자 확인 완료(근거 없음)' 승인 요청을 만든다.
        · 근거가 맞으면 '접수 확정' 승인 요청을 만든다.
        """
        did = str(args.get("deadline_id") or "")
        deadline = schema.find_deadline(doc, did)
        if deadline is None:
            raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {did}")
        probe_settings = dict(tenant.settings())
        probe_settings.update({"require_confirm_approval": False, "approval_secret": ""})
        probe = schema.clone(doc)
        submitted_at = args.get("submitted_at")
        evidence = dict(args.get("evidence") or {})
        ids = args.get("completed_task_ids")
        probe_now = tenant.now_for(submitted_at)
        try:
            verdict = core.confirm_submission(probe, did, submitted_at, evidence, probe_now,
                                              approval=None, settings=probe_settings,
                                              security_now=self.security_now(),
                                              completed_task_ids=ids)
        except MagamError as exc:
            detail = exc.extra or {}
            if isinstance(detail.get("detail"), dict):
                detail = detail["detail"]
            if exc.code in (E_NO_EVIDENCE, E_MATCH_FAILED) and detail.get("user_confirmable"):
                payload = {"submitted_at": submitted_at, "evidence": {},
                           "quote": "", "source_id": "",
                           "completed_task_ids": core.normalize_completed_task_ids(ids),
                           "reason": (evidence.get("quote") or "")[:120]}
                digest = self._confirm_digest(did, submitted_at, "", "", payload["completed_task_ids"])
                req = self._find_pending(tenant, "user_confirm_no_evidence", did, digest, None)
                if req is None:
                    req = self._open_request(
                        tenant, "user_confirm_no_evidence", did, deadline, digest, None,
                        payload=payload, title=deadline.get("name") or did)
                out = exc.to_dict()
                out["user_confirm"] = self.public(req)
                out["message"] = (
                    "접수 근거에 공고ID·회차 같은 식별 정보가 없어 자동 확정할 수 없습니다. "
                    "사용자가 직접 확인했다면 데모 시작 페이지 승인함에서 "
                    "'사용자 확인 완료(근거 없음)'으로 처리할 수 있습니다(접수 확정과 구분 집계).")
                return out
            return exc.to_dict()

        payload = {"submitted_at": submitted_at, "evidence": evidence,
                   "quote": (evidence.get("quote") or ""),
                   "source_id": (evidence.get("source_id") or ""),
                   "completed_task_ids": core.normalize_completed_task_ids(ids),
                   "reason": ""}
        digest = self._confirm_digest(did, submitted_at, payload["source_id"], payload["quote"],
                                      payload["completed_task_ids"])
        req = self._find_pending(tenant, "confirm_submission", did, digest, None)
        if req is None:
            req = self._open_request(tenant, "confirm_submission", did, deadline, digest, None,
                                     payload=payload, title=deadline.get("name") or did)
        return {
            "ok": False,
            "error": {"code": E_APPROVAL_REQUIRED,
                      "message": ("접수 확정은 LLM 바깥 웹페이지에서만 이뤄집니다. "
                                  "데모 시작 페이지 승인함에서 승인해 주세요."),
                      "retryable": False},
            "approval_request": self.public(req),
            "validation": {
                "matched_count": verdict.get("matched_count"),
                "applicable": len(verdict.get("match") or {}),
                "match_basis": verdict.get("match_basis"),
                "receipt_word": verdict.get("receipt_word"),
                "received_at": verdict.get("received_at"),
                "received_at_source": verdict.get("received_at_source"),
                "on_time": verdict.get("on_time"),
                "submitted_at": verdict.get("submitted_at"),
            },
            "message": ("근거 검증을 통과했습니다. 승인함에서 '접수 확정'을 승인하면 "
                        "접수 시각과 근거가 함께 기록됩니다."),
        }

    def _confirm_digest(self, deadline_id: str, submitted_at, source_id: str, quote: str,
                        completed_ids) -> str:
        blob = "|".join([str(deadline_id), str(submitted_at or ""), str(source_id or ""),
                         str(quote or ""), ",".join(completed_ids or [])])
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]

    # ---------------------------------------------------------------- 상태·무효화
    def invalidate_stale(self, tenant: Tenant, doc: dict | None = None) -> None:
        doc = doc if isinstance(doc, dict) else tenant.store.load()
        for req in tenant.approvals.values():
            if req.get("status") != "pending":
                continue
            if int(req.get("generation") or 0) != int(tenant.generation):
                req["status"] = "invalidated"
                continue
            deadline = schema.find_deadline(doc, req.get("deadline_id") or "")
            if deadline is None:
                req["status"] = "invalidated"
                continue
            if req["action"] == "draft_approval":
                bodies = {}
                for tid in req.get("task_ids") or []:
                    task = schema.find_task(deadline, tid) or {}
                    bodies[str(tid)] = ((task.get("artifact") or {}).get("body_markdown") or "")
                if (int(deadline.get("draft_version") or 0) != int(req.get("draft_version") or 0)
                        or core.artifact_digest(bodies) != req.get("content_hash")):
                    req["status"] = "invalidated"
            elif deadline.get("status") in schema.DONE_STATUS:
                req["status"] = "invalidated"

    def public(self, req: dict) -> dict:
        """도구 응답·JSON에 나가는 승인 요청 모양 — 토큰·CSRF·세션은 없고 ID와 해시만."""
        return {
            "request_id": req["request_id"],
            "action": req["action"],
            "action_ko": req["action_ko"],
            "deadline_id": req["deadline_id"],
            "deadline_name": req["deadline_name"],
            "task_ids": list(req.get("task_ids") or []),
            "content_hash": req["content_hash"],
            "draft_version": req.get("draft_version"),
            "plan_version": req.get("plan_version"),
            "status": req["status"],
            "expires_at": T.to_iso(req["expires_at"]),
            "url": self.page_url(f"/approve/{req['request_id']}"),
        }

    def approval_status(self, tenant: Tenant) -> list[dict]:
        self.invalidate_stale(tenant)
        rows = [self.public(r) for r in tenant.approvals.values()]
        rows.sort(key=lambda r: (r.get("status") != "pending", r.get("expires_at") or ""))
        return rows[:20]

    def pending_for_page(self, tenant: Tenant) -> list[dict]:
        """승인함 표시용 — 쿠키 소유 브라우저에만 초안 전문을 붙인다."""
        self.invalidate_stale(tenant)
        doc = tenant.store.load()
        out = []
        for req in tenant.approvals.values():
            if req.get("status") != "pending":
                continue
            row = self.public(req)
            row["csrf"] = req["csrf"]
            row["generation"] = req["generation"]
            row["bodies"] = []
            deadline = schema.find_deadline(doc, req.get("deadline_id") or "") or {}
            for tid in req.get("task_ids") or []:
                task = schema.find_task(deadline, tid) or {}
                art = task.get("artifact") or {}
                row["bodies"].append({"task_id": tid,
                                      "title": task.get("title") or art.get("title") or tid,
                                      "body": art.get("body_markdown") or ""})
            out.append(row)
        out.sort(key=lambda r: r.get("expires_at") or "")
        return out

    # ---------------------------------------------------------------- 승인 적용
    def detail_for_page(self, tenant: Tenant, request_id: str) -> dict | None:
        """승인 페이지 렌더용 — 쿠키 소유 브라우저에만 붙이는 초안 전문과 CSRF."""
        req = self.request_for(tenant, request_id)
        if req is None:
            return None
        row = dict(req)
        doc = tenant.store.load()
        deadline = schema.find_deadline(doc, req.get("deadline_id") or "") or {}
        bodies = []
        for tid in req.get("task_ids") or []:
            task = schema.find_task(deadline, tid) or {}
            art = task.get("artifact") or {}
            bodies.append({"task_id": tid, "title": task.get("title") or art.get("title") or tid,
                           "body": art.get("body_markdown") or ""})
        row["_bodies"] = bodies
        return row

    def request_for(self, tenant: Tenant | None, request_id: str) -> dict | None:
        if tenant is None or not request_id:
            return None
        req = tenant.approvals.get(str(request_id))
        if req is None or req.get("tenant_id") != tenant.tenant_id:
            return None
        return req

    def apply(self, tenant: Tenant | None, request_id: str, csrf: str | None,
              claimed_action: str | None = None) -> dict:
        """웹 승인 POST 한 건 — ①세션 테넌트 ②CSRF ③요청 유효성(만료·1회·세대·초안 버전)."""
        if tenant is None:
            raise MagamError(E_APPROVAL_REQUIRED,
                             "브라우저 세션이 없습니다. 데모 시작 페이지에서 승인하세요.")
        req = self.request_for(tenant, request_id)
        if req is None:
            raise MagamError(E_NOT_FOUND,
                             "승인 요청을 찾을 수 없습니다(만료되었거나 데모가 초기화되었습니다).")
        if int(req.get("generation") or 0) != int(tenant.generation):
            raise MagamError(E_STALE_GENERATION,
                             "데모가 초기화되어 이전 승인 요청은 사용할 수 없습니다.")
        if req.get("tenant_id") != tenant.tenant_id or req.get("session_id") != tenant.session_token:
            raise MagamError(E_APPROVAL_REQUIRED, "다른 브라우저 세션의 승인 요청입니다.")
        if req.get("status") != "pending":
            raise MagamError(E_APPROVAL_REQUIRED, "이미 처리된 승인 요청입니다(1회용).")
        if claimed_action and str(claimed_action) != req.get("action"):
            raise MagamError(E_APPROVAL_REQUIRED,
                             "승인 행위 종류가 요청과 다릅니다(다른 행위의 승인 재사용은 거부됩니다).")
        if not csrf or not secrets.compare_digest(str(csrf), str(req.get("csrf") or "")):
            raise MagamError(E_APPROVAL_REQUIRED,
                             "CSRF 토큰이 맞지 않습니다. 데모 시작 페이지를 새로 열어 다시 시도해 주세요.")
        if self.security_now() > int(req.get("expires_at") or 0):
            req["status"] = "expired"
            raise MagamError(E_APPROVAL_REQUIRED,
                             "승인 요청이 만료되었습니다. 초안을 다시 만들어 주세요.")
        with tenant.lock:
            if int(req.get("generation") or 0) != int(tenant.generation):
                raise MagamError(E_STALE_GENERATION,
                                 "데모가 초기화되어 이전 승인 요청은 사용할 수 없습니다.")
            doc = tenant.store.load()
            result = self._apply_locked(tenant, req, doc)
            tenant.store.save(doc)
            self.invalidate_stale(tenant, doc)
        req["status"] = "approved"
        req["approved_at"] = T.to_iso(self.security_now())
        return {"ok": True, "request": self.public(req), "status": "approved",
                "result": result,
                "message": f"{req['action_ko']}을 승인해 기록했습니다."}

    def _apply_locked(self, tenant: Tenant, req: dict, doc: dict) -> dict:
        sec = self.security_now()
        did = req["deadline_id"]
        deadline = schema.find_deadline(doc, did)
        if deadline is None:
            raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {did}")
        settings = tenant.settings()
        if req["action"] == "draft_approval":
            bodies = {}
            for tid in req.get("task_ids") or []:
                task = schema.find_task(deadline, tid) or {}
                bodies[str(tid)] = ((task.get("artifact") or {}).get("body_markdown") or "")
            if (int(deadline.get("draft_version") or 0) != int(req.get("draft_version") or 0)
                    or core.artifact_digest(bodies) != req.get("content_hash")):
                req["status"] = "invalidated"
                raise MagamError(E_APPROVAL_REQUIRED,
                                 "초안 내용이 바뀌어 기존 승인이 무효가 되었습니다. 새 초안으로 다시 승인해 주세요.")
            approval = core.issue_approval(doc, did, tenant.approval_secret, action="approve",
                                           now=sec, ttl_minutes=5)
            out = core.execute_delegated_task(doc, did, "approve", tenant.now_ms(),
                                              approval=approval, settings=settings,
                                              security_now=sec)
            core.audit(doc, "web_approve_draft", sec, deadline_id=did,
                       request_id=req["request_id"], sender="browser_session")
            return {"kind": "draft_approval", "deadline_id": did,
                    "run_id": out.get("run_id"), "status": deadline.get("status"),
                    "approved_task_ids": req.get("task_ids") or [],
                    "net_saved_hours": out.get("net_saved_hours"),
                    "message": "초안을 승인했습니다. 외부로 나간 것은 없습니다."}
        payload = req.get("payload") or {}
        submitted_at = payload.get("submitted_at")
        if req["action"] == "confirm_submission":
            evidence = payload.get("evidence") or {}
            ids = payload.get("completed_task_ids") or []
            approval = core.issue_confirm_approval(
                doc, did, submitted_at, evidence, tenant.approval_secret,
                now=sec, ttl_minutes=5, completed_task_ids=ids)
            out = core.confirm_submission(doc, did, submitted_at, evidence,
                                          tenant.now_for(submitted_at), approval=approval,
                                          settings=settings, security_now=sec,
                                          completed_task_ids=ids)
            core.audit(doc, "web_approve_confirm", sec, deadline_id=did,
                       request_id=req["request_id"], sender="browser_session")
            return {"kind": "confirm_submission", "deadline_id": did,
                    "status": out.get("status"), "on_time": out.get("on_time"),
                    "matched_count": out.get("matched_count"),
                    "counted_as": "receipt_confirmed",
                    "message": "접수 근거를 대조해 접수 확정으로 기록했습니다."}
        # 사용자 확인 완료(근거 없음)
        ids = payload.get("completed_task_ids") or []
        approval = core.issue_confirm_approval(
            doc, did, submitted_at, {}, tenant.approval_secret, now=sec, ttl_minutes=5,
            completed_task_ids=ids)
        out = core.confirm_without_evidence(
            doc, did, submitted_at, tenant.now_for(submitted_at), completed_task_ids=ids,
            approval=approval, settings=settings, security_now=sec,
            reason=payload.get("reason") or "근거 원문에 공고ID·회차가 없음",
            submitted_by="browser_session")
        core.audit(doc, "web_approve_user_confirm", sec, deadline_id=did,
                   request_id=req["request_id"], sender="browser_session")
        return {"kind": "user_confirm_no_evidence", "deadline_id": did,
                "status": out.get("status"), "on_time": out.get("on_time"),
                "counted_as": "user_confirmed",
                "message": "사용자 확인 완료(근거 없음)로 기록했습니다. 병목·브리핑에서 제외됩니다."}


# =========================================================================== 웹페이지
_CSS = """
:root{color-scheme:light}
*{box-sizing:border-box}
body{margin:0;padding:24px;font:15px/1.55 -apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;
     background:#f6f7f9;color:#171a1f}
main{max-width:760px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px}
h2{font-size:17px;margin:26px 0 10px}
.chip{display:inline-block;padding:3px 10px;border-radius:999px;background:#e8eefc;color:#24439a;font-size:12px;font-weight:600}
.warn{margin:14px 0;padding:12px 14px;background:#fff6e5;border:1px solid #f0d9a8;border-radius:10px}
.code{margin:16px 0;padding:16px;background:#111826;color:#fff;border-radius:14px}
.code .label{font-size:12px;opacity:.7;letter-spacing:.08em}
.codeval{font:700 34px/1.2 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.22em;margin:6px 0 8px}
.code p{margin:0;font-size:13px;opacity:.8}
article{padding:16px;background:#fff;border:1px solid #e3e6ea;border-radius:12px;margin:0 0 12px}
article h3{margin:0 0 8px;font-size:15px}
dl{display:grid;grid-template-columns:88px 1fr;gap:4px 12px;margin:0 0 10px;font-size:13px}
dt{color:#5d6470}
dd{margin:0}
code{font:13px ui-monospace,SFMono-Regular,Menlo,monospace;background:#f1f3f6;padding:2px 6px;border-radius:6px}
pre{white-space:pre-wrap;word-break:break-word;background:#0f1420;color:#e9eef7;padding:14px;border-radius:10px;
    font:13px/1.6 ui-monospace,SFMono-Regular,Menlo,monospace;max-height:420px;overflow:auto}
details{margin:6px 0 12px}
summary{cursor:pointer;font-size:13px;color:#24439a}
button{font:600 14px -apple-system,sans-serif;padding:10px 18px;border-radius:10px;border:0;
       background:#1f4bd8;color:#fff;cursor:pointer}
button.ghost{background:#eef1f5;color:#2b3140}
button.danger{background:#f3e7e7;color:#9b2b2b}
form.inline{display:inline;margin-right:8px}
.empty{padding:18px;background:#fff;border:1px dashed #cfd4db;border-radius:12px;color:#5d6470}
.done{padding:14px 16px;background:#eaf5ee;border:1px solid #bfe0cb;border-radius:12px}
.err{padding:14px 16px;background:#fdecec;border:1px solid #f2c4c4;border-radius:12px}
.foot{margin-top:22px;font-size:12px;color:#6b7280}
a{color:#1f4bd8}
"""


def _page(title: str, body: str) -> str:
    return ("<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>{html.escape(title)}</title><style>{_CSS}</style>"
            "<meta http-equiv=\"refresh\" content=\"15\"></head>"
            f"<body><main>{body}</main></body></html>")


def _short_hash(value: str | None) -> str:
    return (value or "")[:12] or "-"


def page_start(tenant: Tenant, pending: list[dict], generation_note: str = "") -> str:
    """데모 시작 페이지 — 연결 코드와 승인함(초안 전문·승인 POST)."""
    rows = []
    for req in pending:
        bodies = ""
        for art in req.get("bodies") or []:
            bodies += (f"<h4 style=\"margin:14px 0 4px;font-size:13px\">"
                       f"{html.escape(art.get('title') or '')}</h4>"
                       f"<pre>{html.escape(art.get('body') or '')}</pre>")
        if bodies:
            bodies = f"<details><summary>초안 전문 보기</summary>{bodies}</details>"
        rows.append(
            "<article>"
            f"<h3>[{html.escape(req['action_ko'])}] {html.escape(req['deadline_name'])}</h3>"
            "<dl>"
            f"<dt>대상 건</dt><dd>{html.escape(req['deadline_id'])} · {html.escape(req['deadline_name'])}</dd>"
            f"<dt>행위</dt><dd>{html.escape(req['action_ko'])}</dd>"
            f"<dt>내용 해시</dt><dd><code>{html.escape(_short_hash(req.get('content_hash')))}</code></dd>"
            f"<dt>초안 버전</dt><dd>{html.escape(str(req.get('draft_version')))}</dd>"
            f"<dt>만료</dt><dd>{html.escape(req.get('expires_at') or '')}</dd>"
            "</dl>"
            f"{bodies}"
            "<form class=\"inline\" method=\"post\" action=\"/demo/approve\">"
            f"<input type=\"hidden\" name=\"request_id\" value=\"{html.escape(req['request_id'])}\">"
            f"<input type=\"hidden\" name=\"action\" value=\"{html.escape(req['action'])}\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{html.escape(req['csrf'])}\">"
            "<button type=\"submit\">승인</button></form>"
            "</article>")

    inbox = "".join(rows) if rows else (
        "<div class=\"empty\">지금은 승인 대기 건이 없습니다. 채팅에서 초안을 만들면 "
        "여기에 나타납니다(15초마다 자동 갱신).</div>")
    body = (
        "<h1>마감지킴이 데모</h1>"
        "<span class=\"chip\">합성 데이터 · 로그인 없음</span>"
        "<p class=\"warn\">이 탭은 <b>승인함</b>입니다. 닫지 마세요. "
        "승인은 이 승인함(또는 같은 브라우저에서 연 승인 링크)에서만 이뤄지고, "
        "채팅(LLM)은 승인 상태를 바꿀 수 없습니다.</p>"
        "<section class=\"code\">"
        "<div class=\"label\">연결 코드</div>"
        f"<div class=\"codeval\">{html.escape(tenant.code)}</div>"
        "<p>이 6자리를 채팅에 붙여 넣으세요. 연결 코드는 대화를 이 데모에 이어 주기만 하며 "
        "승인 권한은 없습니다.</p></section>"
        + (f"<div class=\"done\">{html.escape(generation_note)}</div>" if generation_note else "")
        + f"<h2>승인 대기 {len(pending)}건</h2>"
        "<form class=\"inline\" method=\"get\" action=\"/demo\"><button class=\"ghost\" "
        "type=\"submit\">새로고침</button></form>"
        "<form class=\"inline\" method=\"post\" action=\"/demo/reset\">"
        f"<input type=\"hidden\" name=\"csrf\" value=\"{html.escape(tenant.admin_csrf)}\">"
        "<button class=\"danger\" type=\"submit\">데모 초기화</button></form>"
        f"<div style=\"margin-top:12px\">{inbox}</div>"
        "<p class=\"foot\">생성 " + html.escape(tenant.created_at) + " · 세대 "
        + html.escape(str(tenant.generation)) + " · 기준 시각 "
        + html.escape(T.to_iso(tenant.now_ms())) + " · 저장 위치는 이 테넌트 전용입니다.</p>")
    return _page("마감지킴이 데모 시작", body)


def page_approve(req: dict | None, owned: bool, reason: str = "") -> str:
    """승인 페이지 — 쿠키 소유 브라우저에만 버튼·초안 전문·CSRF를 보여 준다."""
    if req is None:
        body = ("<h1>승인할 수 없습니다</h1>"
                "<div class=\"err\">요청을 찾을 수 없습니다(만료되었거나 데모가 초기화되었습니다).</div>"
                "<p class=\"foot\"><a href=\"/demo\">데모 시작 페이지 열기</a></p>")
        return _page("승인할 수 없습니다", body)
    head = (f"<h1>{html.escape(req['action_ko'])}</h1>"
            f"<span class=\"chip\">합성 데이터 · 데모</span>"
            "<dl style=\"margin-top:16px\">"
            f"<dt>대상 건</dt><dd>{html.escape(req['deadline_name'])}</dd>"
            f"<dt>마감ID</dt><dd><code>{html.escape(req['deadline_id'])}</code></dd>"
            f"<dt>행위</dt><dd>{html.escape(req['action_ko'])}</dd>"
            f"<dt>내용 해시</dt><dd><code>{html.escape(_short_hash(req.get('content_hash')))}</code></dd>"
            f"<dt>만료</dt><dd>{html.escape(T.to_iso(req.get('expires_at')) or '')}</dd>"
            f"<dt>상태</dt><dd>{html.escape(STATUS_KO.get(req.get('status') or '', req.get('status') or ''))}</dd>"
            "</dl>")
    if not owned:
        body = head + (
            "<div class=\"warn\">이 브라우저에는 데모 세션 쿠키가 없습니다. "
            "승인은 <b>데모 시작 페이지에서 승인하세요</b>. "
            "여기서는 요약만 보여 주며 본문·승인 버튼은 표시하지 않습니다.</div>"
            "<p><a href=\"/demo\">데모 시작 페이지 열기</a> — 연결 코드와 승인함이 있는 그 탭에서 승인합니다.</p>")
        return _page("승인 페이지", body)
    if req.get("status") != "pending":
        body = head + (f"<div class=\"done\">이미 처리된 요청입니다(상태: "
                       f"{html.escape(STATUS_KO.get(req.get('status') or '', req.get('status') or ''))}, 1회용).</div>"
                       "<p><a href=\"/demo\">승인함으로</a></p>")
        return _page("이미 처리된 요청", body)
    bodies = ""
    for art in req.get("_bodies") or []:
        bodies += (f"<h4 style=\"margin:14px 0 4px;font-size:13px\">"
                   f"{html.escape(art.get('title') or '')}</h4>"
                   f"<pre>{html.escape(art.get('body') or '')}</pre>")
    note = f"<div class=\"err\">{html.escape(reason)}</div>" if reason else ""
    body = head + note + (bodies or "<p class=\"foot\">이 행위에는 초안 본문이 없습니다(근거 확인 요청).</p>") + (
        "<form method=\"post\" action=\"/approve/" + html.escape(req["request_id"]) + "\">"
        f"<input type=\"hidden\" name=\"action\" value=\"{html.escape(req['action'])}\">"
        f"<input type=\"hidden\" name=\"csrf\" value=\"{html.escape(req['csrf'])}\">"
        "<button type=\"submit\">승인</button></form>"
        "<p class=\"foot\">승인은 1회만 유효합니다. 페이지를 새로 여는 것만으로는 승인되지 않습니다.</p>")
    return _page("승인 페이지", body)


def page_result(ok: bool, title: str, message: str) -> str:
    cls = "done" if ok else "err"
    body = (f"<h1>{html.escape(title)}</h1><div class=\"{cls}\">{html.escape(message)}</div>"
            "<p><a href=\"/demo\">데모 시작 페이지(승인함)로</a></p>")
    return _page(title, body)


def cookie_header(tenant: Tenant, secure: bool = True, max_age: int = 24 * 3600) -> str:
    """세션 쿠키 — HttpOnly(스크립트 접근 차단) · SameSite=Lax · 기본 Secure."""
    parts = [f"{SESSION_COOKIE}={tenant.session_token}", "Path=/", "HttpOnly", "SameSite=Lax",
             f"Max-Age={int(max_age)}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)
