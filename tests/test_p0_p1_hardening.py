"""P0(보안)·P1(실행 계약) 보완 회귀 테스트.

독립 코드 리뷰에서 나온 결함 9건을 **결함별로 재현**하고, 고친 뒤에는 **차단**되는지 확인한다.
기존 `test_core_e2e.py`·`test_agent_llm_ext.py`는 그대로 두고 이 파일만 추가했다.

  P0-1  허위 발송 성공 방지 — 어댑터 없으면 sent=true·집계·서명 없음(E_NOT_CONNECTED)
  P0-2  승인·동의 게이트 — 동의 채널만, 자동 실행 동의, 토큰 바인딩·1회용, 검토시간 범위
  P0-3  접수 근거 검증 — 저장 원문으로 인용·공고ID·접수번호·수신시각·상태 가드
  P0-4  외부 MCP 보안 — 실모드 토큰 필수, 호출자 trust_level 무시, Gmail 신뢰도 구분
  P1-5  단일 시간 모델 — 공휴일·점유 반영 권장 착수, 누적 부족 → 개입·위임 선택
  P1-6  MCP ↔ AgentRunner 통합 — MCP run의 동적 초안, run_agent_cycle 도구
  P1-7  수집·재처리 — 소스별 상한 유지, collected/analyzed 분리와 재처리
  P1-8  연장·단축 실경로 — extraction.change → upsert(change=...) → history
  P1-9  LLM 정규화 — Gemini JSON/텍스트 모드 분리, generation_mode, no_deadline
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import agent, collect as collect_mod, core, fixtures  # noqa: E402
from magam import llm as llm_mod                                # noqa: E402
from magam import schema, senders, server, tools                # noqa: E402
from magam import timeutil as T                                 # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore      # noqa: E402
from magam.adapters.google_sources import classify_mail_trust, parse_gmail  # noqa: E402
from magam.errors import MagamError                             # noqa: E402

BASE = fixtures.DEFAULT_BASE                     # 2026-12-04 (금)
NOW = T.to_ms(2026, 12, 4, 18, 30)
SECRET = "p0p1-test-secret"


# =========================================================================== 도우미
class RecordingSender:
    """테스트용 발송 어댑터 — 실제 전송 없이 '보냈다'는 응답만 만든다."""

    name = "recording"

    def __init__(self, ok: bool = True, sent: bool = True, raises: bool = False):
        self.calls: list[dict] = []
        self.ok, self.sent, self.raises = ok, sent, raises

    def send(self, *, channel: str, text: str, now: int) -> dict:
        self.calls.append({"channel": channel, "text": text, "now": now})
        if self.raises:
            raise RuntimeError("네트워크 오류(테스트)")
        if not (self.ok and self.sent):
            return {"ok": self.ok, "sent": self.sent, "code": "provider_error"}
        return {"ok": True, "sent": True, "message_id": f"test-{len(self.calls)}"}


def new_doc() -> dict:
    return schema.new_doc()


def collect_fixtures(doc: dict, base: int = BASE, now: int = NOW) -> dict:
    src = FixtureGoogleSources(base)
    res = src.collect(now=now)
    return collect_mod.collect_sources(doc, now, raw_items=res["items"], failures=res["failures"])


def ingest(doc: dict, ids=None, base: int = BASE, now: int = NOW) -> dict:
    exs = {e["source_id"]: e for e in fixtures.extractions(base)}
    plans = {p["source_id"]: p for p in fixtures.plans(base)}
    out = {}
    for sid in (ids or list(exs)):
        if sid not in exs:
            continue
        src = fixtures.source_for(sid, base)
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


def brief_doc() -> tuple[dict, int]:
    """오늘 마감 1건 — 브리핑 대상이 확실한 문서."""
    doc = new_doc()
    d = schema.make_deadline("DL-brf0000001", "k", "당일 점검", T.to_ms(2026, 12, 4, 20, 0),
                             loss="high", recoverable="no", trust="verified", needs_confirm=False)
    d["status"] = "PLANNED"
    d["tasks"] = [schema.make_task("점검", 1.0, task_id="DL-brf0000001#t1")]
    doc["deadlines"] = [d]
    return doc, NOW


def receipt(doc: dict, *, subject: str, body: str, quote: str, sid: str = "mail:receipt-p0",
            received_at: str | None = None, now: int | None = None) -> dict:
    item = {"source_id": sid, "kind": "mail", "received_at": received_at or T.to_iso(now or NOW),
            "from_label": "support@example.org", "subject": subject, "body": body,
            "quote": first_line(quote), "trust_level": "official"}
    collect_mod.collect_sources(doc, now or NOW, raw_items=[item])
    return item


def first_line(text: str) -> str:
    return text


# =========================================================================== P0-1
class TestNoFalseSend(unittest.TestCase):
    """P0-1 — 실제 발송 어댑터가 없으면 sent=true도, 집계·서명도 없다."""

    def test_without_adapter_is_not_connected_and_keeps_state(self):
        doc, now = brief_doc()
        with self.assertRaises(MagamError) as ctx:
            core.send_briefing(doc, now, channel="email", dry_run=False, mode="live")
        self.assertEqual(ctx.exception.code, "E_NOT_CONNECTED")
        self.assertIn("sent", json.dumps(ctx.exception.to_dict(), ensure_ascii=False))
        notify = doc["meta"]["notify"]
        self.assertEqual((notify["generalSent"], notify["urgentSent"]), (0, 0))
        self.assertEqual(notify["sentSigs"], [])
        self.assertIsNone(notify["lastSentAt"])

    def test_null_sender_refuses(self):
        doc, now = brief_doc()
        with self.assertRaises(MagamError) as ctx:
            core.send_briefing(doc, now, channel="email", dry_run=False, sender=senders.NullSender())
        self.assertEqual(ctx.exception.code, "E_NOT_CONNECTED")
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)

    def test_adapter_that_did_not_send_is_not_counted(self):
        doc, now = brief_doc()
        sender = RecordingSender(ok=False, sent=False)
        with self.assertRaises(MagamError) as ctx:
            core.send_briefing(doc, now, channel="email", dry_run=False, sender=sender)
        self.assertEqual(ctx.exception.code, "E_NOT_CONNECTED")
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)
        self.assertEqual(doc["meta"]["notify"]["sentSigs"], [])

    def test_adapter_exception_is_not_counted(self):
        doc, now = brief_doc()
        with self.assertRaises(MagamError) as ctx:
            core.send_briefing(doc, now, channel="email", dry_run=False,
                               sender=RecordingSender(raises=True))
        self.assertEqual(ctx.exception.code, "E_NOT_CONNECTED")
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)

    def test_dry_run_and_mock_success_are_the_only_counted_paths(self):
        doc, now = brief_doc()
        preview = core.send_briefing(doc, now, dry_run=True)
        self.assertFalse(preview["sent"])
        self.assertEqual(preview["dry_run"], True)
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)

        sender = RecordingSender()
        sent = core.send_briefing(doc, now, channel="email", dry_run=False, sender=sender)
        self.assertTrue(sent["sent"])
        self.assertEqual(sent["delivery"]["adapter"], "recording")
        self.assertEqual(sent["delivery"]["message_id"], "test-1")
        notify = doc["meta"]["notify"]
        self.assertEqual(notify["generalSent"] + notify["urgentSent"], 1)
        self.assertTrue(doc["meta"]["notify"]["sentSigs"])
        self.assertEqual(len(sender.calls), 1)


# =========================================================================== P0-2
class TestConsentGates(unittest.TestCase):
    """P0-2 — 동의 채널만, 자동 실행 동의, 토큰 바인딩·1회용, 검토시간 범위."""

    def test_only_explicitly_consented_channel_is_allowed(self):
        doc, now = brief_doc()
        doc["meta"]["settings"]["consent"]["briefing"] = {"channel": "email", "channels": ["email"]}
        sender = RecordingSender()
        with self.assertRaises(MagamError) as ctx:
            core.send_briefing(doc, now, channel="kakao_self", dry_run=False, sender=sender)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertEqual(sender.calls, [])
        # 채널 목록이 비면 어떤 채널도 허용되지 않는다(무조건 허용 집합 금지)
        doc["meta"]["settings"]["consent"]["briefing"] = {"channels": []}
        with self.assertRaises(MagamError) as ctx2:
            core.send_briefing(doc, now, channel="email", dry_run=False, sender=sender)
        self.assertEqual(ctx2.exception.code, "E_APPROVAL_REQUIRED")
        self.assertEqual(sender.calls, [])

    def test_auto_run_requires_prior_consent(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m4"])
        gov = by_action(doc, "서류 보완 회신")
        doc["meta"]["settings"]["consent"]["auto_run"] = False
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, gov["deadline_id"], "run", NOW)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertEqual(gov["status"], "DISCOVERED")
        # 사용자가 작업을 직접 지정한 경우(명시적 위임)는 허용된다
        tid = gov["tasks"][0]["task_id"]
        out = core.execute_delegated_task(doc, gov["deadline_id"], "run", NOW, task_ids=[tid])
        self.assertEqual(out["status"], "awaiting_review")

    def test_missing_draft_kind_consent_blocks(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m4"])
        gov = by_action(doc, "서류 보완 회신")
        doc["meta"]["settings"]["consent"]["draft_kinds"] = []
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, gov["deadline_id"], "run", NOW)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

    def test_draft_kind_outside_consent_blocks(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m4"])
        gov = by_action(doc, "서류 보완 회신")
        doc["meta"]["settings"]["consent"]["draft_kinds"] = ["review"]
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, gov["deadline_id"], "run", NOW)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

    def _run(self, doc=None):
        doc = doc or new_doc()
        if not doc["deadlines"]:
            collect_fixtures(doc)
            ingest(doc, ids=["mail:m4"])
        did = by_action(doc, "서류 보완 회신")["deadline_id"]
        core.execute_delegated_task(doc, did, "run", NOW)
        return doc, did

    def test_token_is_bound_to_run_and_artifact(self):
        doc, did = self._run()
        approval = core.issue_approval(doc, did, SECRET, now=NOW)
        # 결과물 본문이 바뀌면 같은 토큰은 통하지 않는다.
        for t in by_action(doc, "서류 보완 회신")["tasks"]:
            if t.get("artifact"):
                t["artifact"]["body_markdown"] += "\n- 사용자 요청으로 수정"
                break
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, did, "approve", NOW, approval=approval,
                                        settings={"approval_secret": SECRET})
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertNotEqual(by_action(doc, "서류 보완 회신")["status"], "VERIFIED")

    def test_token_is_single_use(self):
        doc, did = self._run()
        approval = core.issue_approval(doc, did, SECRET, now=NOW)
        core.execute_delegated_task(doc, did, "approve", NOW, approval=approval,
                                    settings={"approval_secret": SECRET})
        self.assertTrue(doc["meta"]["approval_used"])
        # 같은 실행·같은 결과물을 다시 '승인 대기'로 되돌려 같은 토큰을 재생하면 거부된다.
        gov = by_action(doc, "서류 보완 회신")
        gov["status"] = "AWAITING_APPROVAL"
        doc["meta"]["runs"][did]["status"] = "awaiting_review"
        for t in gov["tasks"]:
            if t.get("artifact"):
                t["status"] = "awaiting_review"
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, did, "approve", NOW, approval=approval,
                                        settings={"approval_secret": SECRET})
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertIn("1회용", ctx.exception.message)

    def test_expired_token_rejected(self):
        doc, did = self._run()
        approval = core.issue_approval(doc, did, SECRET, now=NOW - 2 * T.HOUR_MS, ttl_minutes=1)
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, did, "approve", NOW, approval=approval,
                                        settings={"approval_secret": SECRET})
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertIn("만료", ctx.exception.message)

    def test_legacy_string_scope_token_rejected(self):
        doc, did = self._run()
        legacy = {"token": __import__("hashlib").sha256(f"{SECRET}|approve:{did}".encode()).hexdigest()[:16]}
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, did, "approve", NOW, approval=legacy,
                                        settings={"approval_secret": SECRET})
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

    def test_review_minutes_out_of_range_rejected(self):
        for bad in (-5, -0.1, 1e9, True):
            doc, did = self._run()
            approval = core.issue_approval(doc, did, SECRET, now=NOW)
            tid = by_action(doc, "서류 보완 회신")["tasks"][0]["task_id"]
            with self.assertRaises(MagamError) as ctx:
                core.execute_delegated_task(doc, did, "approve", NOW, approval=approval,
                                            review_minutes={tid: bad},
                                            settings={"approval_secret": SECRET})
            self.assertEqual(ctx.exception.code, "E_PARSE", bad)

    def test_plan_review_minutes_out_of_range_rejected(self):
        doc = new_doc()
        collect_fixtures(doc)
        with self.assertRaises(MagamError) as ctx:
            core.upsert_deadline(doc, fixtures.extraction_for("mail:m4"),
                                 {"source_id": "mail:m4", "kind": "mail", "trust_level": "official"},
                                 NOW, plan={"source_id": "mail:m4",
                                            "tasks": [{"title": "대조", "hours": 0.3,
                                                       "review_minutes": -10}]})
        self.assertEqual(ctx.exception.code, "E_PARSE")

    def test_review_minutes_for_unknown_task_rejected(self):
        doc, did = self._run()
        approval = core.issue_approval(doc, did, SECRET, now=NOW)
        with self.assertRaises(MagamError) as ctx:
            core.execute_delegated_task(doc, did, "approve", NOW, approval=approval,
                                        review_minutes={"NOPE#t9": 10},
                                        settings={"approval_secret": SECRET})
        self.assertEqual(ctx.exception.code, "E_PARSE")

    def test_server_default_settings_apply_send_gate(self):
        """server.py 기본 설정에서도 발송 어댑터·승인 게이트가 동작한다."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        app = server.App(store, FixtureGoogleSources(), token="")
        self.assertIsNone(app.ctx.settings.get("sender"))
        doc = store.load()
        d = schema.make_deadline("DL-srv0000001", "k", "당일 점검", T.to_ms(2026, 12, 4, 20, 0),
                                 loss="high", recoverable="no", needs_confirm=False)
        d["status"] = "PLANNED"
        d["tasks"] = [schema.make_task("점검", 1.0)]
        doc["deadlines"] = [d]
        store.save(doc)
        res = tools.dispatch(app.ctx, "send_briefing",
                             {"now": T.to_iso(NOW), "channel": "email", "dry_run": False})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "E_NOT_CONNECTED")
        # 승인 토큰 요구 설정을 켜면 발송 전에 승인부터 요구한다
        app.ctx.settings["require_send_approval"] = True
        app.ctx.settings["sender"] = RecordingSender()
        res2 = tools.dispatch(app.ctx, "send_briefing",
                              {"now": T.to_iso(NOW), "channel": "email", "dry_run": False})
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["error"]["code"], "E_APPROVAL_REQUIRED")
        self.assertEqual(store.load()["meta"]["notify"]["generalSent"], 0)


# =========================================================================== P0-3
class TestReceiptVerification(unittest.TestCase):
    """P0-3 — 호출자 인용을 근거로 쓰지 않고, 저장 원문·ID·시각·상태로 재검증한다."""

    def setUp(self):
        self.doc = new_doc()
        collect_fixtures(self.doc)
        ingest(self.doc, ids=["mail:m4", "mail:m1"])
        self.gov = by_action(self.doc, "서류 보완 회신")
        self.did = self.gov["deadline_id"]
        self.now = T.to_ms(2026, 12, 9, 18, 20)
        self.submitted = T.to_iso(T.to_ms(2026, 12, 9, 17, 40))
        # P0-1 강화: 비제출 작업은 사용자 확인(completed_task_ids)이 있어야 접수 확인된다.
        self.completed = [t["task_id"] for t in self.gov.get("tasks", [])
                          if t.get("status") != "done" and not core.is_submission_task(t)]
        receipt(self.doc, now=self.now,
                subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                body="보완 서류를 정상 접수했습니다. 접수번호: RCPT-2026-7788",
                quote="보완 서류를 정상 접수했습니다.", sid="mail:r1")

    def test_fabricated_quote_is_blocked(self):
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r1",
                                     "quote": "모든 서류가 접수 완료되었습니다."}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertTrue(any("인용" in c for c in
                            ctx.exception.extra["detail"]["hard_conflicts"]))
        self.assertNotEqual(self.gov["status"], "CONFIRMED")

    def test_paraphrased_quote_is_blocked(self):
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r1",
                                     "quote": "보완 서류 정상 접수"}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_CONFLICT")

    def test_quote_from_stored_text_passes(self):
        res = core.confirm_submission(self.doc, self.did, self.submitted,
                                      {"source_id": "mail:r1",
                                       "quote": "보완 서류를 정상 접수했습니다."}, self.now, completed_task_ids=self.completed)
        self.assertTrue(res["quote_in_source"])
        self.assertTrue(res["receipt_signal"])
        self.assertEqual(self.gov["status"], "CONFIRMED")

    def test_receipt_id_mismatch_is_hard_block(self):
        self.gov["receipt_id"] = "RCPT-2026-1111"
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r1",
                                     "quote": "보완 서류를 정상 접수했습니다.",
                                     "receipt_id": "RCPT-2026-9999"}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("접수번호", json.dumps(ctx.exception.extra, ensure_ascii=False))

    def test_labelled_receipt_id_mismatch_is_hard_block(self):
        self.gov["receipt_id"] = "RCPT-2026-0000"
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r1",
                                     "quote": "보완 서류를 정상 접수했습니다."}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("원문의 접수번호", json.dumps(ctx.exception.extra, ensure_ascii=False))

    def test_separate_notice_and_receipt_ids_are_checked(self):
        self.gov["notice_id"] = "GOV-2026-1"
        self.gov["receipt_id"] = "RCPT-2026-7788"
        receipt(self.doc, now=self.now,
                subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인 (공고번호: GOV-2026-1)",
                body="보완 서류를 정상 접수했습니다. 접수번호: RCPT-2026-7788",
                quote="보완 서류를 정상 접수했습니다.", sid="mail:r2")
        res = core.confirm_submission(self.doc, self.did, self.submitted,
                                      {"source_id": "mail:r2",
                                       "quote": "보완 서류를 정상 접수했습니다.",
                                       "notice_id": "GOV-2026-1",
                                       "receipt_id": "RCPT-2026-7788"}, self.now, completed_task_ids=self.completed)
        self.assertTrue(res["quote_in_source"])
        self.assertIn("receipt_id", res["match"])

    def test_received_before_submission_record_is_blocked(self):
        self.gov["tasks"] = []
        core.transition_status(self.doc, self.did, "SUBMITTED", self.now - 3 * T.HOUR_MS,
                               submitted_at=self.submitted)
        receipt(self.doc, now=self.now,
                subject="[정부지원 과제] 보완 서류 접수 확인",
                body="보완 서류를 정상 접수했습니다. 첨부한 사업계획서도 함께 접수되었습니다.",
                quote="보완 서류를 정상 접수했습니다.", sid="mail:r3",
                received_at=T.to_iso(T.to_ms(2026, 12, 9, 10, 0)))
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r3",
                                     "quote": "보완 서류를 정상 접수했습니다.",
                                     "received_at": T.to_iso(T.to_ms(2026, 12, 9, 10, 0))},
                                    self.now)
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("수신 시각", ctx.exception.message)

    def test_notice_mail_without_receipt_signal_is_blocked(self):
        receipt(self.doc, now=self.now,
                subject="[정부지원 과제] 사업계획서 보완 안내",
                body="보완 서류를 제출해 주세요. 문의는 담당자에게 해 주세요.",
                quote="보완 서류를 제출해 주세요.", sid="mail:r4")
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r4",
                                     "quote": "보완 서류를 제출해 주세요.",
                                     "match": {"institution": True, "action": True,
                                               "notice_id": True}}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")
        self.assertIn("접수 확인 신호", ctx.exception.message)

    def test_same_source_as_notice_cannot_confirm(self):
        # 공고 원문(mail:m4)을 그대로 접수 근거로 쓰려는 시도
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:m4",
                                     "quote": "서류 보완은 본 메일 수신일로부터 영업일 기준 3일 이내에 회신해 주세요."},
                                    self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")

    def test_awaiting_approval_confirm_blocked(self):
        core.execute_delegated_task(self.doc, self.did, "run", self.now)
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r1",
                                     "quote": "보완 서류를 정상 접수했습니다."}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_STATE")
        self.assertNotEqual(self.gov["status"], "CONFIRMED")

    def test_pending_agent_task_confirm_blocked(self):
        self.gov["tasks"][0]["status"] = "awaiting_review"
        with self.assertRaises(MagamError) as ctx:
            core.confirm_submission(self.doc, self.did, self.submitted,
                                    {"source_id": "mail:r1",
                                     "quote": "보완 서류를 정상 접수했습니다."}, self.now, completed_task_ids=self.completed)
        self.assertEqual(ctx.exception.code, "E_STATE")


# =========================================================================== P0-4
class TestMcpSecurity(unittest.TestCase):
    """P0-4 — 실모드 토큰 필수, 호출자 trust_level 무시, Gmail 신뢰도 구분."""

    def test_real_mode_refuses_without_token(self):
        class FakeNotion:
            name = "notion"

        with self.assertRaises(MagamError) as ctx:
            server.App(FakeNotion(), FixtureGoogleSources(), token="")
        self.assertEqual(ctx.exception.code, "E_SOURCE_AUTH")
        app = server.App(FakeNotion(), FixtureGoogleSources(), token="secret-token",
                         approval_secret="real-mode-secret")
        self.assertTrue(app.require_token)
        self.assertEqual(app.health()["auth"], "required")

    def test_real_mode_requires_approval_secret(self):
        """실계정·실저장 모드에서는 토큰이 있어도 승인 비밀키가 없으면 시작하지 않는다(v0.4.1)."""
        class FakeNotion:
            name = "notion"

        saved = os.environ.pop("MAGAM_APPROVAL_SECRET", None)
        try:
            with self.assertRaises(MagamError) as ctx:
                server.App(FakeNotion(), FixtureGoogleSources(), token="secret-token",
                           approval_secret="")
            self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        finally:
            if saved is not None:
                os.environ["MAGAM_APPROVAL_SECRET"] = saved

    def test_real_mode_forces_confirm_approval(self):
        """실모드에서는 MAGAM_REQUIRE_CONFIRM_APPROVAL=0이어도 접수 승인을 끌 수 없다."""
        class FakeNotion:
            name = "notion"

        saved = os.environ.get("MAGAM_REQUIRE_CONFIRM_APPROVAL")
        os.environ["MAGAM_REQUIRE_CONFIRM_APPROVAL"] = "0"
        try:
            app = server.App(FakeNotion(), FixtureGoogleSources(), token="t",
                             approval_secret="real-mode-secret")
            self.assertTrue(server.core_confirm_required(app.ctx.settings))
            self.assertIs(app.ctx.settings.get("real_mode"), True)
        finally:
            if saved is None:
                os.environ.pop("MAGAM_REQUIRE_CONFIRM_APPROVAL", None)
            else:
                os.environ["MAGAM_REQUIRE_CONFIRM_APPROVAL"] = saved

    def test_fixture_mode_may_run_without_token(self):
        class FakeJson:
            name = "json"

        app = server.App(FakeJson(), FixtureGoogleSources(), token="")
        self.assertFalse(app.require_token)

    def test_build_app_requires_token_in_live_mode(self):
        env_keys = ("MAGAM_GOOGLE_SOURCE_MODE", "MAGAM_MCP_TOKEN", "MAGAM_STORE_BACKEND",
                    "MAGAM_STORE_PATH", "MAGAM_GOG_BIN")
        saved = {k: os.environ.get(k) for k in env_keys}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        try:
            os.environ["MAGAM_GOOGLE_SOURCE_MODE"] = "gog"
            os.environ.pop("MAGAM_MCP_TOKEN", None)
            os.environ["MAGAM_STORE_BACKEND"] = "json"
            for key in ("MAGAM_GOG_BIN",):
                os.environ[key] = "gog"
            with self.assertRaises(MagamError) as ctx:
                server.build_app()
            self.assertEqual(ctx.exception.code, "E_SOURCE_AUTH")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_caller_trust_claim_is_ignored(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m5"])
        target = by_action(doc, "서류전형 지원")
        # 수집 기록을 unverified로 바꾼 뒤, 호출자가 official이라고 주장하며 단축을 밀어넣는다
        for record in doc["sources"]:
            if record["source_id"] == "mail:m5b":
                record["trust_level"] = "unverified"
        res = core.upsert_deadline(doc, fixtures.extraction_for("mail:m5b"),
                                   {"source_id": "mail:m5b", "kind": "mail",
                                    "trust_level": "official"},
                                   NOW, plan=None,
                                   change={"kind": "shorten"})
        self.assertEqual(res["action"], "conflict")
        self.assertIn("trust_claim_ignored", res["flags"])
        self.assertEqual(target["due_ms"], T.to_ms(2026, 12, 11, 18, 0))

    def test_user_override_can_promote_trust(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m5"])
        for record in doc["sources"]:
            if record["source_id"] == "mail:m5b":
                record["trust_level"] = "unverified"
        doc["meta"]["settings"]["trust_overrides"] = {"mail:m5b": "official"}
        res = core.upsert_deadline(doc, fixtures.extraction_for("mail:m5b"),
                                   {"source_id": "mail:m5b", "kind": "mail"}, NOW,
                                   change={"kind": "shorten"}, plan=None)
        self.assertEqual(res["action"], "shortened")
        self.assertEqual(by_action(doc, "서류전형 지원")["due_ms"], T.to_ms(2026, 12, 8, 10, 0))

    def test_uncollected_source_is_unverified(self):
        doc = new_doc()
        res = core.upsert_deadline(doc, fixtures.extraction_for("mail:m1"),
                                   {"source_id": "mail:never-collected", "kind": "mail",
                                    "trust_level": "official"}, NOW)
        self.assertIn("source_not_collected", res["flags"])
        self.assertEqual(doc["deadlines"][0]["trust"], "unverified")

    def test_gmail_trust_is_classified_not_blanket_verified(self):
        items = parse_gmail({"ok": True, "data": {"messages": [{
            "id": "m1", "internalDateIso": "2026-12-01T09:00:00+09:00",
            "from": "홍보 <news@example.com>", "subject": "[예시] 안내",
            "body": "12월 9일까지 제출해 주세요."}]}})
        self.assertEqual(items[0]["trust_level"], "unverified")
        self.assertEqual(items[0]["trust_basis"], "external_sender")

    def test_gmail_self_and_authenticated_mail_are_verified(self):
        payload = {"ok": True, "data": {"messages": [
            {"id": "a", "internalDateIso": "2026-12-01T09:00:00+09:00",
             "from": "나 <me@example.com>", "subject": "내 메모", "body": "12월 9일까지 제출"},
            {"id": "b", "internalDateIso": "2026-12-01T09:10:00+09:00",
             "from": "기관 <notice@example.org>", "subject": "공고",
             "body": "12월 9일까지 제출", "authenticationResults": "dkim=pass header.d=example.org"},
        ]}}
        items = {i["source_id"]: i for i in parse_gmail(payload, account="me@example.com")}
        self.assertEqual(items["mail:a"]["trust_basis"], "self")
        self.assertEqual(items["mail:a"]["trust_level"], "verified")
        self.assertEqual(items["mail:b"]["trust_basis"], "header_auth")
        self.assertEqual(items["mail:b"]["trust_level"], "verified")

    def test_public_mailbox_is_marked_separately(self):
        trust, basis = classify_mail_trust({"from": "누군가 <x@gmail.com>"})
        self.assertEqual((trust, basis), ("unverified", "public_mailbox"))

    def test_fixture_trust_is_unchanged(self):
        doc = new_doc()
        collect_fixtures(doc)
        record = [s for s in doc["sources"] if s["source_id"] == "mail:m1"][0]
        self.assertEqual(record["trust_level"], "official")


# =========================================================================== P1-5
class TestSingleTimeModel(unittest.TestCase):
    """P1-5 — 공휴일·점유 반영 권장 착수, 누적 부족 → 개입·위임 선택."""

    def _deadline(self, hours: float = 4.0, due=None) -> dict:
        return schema.make_deadline("DL-time000001", "k", "시간 모델", due, tasks=[
            schema.make_task("작업", hours, task_id="DL-time000001#t1")])

    def test_recommended_start_uses_busy_time(self):
        now = T.to_ms(2026, 12, 7, 9, 0)                     # 월 09:00
        due = T.to_ms(2026, 12, 9, 18, 0)                    # 수 18:00
        deadline = self._deadline(6.0, due)
        plain = core.TimeModel(now, 4.0).recommended_start(deadline)
        model = core.TimeModel(now, 4.0, busy_intervals=[
            (T.to_ms(2026, 12, 7, 9), T.to_ms(2026, 12, 7, 15)),
            (T.to_ms(2026, 12, 8, 9), T.to_ms(2026, 12, 8, 15))])
        busy = model.recommended_start(deadline)
        self.assertLess(busy, plain)                          # 점유가 있으면 더 일찍 시작해야 한다
        self.assertGreaterEqual(model.capacity_raw(busy, due), 6.0 - 0.05)

    def test_recommended_start_skips_holiday(self):
        now = T.to_ms(2026, 12, 23, 9, 0)                    # 수
        due = T.to_ms(2026, 12, 28, 18, 0)                   # 월 (25일 금 공휴일)
        deadline = self._deadline(8.0, due)
        plain = core.TimeModel(now, 4.0).recommended_start(deadline)
        holiday_model = core.TimeModel(now, 4.0, holidays={"2026-12-25"})
        hol = holiday_model.recommended_start(deadline)
        self.assertLess(hol, plain)
        self.assertGreaterEqual(holiday_model.capacity_raw(hol, due), 8.0 - 0.05)

    def test_needs_user_reflects_cumulative_shortfall(self):
        now = T.to_ms(2026, 12, 7, 9, 0)                     # 월 09:00, 하루 4h
        due = T.to_ms(2026, 12, 14, 18, 0)                   # 다음 주 월 18:00 → 가용 ~24h
        a = schema.make_deadline("DL-cum0000001", "a", "A", due, needs_confirm=False, tasks=[
            schema.make_task("작업", 1.0, task_id="DL-cum0000001#t1")])
        b = schema.make_deadline("DL-cum0000002", "b", "B", due, needs_confirm=False, tasks=[
            schema.make_task(f"다른 작업 {i}", 6.0, task_id=f"DL-cum0000002#t{i}")
            for i in range(1, 6)])                            # 30h — 혼자서도 부족
        a["status"] = b["status"] = "PLANNED"
        model = core.TimeModel(now, 4.0)
        # 개별로는 여유 — 개입 불필요
        self.assertGreater(model.capacity_until(due), core.need_hours(a))
        self.assertFalse(model.needs_user(a, [a]))
        self.assertEqual(model.cumulative([a])["totals"]["deficit_after"], 0.0)
        # 합치면 부족 — 누적을 보는 호출에서는 개입 필요
        self.assertGreater(model.cumulative([a, b])["totals"]["deficit_after"], 0)
        self.assertTrue(model.needs_user(a, [a, b]))
        self.assertGreater(model.delegation_plan([a, b])["deficit"], 0)

    def test_delegation_plan_covers_cumulative_deficit(self):
        now = T.to_ms(2026, 12, 7, 9, 0)
        due = T.to_ms(2026, 12, 7, 18, 0)                    # 가용 2.8h
        doc = new_doc()
        for i, hours in enumerate((2.0, 2.0, 1.0)):
            did = f"DL-dlg000000{i}"
            d = schema.make_deadline(did, f"d{i}", f"위임 {i}", due, tasks=[
                schema.make_task("초안 작성", hours, task_id=f"{did}#t1")])
            d["status"] = "PLANNED"
            doc["deadlines"].append(d)
        model = core.TimeModel(now, 4.0)
        plan = model.delegation_plan(doc["deadlines"])
        self.assertGreater(plan["deficit"], 0)
        self.assertTrue(plan["selected"])
        self.assertGreaterEqual(plan["covered"], min(plan["deficit"], 5.0) - 0.01)
        self.assertTrue(all(s["hours"] > 0 for s in plan["selected"]))

    def test_compute_exposes_delegation_and_stack_inputs(self):
        now = T.to_ms(2026, 12, 7, 9, 0)
        due = T.to_ms(2026, 12, 7, 18, 0)
        doc = new_doc()
        did = "DL-stk0000001"
        d = schema.make_deadline(did, "k", "몰린 마감", due, tasks=[
            schema.make_task("초안 작성", 4.0, task_id=f"{did}#t1")])
        d["status"] = "PLANNED"
        doc["deadlines"].append(d)
        res = core.compute_risk_and_schedule(doc, now, holidays={"2026-12-25"},
                                             busy_intervals=[(T.to_ms(2026, 12, 7, 9),
                                                              T.to_ms(2026, 12, 7, 11))])
        self.assertIn("delegation", res)
        item = res["items"][0]
        self.assertTrue(item["cumulative_deficit"] > 0)
        self.assertTrue(item["needs_user"])
        self.assertEqual(item["delegation_candidates"], [f"{did}#t1"])
        self.assertEqual(res["time_model"]["busy_intervals"], 1)

    def test_agent_and_tool_share_time_inputs(self):
        """Agent가 수집한 공휴일·점유를 MCP compute도 같은 값으로 계산한다."""
        calls = []

        def runner(argv):
            calls.append(argv)
            if "gmail" in argv and "messages" in argv:
                return {"ok": True, "data": {"messages": []}}
            if "calendar" in argv and "events" in argv:
                if "holiday" in " ".join(argv):
                    return {"ok": True, "data": {"events": [
                        {"id": "h1", "summary": "크리스마스", "description": "공휴일",
                         "start": {"date": "2026-12-25"}, "status": "confirmed"}]}}
                return {"ok": True, "data": {"events": [
                    {"id": "e1", "summary": "회의", "status": "confirmed",
                     "start": {"dateTime": "2026-12-07T14:00:00+09:00"},
                     "end": {"dateTime": "2026-12-07T17:00:00+09:00"}}]}}
            raise AssertionError(argv)

        from magam.adapters import GogGoogleSources
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        doc = store.load()
        did = "DL-agt0000001"
        d = schema.make_deadline(did, "k", "에이전트 마감", T.to_ms(2026, 12, 24, 18, 0), tasks=[
            schema.make_task("준비", 3.0, task_id=f"{did}#t1")])
        d["status"] = "PLANNED"
        doc["deadlines"].append(d)
        store.save(doc)

        runner_obj = agent.AgentRunner(store, GogGoogleSources(runner=runner),
                                       clock=lambda: NOW)
        report = runner_obj.run_cycle(now=NOW, mail_days=1, calendar_days=14, max_items=1,
                                      evidence=False, drafts=0)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["schedule"]["time_model"]["holiday_count"], 1)
        self.assertEqual(report["schedule"]["time_model"]["busy_intervals"], 1)
        # 같은 입력으로 MCP compute를 돌리면 같은 가용시간이 나온다
        via_tool = tools.dispatch(runner_obj.ctx, "compute_risk_and_schedule",
                                  {"now": T.to_iso(NOW)})
        self.assertEqual(via_tool["time_model"]["holiday_count"], 1)
        self.assertEqual(via_tool["time_model"]["busy_intervals"], 1)
        self.assertEqual(via_tool["time_model"]["busy_hours_total"],
                         report["schedule"]["time_model"]["busy_hours_total"])
        self.assertTrue(all("--readonly" in argv for argv in calls))


# =========================================================================== P1-6
class TestMcpAgentIntegration(unittest.TestCase):
    """P1-6 — MCP run도 자료 기반 초안, run_agent_cycle 10번째 도구."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = JsonStore(Path(self.tmp.name) / "store.json")
        self.ctx = tools.ToolContext(self.store, FixtureGoogleSources(BASE),
                                     clock=lambda: NOW, settings={"approval_secret": SECRET})

    def test_execute_run_uses_stored_materials(self):
        tools.dispatch(self.ctx, "collect_sources", {"now": T.to_iso(NOW)})
        tools.dispatch(self.ctx, "upsert_deadline", {
            "now": T.to_iso(NOW), "extraction": fixtures.extraction_for("mail:m4"),
            "plan": fixtures.plans()[1],
            "source": {"source_id": "mail:m4", "kind": "mail", "trust_level": "official"}})
        doc = self.store.load()
        did = by_action(doc, "서류 보완 회신")["deadline_id"]
        res = tools.dispatch(self.ctx, "execute_delegated_task",
                             {"now": T.to_iso(NOW), "deadline_id": did, "action": "run"})
        self.assertTrue(res["ok"], res)
        bodies = " ".join(a["body_markdown"] for a in res["artifacts"])
        self.assertIn("자료에서 확인한 핵심 포인트", bodies)
        self.assertIn("예산 산출 근거", bodies)          # 저장된 수집 원문 문장이 초안에 들어감
        doc = self.store.load()
        art = [t["artifact"] for t in by_action(doc, "서류 보완 회신")["tasks"] if t.get("artifact")][0]
        self.assertEqual(art["generation_mode"], "fallback")
        self.assertFalse(art["insufficient_materials"])
        self.assertTrue(art["quote_verified"])

    def test_run_agent_cycle_tool(self):
        self.assertIn("run_agent_cycle", tools.TOOL_NAMES)
        res = tools.dispatch(self.ctx, "run_agent_cycle",
                             {"now": T.to_iso(NOW), "max_items": 6, "drafts": 1})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["guards"]["sent"], 0)
        self.assertTrue(res["steps"]["drafts"])
        self.assertGreaterEqual(res["steps"]["extract_plan"]["upserted"], 3)
        self.assertTrue(self.store.load()["deadlines"])

    def test_run_agent_cycle_does_not_send(self):
        res = tools.dispatch(self.ctx, "run_agent_cycle",
                             {"now": T.to_iso(NOW), "max_items": 4, "drafts": 1,
                              "channel": "email", "dry_run": False})
        self.assertEqual(res["guards"]["sent"], 0)
        self.assertEqual(self.store.load()["meta"]["notify"]["generalSent"], 0)


# =========================================================================== P1-7
class TestCollectReprocessing(unittest.TestCase):
    """P1-7 — 소스별 상한 유지, collected/analyzed 분리, 실패·미처리 재처리."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = JsonStore(Path(self.tmp.name) / "store.json")

    def test_agent_does_not_slice_per_source_limits(self):
        doc = self.store.load()
        # 수집은 이미 끝났고 분석만 남은 상태를 만든다(이전 실행이 중간에 멈춘 상황)
        collect_fixtures(doc)
        self.store.save(doc)
        self.assertEqual(len(doc["sources"]), 9)
        for record in doc["sources"]:
            record["analysis_status"] = "collected"
        self.store.save(doc)

        runner = agent.AgentRunner(self.store, FixtureGoogleSources(BASE), clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=1, calendar_days=1, max_items=1,
                                  evidence=False, drafts=0)
        self.assertTrue(report["ok"], report)
        # max_items=1 이어도 (수집 상한은 소스별) 미처리 원문을 잘라 버리지 않는다
        self.assertGreaterEqual(report["steps"]["collect"]["analyzed_now"], 3)
        analyzed = [s for s in self.store.load()["sources"] if s["analysis_status"] == "analyzed"]
        self.assertGreaterEqual(len(analyzed), 3)

    def test_pending_source_is_retried_without_new_collection(self):
        doc = self.store.load()
        collect_fixtures(doc)
        for record in doc["sources"]:
            record["analysis_status"] = "analyzed"
        # 분석되지 않은 원문 1건만 남긴다
        target = [s for s in doc["sources"] if s["source_id"] == "mail:m4"][0]
        target["analysis_status"] = "collected"
        self.store.save(doc)

        class NoNewSources(FixtureGoogleSources):
            def collect(self, **kwargs):
                return {"items": [], "failures": [], "counts": {"mail": 0, "calendar": 0, "web": 0},
                        "mode": "fixture"}

        runner = agent.AgentRunner(self.store, NoNewSources(BASE), clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=1, calendar_days=1, max_items=1,
                                  evidence=False, drafts=0)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["steps"]["collect"]["retried_pending"], 1)
        self.assertEqual(report["steps"]["extract_plan"]["upserted"], 1)
        record = [s for s in self.store.load()["sources"] if s["source_id"] == "mail:m4"][0]
        self.assertEqual(record["analysis_status"], "analyzed")

    def test_failed_analysis_is_retried_and_bounded(self):
        doc = self.store.load()
        collect_fixtures(doc)
        for record in doc["sources"]:
            record["analysis_status"] = "analyzed"
        target = [s for s in doc["sources"] if s["source_id"] == "mail:m4"][0]
        target["analysis_status"] = "failed"
        target["attempts"] = 1
        self.store.save(doc)

        class BrokenLLM(llm_mod.LLMClient):
            name = "broken"
            is_fallback = False

            def extract_facts(self, item, now):
                raise llm_mod.LLMError("모델 실패")

            def plan_tasks(self, extraction, item, now):
                raise llm_mod.LLMError("모델 실패")

        runner = agent.AgentRunner(self.store, FixtureGoogleSources(BASE), llm=BrokenLLM(),
                                   clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=1, calendar_days=1, max_items=1,
                                  evidence=False, drafts=0)
        self.assertTrue(report["ok"], report)
        record = [s for s in self.store.load()["sources"] if s["source_id"] == "mail:m4"][0]
        self.assertEqual(record["analysis_status"], "analyzed")     # 폴백으로 결국 처리
        self.assertEqual(record["last_error"], None)

        # 시도 상한을 넘긴 실패는 재처리 대상에서 빠진다(무한 재시도 방지)
        record["analysis_status"] = "failed"
        record["attempts"] = collect_mod.MAX_ANALYSIS_ATTEMPTS
        self.store.save(self.store.load())
        doc = self.store.load()
        doc["sources"] = [s for s in doc["sources"] if s["source_id"] == "mail:m4"]
        self.store.save(doc)
        self.assertEqual(collect_mod.pending_sources(self.store.load()), [])

    def test_failure_marks_error_and_attempts(self):
        doc = self.store.load()
        collect_fixtures(doc)
        record = collect_mod.mark_analysis(doc, "mail:m4", collect_mod.ANALYSIS_FAILED,
                                          NOW, "E_TEST")
        self.assertEqual(record["analysis_status"], "failed")
        self.assertEqual(record["attempts"], 1)
        self.assertEqual(record["last_error"], "E_TEST")
        self.assertTrue(any(r["source_id"] == "mail:m4"
                            for r in collect_mod.pending_sources(doc)))


# =========================================================================== P1-8
class FixtureLLM(llm_mod.LLMClient):
    """픽스처의 Step1/Step2 정답을 내는 모델 대역 — 병합키가 같은 추출을 만든다."""

    name = "fixture-model"
    model = "fixture-1"
    is_fallback = False

    def extract_facts(self, item, now):
        ex = fixtures.extraction_for(item.get("source_id")) or llm_mod.extract_rules(item, now)
        return llm_mod.normalize_extraction(ex, item, now)

    def plan_tasks(self, extraction, item, now):
        plan = next((p for p in fixtures.plans() if p["source_id"] == item.get("source_id")), None)
        if plan is None:
            plan = llm_mod.plan_rules(extraction, item, now)
        return llm_mod.normalize_plan(plan, extraction, item, now)

    def draft(self, deadline, task, materials):
        return llm_mod.material_draft(deadline, task, materials, llm=None)


class TestChangeThroughAgent(unittest.TestCase):
    """P1-8 — extraction.change가 실제 Agent 경로에서 upsert(change=...)로 전달된다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = JsonStore(Path(self.tmp.name) / "store.json")

    def test_agent_applies_extend_and_shorten(self):
        runner = agent.AgentRunner(self.store, FixtureGoogleSources(BASE), llm=FixtureLLM(),
                                   clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=14, calendar_days=30, max_items=20,
                                  evidence=False, drafts=0)
        self.assertTrue(report["ok"], report)
        by_source = {i["source_id"]: i for i in report["steps"]["extract_plan"]["items"]}
        self.assertEqual(by_source["mail:m3"]["change"], "extend")
        self.assertEqual(by_source["mail:m3"]["action"], "extended")
        self.assertEqual(by_source["mail:m5b"]["change"], "shorten")
        self.assertEqual(by_source["mail:m5b"]["action"], "shortened")

        doc = self.store.load()
        self.assertEqual(by_action(doc, "콘텐츠 공모전 기획안 제출")["due_ms"],
                         T.to_ms(2026, 12, 10, 18, 0))
        self.assertEqual(by_action(doc, "서류전형 지원")["due_ms"], T.to_ms(2026, 12, 8, 10, 0))
        kinds = [h["type"] for h in doc["meta"]["history"][by_action(
            doc, "콘텐츠 공모전 기획안 제출")["deadline_id"]]]
        self.assertIn("extended", kinds)

    def test_change_kind_normalizes_legacy_spelling(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m5"])
        res = core.upsert_deadline(doc, fixtures.extraction_for("mail:m5b"),
                                   {"source_id": "mail:m5b", "kind": "mail"}, NOW,
                                   change={"kind": "shorten", "reason": "채용 일정 변경"},
                                   plan=None)
        self.assertEqual(res["action"], "shortened")
        history = doc["meta"]["history"][res["deadline_id"]]
        self.assertTrue(any("채용 일정 변경" in h["text"] for h in history))

    def test_change_none_does_not_force_direction(self):
        doc = new_doc()
        collect_fixtures(doc)
        ingest(doc, ids=["mail:m5"])
        res = core.upsert_deadline(doc, fixtures.extraction_for("mail:m5b"),
                                   {"source_id": "mail:m5b", "kind": "mail"}, NOW,
                                   change={"kind": "none"}, plan=None)
        # none이어도 실제 마감이 앞당겨졌으면 단축으로 기록한다(표기 무시, 사실 우선)
        self.assertEqual(res["action"], "shortened")


# =========================================================================== P1-9
class TestLlmModes(unittest.TestCase):
    """P1-9 — Gemini JSON/텍스트 모드 분리, generation_mode·자료 부족·no_deadline."""

    class Transport:
        def __init__(self, payload):
            self.payload = payload
            self.calls = []

        def __call__(self, url, body, headers, timeout):
            self.calls.append(body)
            return self.payload

    def test_gemini_extraction_uses_json_mode_and_draft_does_not(self):
        transport = self.Transport({"candidates": [{"content": {"parts": [{"text": "{}"}]}}]})
        client = llm_mod.GeminiLLM("key", transport=transport)
        client.complete_json("s", "u")
        self.assertEqual(transport.calls[0]["generationConfig"]["responseMimeType"],
                         "application/json")
        client.complete("s", "u")
        self.assertNotIn("responseMimeType", transport.calls[1]["generationConfig"])

    def test_generation_mode_fallback(self):
        deadline = {"name": "예시", "due_ms": T.to_ms(2026, 12, 9, 18), "status": "PLANNED"}
        task = {"title": "예산 산출 근거 작성"}
        out = llm_mod.material_draft_ex(deadline, task, [])
        self.assertEqual(out["generation_mode"], "fallback")
        self.assertTrue(out["insufficient_materials"])
        self.assertFalse(out["quote_verified"])

    def test_generation_mode_llm_and_quote_verified(self):
        materials = [{"source_id": "drive:f1", "kind": "drive", "display_name": "사…(len=6)",
                      "excerpt": "예산 산출 근거 표를 별첨 B에 붙였습니다.",
                      "chars": 24}]
        deadline = {"name": "예시", "due_ms": T.to_ms(2026, 12, 9, 18), "status": "PLANNED"}
        task = {"title": "예산 산출 근거 작성"}

        class GoodLLM(llm_mod.LLMClient):
            name = "fake"
            is_fallback = False

            def draft(self, deadline, task, materials):
                return "# 초안\n- 예산 산출 근거 표를 별첨 B에 붙였습니다."

        out = llm_mod.material_draft_ex(deadline, task, materials, llm=GoodLLM())
        self.assertEqual(out["generation_mode"], "llm")
        self.assertFalse(out["insufficient_materials"])
        self.assertTrue(out["quote_verified"])
        self.assertEqual(out["unverified_quotes"], [])

    def test_generation_mode_fallback_after_error(self):
        materials = [{"source_id": "drive:f1", "kind": "drive", "excerpt": "마감은 12월 9일입니다.",
                      "chars": 20}]

        class BrokenLLM(llm_mod.LLMClient):
            name = "broken"
            is_fallback = False

            def draft(self, deadline, task, materials):
                raise llm_mod.LLMError("모델 응답 시간 초과", code="E_SOURCE_TIMEOUT")

        out = llm_mod.material_draft_ex({"name": "예시", "due_ms": T.to_ms(2026, 12, 9, 18)},
                                        {"title": "준비"}, materials, llm=BrokenLLM())
        self.assertEqual(out["generation_mode"], "fallback_after_error")
        self.assertIn("마감은 12월 9일입니다", out["body"])

    def test_unverified_quotes_are_reported(self):
        materials = [{"source_id": "drive:f1", "kind": "drive",
                      "excerpt": ("예산 산출 근거 표를 별첨 B에 붙였습니다. "
                                  "총액은 3,500만원입니다. "
                                  "담당자는 기획팀장입니다. "
                                  "제출 형식은 PDF입니다. "
                                  "마감일은 12월 9일입니다."),
                      "chars": 90}]

        class SparseLLM(llm_mod.LLMClient):
            name = "sparse"
            is_fallback = False

            def draft(self, deadline, task, materials):
                return "# 초안\n- 예산 산출 근거 표를 별첨 B에 붙였습니다."

        out = llm_mod.material_draft_ex({"name": "예시", "due_ms": T.to_ms(2026, 12, 9, 18)},
                                        {"title": "예산 산출 근거 작성"}, materials,
                                        llm=SparseLLM())
        self.assertFalse(out["quote_verified"])
        self.assertTrue(out["unverified_quotes"])

    def test_no_deadline_contract(self):
        item = {"source_id": "mail:news", "kind": "mail", "subject": "[소식] 이번 주 안내",
                "body_excerpt": "이번 주 소식입니다.", "quote": "이번 주 소식입니다."}
        normalized = llm_mod.normalize_extraction(
            {"no_deadline": True, "facts": {"action": "안내", "no_deadline": True,
                                            "due": {"mode": "unknown"}},
             "evidence_quote": "이번 주 소식입니다."}, item, NOW)
        self.assertTrue(normalized["no_deadline"])
        doc = new_doc()
        res = core.upsert_deadline(doc, normalized, {"source_id": "mail:news", "kind": "mail"}, NOW)
        self.assertEqual(res["action"], "no_deadline")
        self.assertEqual(doc["deadlines"], [])

    def test_normalize_extraction_keeps_change(self):
        item = {"source_id": "mail:x", "kind": "mail", "subject": "[기관] 연장 안내",
                "body_excerpt": "접수 기간을 12월 10일까지 연장합니다. 기존 서류는 유효합니다.",
                "quote": "접수 기간을 12월 10일까지 연장합니다."}
        out = llm_mod.normalize_extraction(
            {"facts": {"action": "접수", "due": {"mode": "absolute",
                                                 "due_local": "2026-12-10T18:00"}},
             "evidence_quote": "접수 기간을 12월 10일까지 연장합니다.",
             "change": {"kind": "extend", "reason": "기간 연장 안내"}}, item, NOW)
        self.assertEqual(out["change"]["kind"], "extend")
        self.assertEqual(out["change"]["reason"], "기간 연장 안내")


# =========================================================================== HTTP 경계
class TestHttpGates(unittest.TestCase):
    """실제 HTTP 경로에서도 발송·승인 게이트가 걸린다."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = JsonStore(Path(cls.tmp.name) / "store.json")
        cls.app = server.App(cls.store, FixtureGoogleSources(), token="")
        cls.app.ctx.settings["approval_secret"] = SECRET
        cls.httpd = server.make_server(cls.app, "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def _post(self, path, payload):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_send_without_adapter_over_http(self):
        status, body = self._post("/tools/send_briefing",
                                  {"now": T.to_iso(NOW), "channel": "email", "dry_run": False})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "E_NOT_CONNECTED")
        self.assertEqual(self.store.load()["meta"]["notify"]["generalSent"], 0)

    def test_approve_over_http_requires_bound_token(self):
        self._post("/tools/collect_sources", {"now": T.to_iso(NOW)})
        self._post("/tools/upsert_deadline", {
            "now": T.to_iso(NOW), "extraction": fixtures.extraction_for("mail:m4"),
            "plan": fixtures.plans()[1],
            "source": {"source_id": "mail:m4", "kind": "mail", "trust_level": "official"}})
        doc = self.store.load()
        did = by_action(doc, "서류 보완 회신")["deadline_id"]
        self._post("/tools/execute_delegated_task",
                   {"now": T.to_iso(NOW), "deadline_id": did, "action": "run"})
        status, body = self._post("/tools/execute_delegated_task",
                                  {"now": T.to_iso(NOW), "deadline_id": did, "action": "approve",
                                   "approval": {"token": "v2.1.deadbeef"}})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "E_APPROVAL_REQUIRED")

        # 승인 토큰 만료는 **서버 실제 시각**(security_now)으로 판정된다 — 고정 NOW로 발급하면
        # 그 날 5분 안에만 통과하는 시한부 테스트가 된다. 발급도 서버 현재 시각으로 맞춘다.
        approval = core.issue_approval(self.store.load(), did, SECRET, now=T.now_ms())
        status, body = self._post("/tools/execute_delegated_task",
                                  {"now": T.to_iso(NOW), "deadline_id": did, "action": "approve",
                                   "approval": approval})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "approved")
        # 같은 토큰 재사용은 거부된다
        status, body = self._post("/tools/execute_delegated_task",
                                  {"now": T.to_iso(NOW), "deadline_id": did, "action": "approve",
                                   "approval": approval})
        self.assertFalse(body["ok"])

    def test_health_reports_auth_and_adapter(self):
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertEqual(body["auth"], "none")
        self.assertIsNone(body["send_adapter"])
        self.assertEqual(body["tools"], 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
