"""P0·P1 잔여 결함 회귀 테스트 — v0.4.0.

이전 라운드(215 tests)에서 남은 결함을 **재현 → 차단**으로 고정한다.

  R-P0-1  접수 확인 계약 완결 — 미완료 작업·서버 수신 시각·부정문/조건부·복수 번호·사용자 승인
  R-P0-2  보안 시각 분리 — 호출자 now는 계산용, 만료·발송 한도·감사 로그는 서버 실제 시각
  R-P0-3  상태 변경 직렬화 — 동시 승인·동시 발송·동시 저장, 발송 후 저장 실패 재발송 방어
  R-P1-1  시간 입력 공유 — Agent가 수집한 holidays/busy를 개별 compute가 같은 스냅샷으로 사용
  R-P1-2  동적 초안 경로 — MCP 개별 run도 서버 LLM 사용, 고정 양식은 template로 구분
  R-P1-3  근거 검증 — 원문에 없는 기관·회차·공고ID·날짜 미확정, 인용 전체 일치, 수치 미검증 표시
  R-P1-4  저장소 제약 — Notion 모드에서 수집 원문(sources) 보존 → confirm_submission 동작
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import agent, collect as collect_mod, core, fixtures  # noqa: E402
from magam import llm as llm_mod                                # noqa: E402
from magam import schema, server, tools                         # noqa: E402
from magam import timeutil as T                                 # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore      # noqa: E402
from magam.adapters.store_notion import NotionStore             # noqa: E402
from magam.errors import MagamError                             # noqa: E402

BASE = fixtures.DEFAULT_BASE
NOW = T.to_ms(2026, 12, 4, 18, 30)
SECRET = "residual-test-secret"


# =========================================================================== 도우미
class RecordingSender:
    name = "recording"

    def __init__(self, delay: float = 0.0):
        self.calls: list[dict] = []
        self.delay = delay

    def send(self, *, channel: str, text: str, now: int) -> dict:
        if self.delay:
            import time as _time
            _time.sleep(self.delay)
        self.calls.append({"channel": channel, "text": text, "now": now})
        return {"ok": True, "sent": True, "message_id": f"m-{len(self.calls)}"}


def new_doc() -> dict:
    return schema.new_doc()


def collect_fixtures(doc: dict, now: int = NOW) -> dict:
    src = FixtureGoogleSources(BASE)
    res = src.collect(now=now)
    return collect_mod.collect_sources(doc, now, raw_items=res["items"], failures=res["failures"])


def ingest(doc: dict, ids=None, now: int = NOW) -> dict:
    exs = {e["source_id"]: e for e in fixtures.extractions(BASE)}
    plans = {p["source_id"]: p for p in fixtures.plans(BASE)}
    out = {}
    for sid in (ids or list(exs)):
        if sid not in exs:
            continue
        src = fixtures.source_for(sid, BASE)
        out[sid] = core.upsert_deadline(doc, exs[sid],
                                        {"source_id": sid, "kind": src["kind"],
                                         "received_at": src["received_at"],
                                         "trust_level": src["trust_level"]},
                                        now, plan=plans.get(sid))
    return out


def by_action(doc: dict, action: str) -> dict:
    for d in doc["deadlines"]:
        if d.get("action") == action:
            return d
    raise AssertionError(f"마감 없음: {action}")


def add_receipt(doc: dict, *, subject: str, body: str, quote: str, sid: str,
                received_at=None, now: int = 0) -> dict:
    item = {"source_id": sid, "kind": "mail", "received_at": received_at or T.to_iso(now),
            "from_label": "support@example.org", "subject": subject, "body": body,
            "quote": quote, "trust_level": "official"}
    collect_mod.collect_sources(doc, now, raw_items=[item])
    return item


class GovCase(unittest.TestCase):
    """서류 보완 회신 마감 + 접수 확인 메일 — 접수 확인 테스트 공통 준비."""

    def setUp(self):
        self.doc = new_doc()
        collect_fixtures(self.doc)
        ingest(self.doc, ids=["mail:m4", "mail:m1"])
        self.gov = by_action(self.doc, "서류 보완 회신")
        self.did = self.gov["deadline_id"]
        self.submitted = T.to_iso(T.to_ms(2026, 12, 9, 17, 40))
        self.now = T.to_ms(2026, 12, 9, 18, 20)
        add_receipt(self.doc, now=self.now,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다. 접수번호: RCPT-2026-7788",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:r1")
        self.completed = [t["task_id"] for t in self.gov.get("tasks", [])
                          if t.get("status") != "done" and not core.is_submission_task(t)]

    def confirm(self, **over):
        args = {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."}
        args.update(over.pop("evidence", {}))
        return core.confirm_submission(self.doc, self.did, over.pop("submitted_at", self.submitted),
                                       args, over.pop("now", self.now),
                                       completed_task_ids=over.pop("completed_task_ids", self.completed),
                                       approval=over.pop("approval", None),
                                       settings=over.pop("settings", None),
                                       security_now=over.pop("security_now", None))


# =========================================================================== R-P0-1
class TestReceiptContractComplete(GovCase):
    def test_unfinished_user_task_blocks_confirm(self):
        with self.assertRaises(MagamError) as ctx:
            self.confirm(completed_task_ids=[])
        self.assertEqual(ctx.exception.code, "E_STATE")
        self.assertIn("미완료 작업", ctx.exception.message)
        self.assertEqual(self.gov["status"], "DISCOVERED")

    def test_completed_task_ids_allow_confirm_and_only_submission_tasks_close(self):
        res = self.confirm()
        self.assertTrue(res["ok"])
        self.assertEqual(self.gov["status"], "CONFIRMED")
        self.assertEqual(set(res["completed_task_ids"]), set(self.completed))
        for tid in self.completed:
            task = schema.find_task(self.gov, tid)
            self.assertEqual(task["status"], "done")
            self.assertIn("사용자 확인", task["evidence"])
        for tid in res["closed_submission_tasks"]:
            task = schema.find_task(self.gov, tid)
            self.assertIn("검증된 접수 근거", task["evidence"])
        self.assertTrue(res["closed_submission_tasks"])

    def test_submission_task_cannot_be_attested_as_done(self):
        submission = [t for t in self.gov["tasks"] if core.is_submission_task(t)]
        self.assertTrue(submission)
        with self.assertRaises(MagamError) as ctx:
            self.confirm(completed_task_ids=[submission[0]["task_id"]])
        self.assertEqual(ctx.exception.code, "E_INPUT")

    def test_server_received_at_beats_caller_value(self):
        # 서버 기록은 10:00 수신(제출 전 안내). 호출자가 18:15로 주장해도 통하지 않는다.
        add_receipt(self.doc, now=T.to_ms(2026, 12, 9, 18, 21),
                    subject="[정부지원 과제] 사업계획서 보완 서류 안내",
                    body="보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:r-early",
                    received_at=T.to_iso(T.to_ms(2026, 12, 9, 10, 0)))
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-early",
                                   "received_at": T.to_iso(T.to_ms(2026, 12, 9, 18, 15))})
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("수신 시각", ctx.exception.message)

    def test_time_compared_even_without_submission_record(self):
        self.assertIsNone(self.gov.get("submitted_at_ms"))
        add_receipt(self.doc, now=T.to_ms(2026, 12, 9, 18, 21),
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:r-early2",
                    received_at=T.to_iso(T.to_ms(2026, 12, 9, 9, 0)))
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-early2"})
        self.assertEqual(ctx.exception.code, "E_CONFLICT")

    def test_failure_notice_is_not_receipt(self):
        add_receipt(self.doc, now=self.now,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 실패 안내",
                    body="제출하신 보완 서류가 접수되지 않았습니다. 추가 확인이 필요합니다.",
                    quote="제출하신 보완 서류가 접수되지 않았습니다.", sid="mail:r-fail")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-fail",
                                   "quote": "제출하신 보완 서류가 접수되지 않았습니다."})
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")
        self.assertIn("접수 확인 신호", ctx.exception.message)

    def test_conditional_notice_is_not_receipt(self):
        add_receipt(self.doc, now=self.now,
                    subject="[정부지원 과제] 사업계획서 보완 서류 조건부 접수 안내",
                    body="예산 산출 근거를 추가 제출하면 접수됩니다.",
                    quote="예산 산출 근거를 추가 제출하면 접수됩니다.", sid="mail:r-cond")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-cond",
                                   "quote": "예산 산출 근거를 추가 제출하면 접수됩니다."})
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")

    def test_weak_receipt_mention_is_not_success(self):
        add_receipt(self.doc, now=self.now,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인 방법 안내",
                    body="접수 확인은 마이페이지에서 가능합니다.",
                    quote="접수 확인은 마이페이지에서 가능합니다.", sid="mail:r-weak")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-weak",
                                   "quote": "접수 확인은 마이페이지에서 가능합니다."})
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")

    def test_receipt_phrase_matrix(self):
        cases = {
            "보완 서류를 정상 접수했습니다. 접수번호: RCPT-2026-7788": True,
            "귀하의 지원서가 정상적으로 접수되었습니다.": True,
            "등록이 완료되었습니다.": True,
            "누락 없이 정상 접수되었습니다.": True,
            "보완 서류를 정상 접수했습니다. 단, 예산 산출 근거는 접수되지 않았습니다.": False,
            "제출하신 서류가 접수되지 않았습니다.": False,
            "접수 취소 처리되었습니다.": False,
            "접수 실패 안내": False,
            "접수 예정입니다.": False,
            "추가 서류를 제출하면 접수됩니다.": False,
            "접수 확인은 마이페이지에서 가능합니다.": False,
        }
        for text, expected in cases.items():
            self.assertEqual(core._receipt_signals(text)["has_success"], expected, text)

    def test_multiple_notice_ids_are_ambiguous(self):
        self.gov["notice_id"] = "GOV-2026-1"
        add_receipt(self.doc, now=self.now,
                    subject="[정부지원 과제] 사업계획서 접수 확인 (공고번호: GOV-2026-1)",
                    body="공고번호: GOV-2026-1 보완 서류를 정상 접수했습니다. "
                         "다른 건: 공고번호: GOV-2026-2 는 접수 완료되었습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:r-multi-notice")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-multi-notice"})
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("여러 개", json.dumps(ctx.exception.extra, ensure_ascii=False))

    def test_multiple_receipt_ids_are_ambiguous(self):
        add_receipt(self.doc, now=self.now,
                    subject="[정부지원 과제] 사업계획서 접수 확인",
                    body="사업계획서 보완 서류를 정상 접수했습니다. 접수번호: RCPT-2026-7788 "
                         "접수번호: RCPT-2026-9999",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:r-multi-receipt")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:r-multi-receipt"})
        self.assertEqual(ctx.exception.code, "E_CONFLICT")

    # ---------------------------------------------------------------- 사용자 승인 경계
    def test_confirm_requires_user_approval_when_secret_is_set(self):
        settings = {"approval_secret": SECRET}
        with self.assertRaises(MagamError) as ctx:
            self.confirm(settings=settings)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

        approval = core.issue_confirm_approval(
            self.doc, self.did, self.submitted,
            {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."},
            SECRET, now=self.now, completed_task_ids=self.completed)
        res = self.confirm(settings=settings, approval=approval)
        self.assertTrue(res["user_approval_verified"])
        self.assertEqual(res["confirmed_by"], "user")

    def test_confirm_approval_is_bound_to_quote_and_single_use(self):
        settings = {"approval_secret": SECRET}
        approval = core.issue_confirm_approval(
            self.doc, self.did, self.submitted,
            {"source_id": "mail:r1", "quote": "다른 문장"}, SECRET, now=self.now,
            completed_task_ids=self.completed)
        with self.assertRaises(MagamError) as ctx:
            self.confirm(settings=settings, approval=approval)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

    def test_confirm_approval_expiry_uses_security_time(self):
        settings = {"approval_secret": SECRET}
        approval = core.issue_confirm_approval(
            self.doc, self.did, self.submitted,
            {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."},
            SECRET, now=self.now, ttl_minutes=1, completed_task_ids=self.completed)
        with self.assertRaises(MagamError) as ctx:
            self.confirm(settings=settings, approval=approval,
                         security_now=self.now + 2 * 60_000)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertIn("만료", ctx.exception.message)


# =========================================================================== R-P0-2
class FixedClock:
    def __init__(self, value: int):
        self.value = int(value)

    def __call__(self) -> int:
        return self.value


class TestSecurityTimeSeparation(unittest.TestCase):
    def _ctx(self, real_now: int, doc: dict | None = None, sender=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        doc = doc or brief_doc()
        store.save(doc)
        ctx = tools.ToolContext(store, FixtureGoogleSources(), clock=FixedClock(real_now),
                                settings={"sender": sender})
        return ctx, store

    def _add_general_deadline(self, store, index: int, due_ms: int) -> None:
        doc = store.load()
        did = f"DL-quota{index:05d}"
        d = schema.make_deadline(did, f"q{index}", f"알림 후보 {index}", due_ms,
                                 loss="high", trust="verified", needs_confirm=False,
                                 tasks=[schema.make_task("준비", 4.0, task_id=f"{did}#t1")])
        d["status"] = "PLANNED"
        doc["deadlines"].append(d)
        store.save(doc)

    def test_quota_uses_security_day_not_demo_now(self):
        real_now = T.to_ms(2026, 12, 2, 10, 0)          # 서버 실제 날짜(12/2)
        sender = RecordingSender()
        ctx, store = self._ctx(real_now, sender=sender)
        # 데모 now는 12/2·12/3·12/4로 흘러도, 발송 한도는 **실제 날짜(12/2)** 기준으로 누적된다.
        for index, day in enumerate((2, 3, 4), start=1):
            demo_now = T.to_ms(2026, 12, day, 12, 0)
            self._add_general_deadline(store, index, T.to_ms(2026, 12, day + 3, 18, 0))
            res = tools.dispatch(ctx, "send_briefing",
                                 {"now": T.to_iso(demo_now), "channel": "email",
                                  "dry_run": False})
            self.assertTrue(res.get("sent"), res)
        self.assertEqual(len(sender.calls), 3)
        saved = store.load()
        self.assertEqual(saved["meta"]["notify"]["generalSent"], 3)
        self.assertEqual(saved["meta"]["notify"]["dayKey"], T.day_key(real_now))
        # 후보가 남아 있어도 일반 한도는 실제 날짜 기준으로 이미 소진 — 일반 발송은 나가지 않는다.
        self._add_general_deadline(store, 4, T.to_ms(2026, 12, 9, 18, 0))
        fourth = tools.dispatch(ctx, "send_briefing",
                                {"now": T.to_iso(T.to_ms(2026, 12, 5, 12, 0)),
                                 "channel": "email", "dry_run": True})
        self.assertEqual((fourth.get("quota") or {}).get("used"), 3)
        self.assertEqual((fourth.get("counts") or {}).get("general"), 0)

    def test_approval_expiry_uses_security_time_in_tools(self):
        real_now = T.to_ms(2026, 12, 2, 10, 0)
        ctx, store = self._ctx(real_now, sender=RecordingSender())
        ctx.settings["approval_secret"] = SECRET
        doc = store.load()
        collect_mod.collect_sources(doc, real_now, raw_items=fixtures.sources(BASE))
        core.upsert_deadline(doc, fixtures.extraction_for("mail:m4"),
                             {"source_id": "mail:m4", "kind": "mail", "trust_level": "official"},
                             real_now, plan=fixtures.plans(BASE)[1])
        did = by_action(doc, "서류 보완 회신")["deadline_id"]
        store.save(doc)
        tools.dispatch(ctx, "execute_delegated_task", {"deadline_id": did, "action": "run"})
        approval = core.issue_approval(store.load(), did, SECRET, now=real_now, ttl_minutes=1)
        # 호출자 now를 과거로 보내도 만료 판정은 서버 실제 시각 → 만료된 토큰은 거부된다.
        ctx.clock = FixedClock(real_now + 5 * 60_000)
        res = tools.dispatch(ctx, "execute_delegated_task",
                             {"now": T.to_iso(real_now), "deadline_id": did,
                              "action": "approve", "approval": approval})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "E_APPROVAL_REQUIRED")
        self.assertIn("만료", res["error"]["message"])

    def test_audit_and_last_sent_use_security_time(self):
        real_now = T.to_ms(2026, 12, 2, 10, 0)
        sender = RecordingSender()
        ctx, store = self._ctx(real_now, sender=sender)
        doc = store.load()
        doc["meta"]["settings"]["consent"]["briefing"] = {"channel": "email",
                                                          "channels": ["email"]}
        store.save(doc)
        res = tools.dispatch(ctx, "send_briefing",
                             {"now": T.to_iso(T.to_ms(2026, 12, 9, 12, 0)),
                              "channel": "email", "dry_run": False})
        self.assertTrue(res["sent"])
        saved = store.load()
        self.assertEqual(saved["meta"]["notify"]["lastSentAt"], T.to_iso(real_now))
        audit = saved["meta"]["audit"]
        self.assertTrue(audit)
        self.assertEqual(audit[-1]["at"], T.to_iso(real_now))
        self.assertEqual(audit[-1]["event"], "send_briefing")


def brief_doc() -> dict:
    doc = new_doc()
    d = schema.make_deadline("DL-rbrf000001", "k", "점검 마감", T.to_ms(2026, 12, 6, 20, 0),
                             loss="high", recoverable="no", trust="verified", needs_confirm=False)
    d["status"] = "PLANNED"
    d["tasks"] = [schema.make_task("점검", 1.0, task_id="DL-rbrf000001#t1")]
    doc["deadlines"] = [d]
    return doc


# =========================================================================== R-P0-3
class TestTransactionSerialization(unittest.TestCase):
    def _ctx(self, store, now: int = NOW, sender=None):
        settings = {"approval_secret": SECRET, "sender": sender}
        ctx = tools.ToolContext(store, FixtureGoogleSources(), clock=FixedClock(now),
                                settings=settings)
        doc = store.load()
        if not doc["deadlines"]:
            seeded = brief_doc()
            seeded["meta"] = doc["meta"]
            doc = seeded
        doc["meta"]["settings"]["consent"]["briefing"] = {"channel": "email",
                                                          "channels": ["email"]}
        store.save(doc)
        return ctx

    def test_concurrent_approve_allows_exactly_one(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        ctx = self._ctx(store)
        doc = store.load()
        collect_mod.collect_sources(doc, NOW, raw_items=fixtures.sources(BASE))
        core.upsert_deadline(doc, fixtures.extraction_for("mail:m4"),
                             {"source_id": "mail:m4", "kind": "mail", "trust_level": "official"},
                             NOW, plan=fixtures.plans(BASE)[1])
        did = by_action(doc, "서류 보완 회신")["deadline_id"]
        store.save(doc)
        tools.dispatch(ctx, "execute_delegated_task", {"deadline_id": did, "action": "run"})
        approval = core.issue_approval(store.load(), did, SECRET, now=NOW)

        results: list[dict] = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            results.append(tools.dispatch(ctx, "execute_delegated_task",
                                          {"deadline_id": did, "action": "approve",
                                           "approval": approval}))

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        ok = [r for r in results if r.get("ok")]
        self.assertEqual(len(ok), 1, results)
        self.assertEqual(len(store.load()["meta"]["approval_used"]), 1)

    def test_concurrent_send_does_not_double_send(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        sender = RecordingSender(delay=0.05)
        ctx = self._ctx(store, sender=sender)
        results: list[dict] = []
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            results.append(tools.dispatch(ctx, "send_briefing",
                                          {"now": T.to_iso(NOW), "channel": "email",
                                           "dry_run": False}))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        sent = [r for r in results if r.get("sent")]
        self.assertEqual(len(sent), 1, results)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(store.load()["meta"]["notify"]["generalSent"], 1)

    def test_concurrent_upsert_keeps_all_deadlines(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        ctx = self._ctx(store)
        barrier = threading.Barrier(8)

        def worker(i: int):
            barrier.wait()
            extraction = {"source_id": f"manual:{i}",
                          "facts": {"institution": f"기관{i}", "action": f"업무{i}", "round": None,
                                    "target": None, "notice_id": None, "category": "기타",
                                    "due": {"mode": "absolute", "due_local": "2026-12-20T18:00",
                                            "received_at": None, "business_days": 0,
                                            "relative_text": "12월 20일"},
                                    "loss": {"level": "mid", "basis": "x"}, "recoverable": "unknown"},
                          "evidence_quote": "12월 20일 18:00까지 제출"}
            tools.dispatch(ctx, "upsert_deadline",
                           {"now": T.to_iso(NOW), "extraction": extraction,
                            "source": {"source_id": f"manual:{i}", "trust_level": "verified"}})

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        doc = store.load()
        new_ids = [d for d in doc["deadlines"] if (d.get("merge_key") or "").startswith("기관")]
        self.assertEqual(len(new_ids), 8)

    def test_save_failure_after_send_is_journaled_and_not_resent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "store.json"

        class FlakyStore(JsonStore):
            fail_next = 1

            def save(self, doc):
                if FlakyStore.fail_next > 0:
                    FlakyStore.fail_next -= 1
                    raise MagamError("E_STORE", "저장 실패(테스트)")
                return super().save(doc)

        FlakyStore.fail_next = 0
        store = FlakyStore(path)
        sender = RecordingSender()
        ctx = self._ctx(store, sender=sender)
        doc = store.load()
        doc["meta"]["settings"]["consent"]["briefing"] = {"channel": "email",
                                                          "channels": ["email"]}
        JsonStore.save(store, doc)                # 정상 저장으로 초기화
        FlakyStore.fail_next = 1

        res = tools.dispatch(ctx, "send_briefing",
                             {"now": T.to_iso(NOW), "channel": "email", "dry_run": False})
        self.assertTrue(res["sent"])
        self.assertFalse(res["saved"])
        self.assertTrue(res["resend_blocked"])
        self.assertEqual(res["warning"], "save_failed_after_send")
        self.assertEqual(len(sender.calls), 1)
        self.assertTrue(store.journal_path.exists())

        recovered = store.load()
        self.assertEqual(recovered["meta"]["notify"]["generalSent"], 1)
        self.assertTrue(recovered["meta"]["notify"]["sentSigs"])
        self.assertTrue(recovered["meta"]["send_journal"])
        # 저널이 반영된 뒤에는 같은 브리핑을 다시 보내지 않는다.
        before = len(sender.calls)
        again = tools.dispatch(ctx, "send_briefing",
                               {"now": T.to_iso(NOW), "channel": "email", "dry_run": False})
        self.assertFalse(again.get("sent"))
        self.assertEqual(len(sender.calls), before)


# =========================================================================== R-P1-1
class TimeSources:
    name = "time-fixture"

    def collect(self, **kwargs):
        return {"items": [], "failures": [], "mode": "test",
                "counts": {"mail": 0, "calendar": 0, "web": 0}}

    def holiday_dates(self, now=None, months=6):
        return {"ok": True, "count": 1, "dates": ["2026-12-25"]}

    def busy_intervals(self, now=None, days=30):
        return {"ok": True, "count": 1,
                "intervals": [{"start_ms": T.to_ms(2026, 12, 7, 14, 0),
                               "end_ms": T.to_ms(2026, 12, 7, 17, 0)}]}


class TestSharedTimeInputs(unittest.TestCase):
    def test_server_run_agent_cycle_then_compute_uses_same_snapshot(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        app = server.App(store, TimeSources(), token="", allow_insecure=True,
                         approval_secret="shared-time-test-secret")
        doc = store.load()
        did = "DL-share00001"
        d = schema.make_deadline(did, "k", "공유 마감", T.to_ms(2026, 12, 24, 18, 0), tasks=[
            schema.make_task("준비", 3.0, task_id=f"{did}#t1")])
        d["status"] = "PLANNED"
        doc["deadlines"].append(d)
        store.save(doc)

        cycle = tools.dispatch(app.ctx, "run_agent_cycle",
                               {"now": T.to_iso(NOW), "mail_days": 1, "calendar_days": 14,
                                "max_items": 1, "evidence": False, "drafts": 0})
        self.assertTrue(cycle["ok"], cycle)
        self.assertEqual(cycle["steps"]["time_inputs"]["holidays"]["count"], 1)
        self.assertEqual(cycle["steps"]["time_inputs"]["busy"]["count"], 1)

        compute = tools.dispatch(app.ctx, "compute_risk_and_schedule", {"now": T.to_iso(NOW)})
        self.assertEqual(compute["time_model"]["holiday_count"], 1)
        self.assertEqual(compute["time_model"]["busy_intervals"], 1)
        self.assertEqual(compute["time_model"]["snapshot"]["source"], "agent")
        self.assertEqual(compute["time_model"]["snapshot"]["taken_at"], T.to_iso(NOW))


# =========================================================================== R-P1-2
class DraftRecordingLLM(llm_mod.LLMClient):
    name = "draft-recorder"
    model = "rec-1"
    is_fallback = False

    def __init__(self):
        super().__init__()
        self.drafts: list[dict] = []

    def draft(self, deadline, task, materials):
        self.drafts.append({"task": task.get("title"), "materials": len(materials)})
        first = (materials[0].get("excerpt") if materials else "") or ""
        sentence = first.split(". ")[0][:60]
        return f"# {task.get('title')} 초안\n- {sentence}"


class TestDynamicDraftPath(unittest.TestCase):
    def _app(self, llm=None, with_material=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        app = server.App(store, FixtureGoogleSources(BASE), token="", llm=llm)
        if with_material:
            tools.dispatch(app.ctx, "collect_sources", {"now": T.to_iso(NOW)})
            tools.dispatch(app.ctx, "upsert_deadline", {
                "now": T.to_iso(NOW), "extraction": fixtures.extraction_for("mail:m4"),
                "plan": fixtures.plans(BASE)[1],
                "source": {"source_id": "mail:m4", "kind": "mail", "trust_level": "official"}})
        else:
            doc = store.load()
            d = schema.make_deadline("DL-tmpl000001", "k", "자료 없는 마감",
                                     T.to_ms(2026, 12, 9, 18, 0), tasks=[
                schema.make_task("초안 작성", 1.0, task_id="DL-tmpl000001#t1",
                                 artifact_kind="mail")])
            d["status"] = "PLANNED"
            doc["deadlines"].append(d)
            store.save(doc)
        return app

    def test_mcp_run_uses_server_llm_instance(self):
        llm = DraftRecordingLLM()
        app = self._app(llm=llm)
        did = by_action(app.store.load(), "서류 보완 회신")["deadline_id"]
        res = tools.dispatch(app.ctx, "execute_delegated_task",
                             {"now": T.to_iso(NOW), "deadline_id": did, "action": "run"})
        self.assertTrue(res["ok"], res)
        self.assertTrue(llm.drafts)                                   # 서버 LLM이 실제로 호출됨
        self.assertEqual(res["artifacts"][0]["generation_mode"], "llm")
        self.assertTrue(res["artifacts"][0]["material_based"])

    def test_template_artifact_is_flagged_not_material_based(self):
        app = self._app(llm=DraftRecordingLLM(), with_material=False)
        did = "DL-tmpl000001"
        res = tools.dispatch(app.ctx, "execute_delegated_task",
                             {"now": T.to_iso(NOW), "deadline_id": did, "action": "run"})
        self.assertTrue(res["ok"], res)
        art = res["artifacts"][0]
        self.assertEqual(art["generation_mode"], "template")
        self.assertTrue(art["insufficient_materials"])
        self.assertFalse(art["material_based"])
        self.assertIn("고정 양식", art["body_markdown"])

    def test_material_draft_reports_verification_fields(self):
        app = self._app(llm=DraftRecordingLLM())
        did = by_action(app.store.load(), "서류 보완 회신")["deadline_id"]
        res = tools.dispatch(app.ctx, "execute_delegated_task",
                             {"now": T.to_iso(NOW), "deadline_id": did, "action": "run"})
        art = res["artifacts"][0]
        self.assertIn("verification", art)
        self.assertIn("facts_verified", art)
        self.assertIn("draft_status", art)


# =========================================================================== R-P1-3
class TestEvidenceGuard(unittest.TestCase):
    def test_unverified_institution_round_notice_are_dropped(self):
        item = {"source_id": "mail:x", "kind": "mail", "subject": "[코드나무] 접수 안내",
                "body_excerpt": "2026-2기 접수 마감은 12월 9일 18:00입니다.",
                "quote": "2026-2기 접수 마감은 12월 9일 18:00입니다."}
        out = llm_mod.normalize_extraction({
            "facts": {"institution": "없는기관", "action": "기획안 제출", "round": "2099-9기",
                      "target": "기획안", "notice_id": "GOV-9999-1",
                      "due": {"mode": "absolute", "due_local": "2026-12-09T18:00",
                              "relative_text": "12월 9일 18:00"}},
            "evidence_quote": "2026-2기 접수 마감은 12월 9일 18:00입니다."}, item, NOW)
        self.assertIsNone(out["facts"]["institution"])
        self.assertIsNone(out["facts"]["round"])
        self.assertIsNone(out["facts"]["notice_id"])
        self.assertIn("institution", out["unverified_facts"])
        self.assertIn("round", out["unverified_facts"])
        self.assertIn("notice_id", out["unverified_facts"])

    def test_unsupported_due_is_not_confirmed(self):
        item = {"source_id": "mail:y", "kind": "mail", "subject": "[기관] 안내",
                "body_excerpt": "제출 서류를 확인해 주세요.",
                "quote": "제출 서류를 확인해 주세요."}
        out = llm_mod.normalize_extraction({
            "facts": {"institution": "기관", "action": "제출", "round": None, "target": None,
                      "notice_id": None,
                      "due": {"mode": "absolute", "due_local": "2026-12-09T18:00",
                              "relative_text": "12월 9일 18:00"}},
            "evidence_quote": "제출 서류를 확인해 주세요."}, item, NOW)
        self.assertEqual(out["facts"]["due"]["mode"], "unknown")
        self.assertIn("due", out["unverified_facts"])
        self.assertTrue(out["needs_confirmation"])

    def test_upsert_flags_unverified_facts(self):
        doc = new_doc()
        item = {"source_id": "mail:z", "kind": "mail", "subject": "[기관] 제출 안내",
                "body_excerpt": "제출 서류를 확인해 주세요.", "quote": "제출 서류를 확인해 주세요."}
        collect_mod.collect_sources(doc, NOW, raw_items=[dict(item, body=item["body_excerpt"],
                                                              trust_level="official")])
        extraction = llm_mod.normalize_extraction({
            "facts": {"institution": "다른기관", "action": "제출", "round": None, "target": None,
                      "notice_id": None, "due": {"mode": "unknown"}},
            "evidence_quote": "제출 서류를 확인해 주세요."}, item, NOW)
        res = core.upsert_deadline(doc, extraction, {"source_id": "mail:z", "trust_level": "official"},
                                   NOW)
        self.assertIn("unverified_institution", res["flags"])
        self.assertTrue(doc["deadlines"][0]["needs_confirm"])

    def test_quote_verified_requires_full_sentence(self):
        materials = [{"source_id": "drive:f1", "kind": "drive",
                      "excerpt": "예산 산출 근거 표를 별첨 B에 붙였습니다. 총액은 3,500만원입니다.",
                      "chars": 40}]

        class PrefixLLM(llm_mod.LLMClient):
            name = "prefix"
            is_fallback = False

            def draft(self, deadline, task, materials):
                return "예산 산출 근거 표를 별첨"     # 앞부분만 인용

        out = llm_mod.material_draft_ex({"name": "예시", "due_ms": None},
                                        {"title": "예산 산출 근거 작성"}, materials,
                                        llm=PrefixLLM())
        self.assertFalse(out["quote_verified"])
        self.assertTrue(out["unverified_quotes"])

    def test_numbers_not_in_materials_are_flagged(self):
        materials = [{"source_id": "drive:f2", "kind": "drive",
                      "excerpt": "사업 개요를 정리했습니다. 담당자는 기획팀입니다.", "chars": 30}]

        class HallucinatingLLM(llm_mod.LLMClient):
            name = "hallucinating"
            is_fallback = False

            def draft(self, deadline, task, materials):
                return "총사업비는 42,000,000원이며 마감은 12월 30일입니다."

        out = llm_mod.material_draft_ex({"name": "예시", "due_ms": None},
                                        {"title": "예산 산출 근거 작성"}, materials,
                                        llm=HallucinatingLLM())
        self.assertFalse(out["facts_verified"])
        joined = " ".join(out["unverified_facts"])
        self.assertIn("42,000,000", joined)
        self.assertIn("12월30일", joined)
        self.assertIn("확인 필요", out["body"])

    def test_no_deadline_is_not_a_successful_store(self):
        item = {"source_id": "mail:news", "kind": "mail", "subject": "[소식] 안내",
                "body_excerpt": "이번 주 소식입니다.", "quote": "이번 주 소식입니다."}
        extraction = llm_mod.normalize_extraction(
            {"no_deadline": True,
             "facts": {"action": "안내", "no_deadline": True, "due": {"mode": "unknown"}},
             "evidence_quote": "이번 주 소식입니다."}, item, NOW)
        doc = new_doc()
        res = core.upsert_deadline(doc, extraction, {"source_id": "mail:news", "kind": "mail"}, NOW)
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "no_deadline")
        self.assertFalse(res.get("stored", False))
        self.assertEqual(doc["deadlines"], [])


# =========================================================================== R-P1-4
class FakeNotionClient:
    def __init__(self):
        self.dbs = {"db-dl": {}, "db-task": {}}
        self.blocks = {}
        self._seq = 0

    def _id(self, prefix):
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def query_database(self, database_id, filter=None):
        return list(self.dbs[database_id].values())

    def create_page(self, database_id, properties):
        page_id = self._id("page")
        self.dbs[database_id][page_id] = {"id": page_id, "properties": properties}
        return self.dbs[database_id][page_id]

    def update_page(self, page_id, properties):
        for db in self.dbs.values():
            if page_id in db:
                db[page_id]["properties"] = properties
                return db[page_id]
        return {"id": page_id, "properties": properties}

    def get_block_children(self, block_id):
        return self.blocks.get(block_id, [])

    def append_block(self, page_id, text):
        block = {"id": self._id("block"), "type": "code",
                 "code": {"rich_text": [{"plain_text": text}]}}
        self.blocks.setdefault(page_id, []).append(block)
        return block

    def update_block(self, block_id, text):
        for blocks in self.blocks.values():
            for b in blocks:
                if b["id"] == block_id:
                    b["code"]["rich_text"] = [{"plain_text": text}]
                    return b
        return {}


class TestNotionSourcesPreserved(unittest.TestCase):
    def test_sources_survive_save_and_confirm_works(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        shadow = Path(tmp.name) / "notion_shadow.json"
        client = FakeNotionClient()
        store = NotionStore(client, "db-dl", "db-task", "meta-page", shadow_path=shadow)
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m4"])
        gov = by_action(doc, "서류 보완 회신")
        store.save(doc)
        self.assertTrue(shadow.exists())
        self.assertTrue(store.capabilities()["sources"])

        # 새 인스턴스(재시작)로 읽어도 수집 원문이 남아 접수 확인이 된다.
        reopened = NotionStore(client, "db-dl", "db-task", "meta-page", shadow_path=shadow)
        loaded = reopened.load()
        self.assertTrue(loaded["sources"])
        now = T.to_ms(2026, 12, 9, 18, 20)
        collect_mod.collect_sources(loaded, now, raw_items=[{
            "source_id": "mail:receipt", "kind": "mail", "received_at": T.to_iso(now),
            "subject": "[정부지원 과제] 사업계획서 보완 서류 접수 확인",
            "body": "사업계획서 보완 서류를 정상 접수했습니다.",
            "quote": "사업계획서 보완 서류를 정상 접수했습니다.",
            "trust_level": "official"}])
        reopened.save(loaded)
        loaded = reopened.load()
        target = by_action(loaded, "서류 보완 회신")
        completed = [t["task_id"] for t in target["tasks"]
                     if t["status"] != "done" and not core.is_submission_task(t)]
        res = core.confirm_submission(
            loaded, target["deadline_id"], T.to_iso(T.to_ms(2026, 12, 9, 17, 40)),
            {"source_id": "mail:receipt", "quote": "사업계획서 보완 서류를 정상 접수했습니다."},
            now, completed_task_ids=completed)
        self.assertEqual(res["status"], "CONFIRMED")

    def test_shadow_keeps_audit_out_of_notion_block(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        client = FakeNotionClient()
        store = NotionStore(client, "db-dl", "db-task", "meta-page",
                            shadow_path=Path(tmp.name) / "shadow.json")
        doc = new_doc()
        core.audit(doc, "test_event", NOW, detail="x")
        store.save(doc)
        loaded = store.load()
        self.assertEqual(loaded["meta"]["audit"][-1]["event"], "test_event")
        block_text = json.dumps(client.blocks, ensure_ascii=False)
        self.assertNotIn("test_event", block_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
