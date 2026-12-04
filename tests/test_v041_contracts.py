"""v0.4.1 실계정 공개 전 최소 수정 — 재현·차단 회귀.

ChatGPT 3차 검증이 요청한 항목만 고정한다(MVP Freeze: 신규 제품 기능 없음).

  C-1  접수 승인 범위에 정렬·정규화한 completed_task_ids를 포함 — 승인 뒤 목록이 바뀌면 토큰 실패
  C-2  실계정·실저장 모드는 MAGAM_APPROVAL_SECRET과 접수 승인 강제가 필수
  C-3  비밀키는 도구·모델 응답으로 나가지 않는다
  E-1  인용은 문장 전체 일치만 인정 — 접두(120/60/30자) 일치는 '검증 불가'로 분리
  E-2  서버가 기록한 수신/수집 시각이 없으면 호출자 시각만으로 확정하지 않는다
  E-3  이미 기록된 제출 시각은 호출자가 바꿀 수 없다
  E-4  접수 성공 문장이 대상 마감과 동일 건인지 검사한다
  E-5  실운영에서 미래 제출 시각은 차단한다
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import collect as collect_mod, core, fixtures, schema, server, tools  # noqa: E402
from magam import timeutil as T                                                 # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore                      # noqa: E402
from magam.errors import MagamError                                             # noqa: E402

BASE = fixtures.DEFAULT_BASE
NOW = T.to_ms(2026, 12, 9, 18, 20)
SUBMITTED = T.to_ms(2026, 12, 9, 17, 40)
SECRET = "v041-real-account-secret"


# =========================================================================== 도우미
def new_doc() -> dict:
    return schema.new_doc()


def collect_fixtures(doc: dict, now: int = T.to_ms(2026, 12, 4, 18, 30)) -> None:
    src = FixtureGoogleSources(BASE)
    res = src.collect(now=now)
    collect_mod.collect_sources(doc, now, raw_items=res["items"], failures=res["failures"])


def ingest(doc: dict, ids, now: int = T.to_ms(2026, 12, 4, 18, 30)) -> None:
    exs = {e["source_id"]: e for e in fixtures.extractions(BASE)}
    plans = {p["source_id"]: p for p in fixtures.plans(BASE)}
    for sid in ids:
        src = fixtures.source_for(sid, BASE)
        core.upsert_deadline(doc, exs[sid],
                             {"source_id": sid, "kind": src["kind"],
                              "received_at": src["received_at"],
                              "trust_level": src["trust_level"]},
                             now, plan=plans.get(sid))


def by_action(doc: dict, action: str) -> dict:
    for d in doc["deadlines"]:
        if d.get("action") == action:
            return d
    raise AssertionError(f"마감 없음: {action}")


def add_receipt(doc: dict, *, subject: str, body: str, quote: str, sid: str,
                received_at=None, now: int = NOW) -> dict:
    item = {"source_id": sid, "kind": "mail",
            "received_at": T.to_iso(received_at if received_at is not None else now),
            "from_label": "support@example.org", "subject": subject, "body": body,
            "quote": quote, "trust_level": "official"}
    collect_mod.collect_sources(doc, now, raw_items=[item])
    return item


class ReceiptCase(unittest.TestCase):
    """서류 보완 회신 + 접수 확인 메일 — 접수 계약 테스트 공통 준비."""

    def setUp(self):
        self.doc = new_doc()
        collect_fixtures(self.doc)
        ingest(self.doc, ["mail:m4", "mail:m1"])
        self.gov = by_action(self.doc, "서류 보완 회신")
        self.gov["target"] = self.gov.get("target") or "사업계획서"
        self.did = self.gov["deadline_id"]
        add_receipt(self.doc,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다. 접수번호: RCPT-2026-7788",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:r1")
        self.completed = [t["task_id"] for t in self.gov.get("tasks", [])
                          if t.get("status") != "done" and not core.is_submission_task(t)]

    def confirm(self, **over):
        ev = {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."}
        ev.update(over.pop("evidence", {}))
        return core.confirm_submission(
            self.doc, self.did, over.pop("submitted_at", T.to_iso(SUBMITTED)), ev,
            over.pop("now", NOW),
            completed_task_ids=over.pop("completed_task_ids", self.completed),
            approval=over.pop("approval", None),
            settings=over.pop("settings", None),
            security_now=over.pop("security_now", None))


# =========================================================================== C-1 승인 범위
class TestConfirmScopeBindsCompletedTasks(ReceiptCase):
    def test_scope_normalizes_order_and_duplicates(self):
        a = core.confirm_scope(self.did, T.to_iso(SUBMITTED), "보완 서류를 정상 접수했습니다.",
                               "mail:r1", completed_task_ids=["b", "a", "a"])
        b = core.confirm_scope(self.did, T.to_iso(SUBMITTED), "보완 서류를 정상 접수했습니다.",
                               "mail:r1", completed_task_ids=["a", "b"])
        self.assertEqual(a, b)

    def test_scope_changes_when_task_list_changes(self):
        a = core.confirm_scope(self.did, T.to_iso(SUBMITTED), "q", "mail:r1",
                               completed_task_ids=["a"])
        b = core.confirm_scope(self.did, T.to_iso(SUBMITTED), "q", "mail:r1",
                               completed_task_ids=["a", "b"])
        self.assertNotEqual(a["artifact_hash"], b["artifact_hash"])

    def test_token_issued_before_adding_task_is_rejected(self):
        settings = {"approval_secret": SECRET, "real_mode": True}
        approval = core.issue_confirm_approval(
            self.doc, self.did, T.to_iso(SUBMITTED),
            {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."},
            SECRET, now=NOW, completed_task_ids=self.completed[:1])
        with self.assertRaises(MagamError) as ctx:
            self.confirm(settings=settings, approval=approval)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertEqual(self.gov["status"], "DISCOVERED")

    def test_token_matches_exact_completed_list_and_is_single_use(self):
        settings = {"approval_secret": SECRET, "real_mode": True}
        approval = core.issue_confirm_approval(
            self.doc, self.did, T.to_iso(SUBMITTED),
            {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."},
            SECRET, now=NOW, completed_task_ids=self.completed)
        res = self.confirm(settings=settings, approval=approval)
        self.assertTrue(res["user_approval_verified"])
        # 상태만 되돌려도 같은 토큰은 1회용 기록 때문에 다시 통하지 않는다.
        self.gov["status"] = "SUBMITTED"
        with self.assertRaises(MagamError) as ctx:
            self.confirm(settings=settings, approval=approval)
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        self.assertIn("이미 사용", ctx.exception.message)

    def test_issuer_accepts_completed_ids_from_evidence(self):
        scope = core.confirm_scope(self.did, T.to_iso(SUBMITTED), "q", "mail:r1",
                                   completed_task_ids=["b", "a"])
        approval = core.issue_confirm_approval(
            self.doc, self.did, T.to_iso(SUBMITTED),
            {"source_id": "mail:r1", "quote": "q", "completed_task_ids": ["a", "b"]},
            SECRET, now=NOW)
        self.assertEqual(approval["scope"], scope)


# =========================================================================== C-2 실모드 필수 설정
class TestRealModeRequiresApprovalSecret(unittest.TestCase):
    def test_build_app_refuses_real_mode_without_secret(self):
        keys = ("MAGAM_GOOGLE_SOURCE_MODE", "MAGAM_MCP_TOKEN", "MAGAM_STORE_BACKEND",
                "MAGAM_STORE_PATH", "MAGAM_APPROVAL_SECRET", "MAGAM_GOG_BIN")
        saved = {k: os.environ.get(k) for k in keys}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        try:
            os.environ["MAGAM_GOOGLE_SOURCE_MODE"] = "gog"
            os.environ["MAGAM_STORE_BACKEND"] = "json"
            os.environ["MAGAM_STORE_PATH"] = str(Path(tmp.name) / "store.json")
            os.environ["MAGAM_MCP_TOKEN"] = "token"
            os.environ["MAGAM_GOG_BIN"] = "gog"
            os.environ.pop("MAGAM_APPROVAL_SECRET", None)
            with self.assertRaises(MagamError) as ctx:
                server.build_app()
            self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_confirm_approval_is_forced_in_real_mode(self):
        class FakeNotion:
            name = "notion"

        saved = os.environ.get("MAGAM_REQUIRE_CONFIRM_APPROVAL")
        os.environ["MAGAM_REQUIRE_CONFIRM_APPROVAL"] = "0"
        try:
            app = server.App(FakeNotion(), FixtureGoogleSources(), token="t",
                             approval_secret=SECRET)
            self.assertTrue(core.confirm_approval_required(app.ctx.settings))
            self.assertTrue(core.is_live_mode(app.ctx.settings))
            self.assertTrue(app.health()["confirm_approval"])
        finally:
            if saved is None:
                os.environ.pop("MAGAM_REQUIRE_CONFIRM_APPROVAL", None)
            else:
                os.environ["MAGAM_REQUIRE_CONFIRM_APPROVAL"] = saved


# =========================================================================== C-3 비밀키 비노출
class TestSecretNeverLeavesServer(unittest.TestCase):
    def _app(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = JsonStore(Path(tmp.name) / "store.json")
        return server.App(store, FixtureGoogleSources(), token="", approval_secret=SECRET)

    def test_tool_responses_do_not_contain_secret(self):
        app = self._app()
        doc = app.store.load()
        collect_fixtures(doc)
        ingest(doc, ["mail:m4", "mail:m1"])
        app.store.save(doc)
        gov = by_action(doc, "서류 보완 회신")
        add_receipt(doc, subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:nosecret")
        app.store.save(doc)
        completed = [t["task_id"] for t in gov["tasks"]
                     if t["status"] != "done" and not core.is_submission_task(t)]
        evidence = {"source_id": "mail:nosecret", "quote": "보완 서류를 정상 접수했습니다."}
        missing = tools.dispatch(app.ctx, "confirm_submission", {
            "now": T.to_iso(NOW), "deadline_id": gov["deadline_id"],
            "submitted_at": T.to_iso(SUBMITTED), "evidence": evidence,
            "completed_task_ids": completed})
        self.assertFalse(missing["ok"])
        self.assertNotIn(SECRET, json.dumps(missing, ensure_ascii=False))

        approval = core.issue_confirm_approval(
            app.store.load(), gov["deadline_id"], T.to_iso(SUBMITTED), evidence, SECRET,
            now=T.to_ms(2026, 12, 9, 18, 20), completed_task_ids=completed)
        app.ctx.clock = lambda: T.to_ms(2026, 12, 9, 18, 20)
        ok = tools.dispatch(app.ctx, "confirm_submission", {
            "now": T.to_iso(NOW), "deadline_id": gov["deadline_id"],
            "submitted_at": T.to_iso(SUBMITTED), "evidence": evidence,
            "completed_task_ids": completed, "approval": approval})
        self.assertTrue(ok["ok"], ok)
        self.assertNotIn(SECRET, json.dumps(ok, ensure_ascii=False))
        self.assertNotIn(SECRET, json.dumps(tools.manifest(), ensure_ascii=False))


# =========================================================================== E-1 인용 일치
class TestQuoteMustMatchInFull(ReceiptCase):
    def test_prefix_only_quote_is_unverifiable(self):
        tail = "가나다라마바사아자차카타파하" * 12
        body = "보완 서류를 정상 접수했습니다. " + tail + " 원문 끝."
        quote = "보완 서류를 정상 접수했습니다. " + tail + " 다른 끝."
        add_receipt(self.doc, subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body=body, quote="보완 서류를 정상 접수했습니다.", sid="mail:prefix")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:prefix", "quote": quote})
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")
        self.assertIn("일치", ctx.exception.message)
        self.assertEqual(self.gov["status"], "DISCOVERED")

    def test_exact_quote_status_is_reported(self):
        res = self.confirm()
        self.assertEqual(res["quote_status"], "exact")
        self.assertTrue(res["quote_in_source"])
        self.assertTrue(res["same_case"])

    def test_quote_match_helper_has_no_prefix_success(self):
        hay = core._text_norm("보완 서류를 정상 접수했습니다. " + "가" * 200)
        q = "보완 서류를 정상 접수했습니다. " + "가" * 200 + "나"
        self.assertEqual(core._quote_match(q, hay)["status"], "partial")
        self.assertFalse(core._quote_in_text(q, hay))
        self.assertTrue(core._quote_in_text("보완 서류를 정상 접수했습니다.", hay))


# =========================================================================== E-2 서버 수신 시각
class TestServerReceiveTimeRequired(ReceiptCase):
    def _strip_server_times(self, sid: str) -> None:
        for record in self.doc["sources"]:
            if record["source_id"] == sid:
                record.pop("received_at", None)
                record.pop("collected_at", None)
                return
        raise AssertionError(sid)

    def test_no_server_time_blocks_even_with_caller_time(self):
        self._strip_server_times("mail:r1")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"received_at": T.to_iso(T.to_ms(2026, 12, 9, 18, 15))})
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")
        self.assertIn("수신", ctx.exception.message)
        self.assertEqual(self.gov["status"], "DISCOVERED")

    def test_collected_at_is_recorded_at_collection(self):
        record = [s for s in self.doc["sources"] if s["source_id"] == "mail:r1"][0]
        self.assertTrue(record.get("collected_at"))


# =========================================================================== E-3 제출 시각 고정
class TestSubmittedAtIsImmutable(ReceiptCase):
    def _mark_submitted(self) -> None:
        self.gov["tasks"] = []
        core.transition_status(self.doc, self.did, "SUBMITTED",
                               T.to_ms(2026, 12, 9, 17, 45), actor="user",
                               submitted_at=T.to_iso(SUBMITTED))

    def test_different_submitted_at_is_rejected(self):
        self._mark_submitted()
        with self.assertRaises(MagamError) as ctx:
            self.confirm(submitted_at=T.to_iso(T.to_ms(2026, 12, 9, 17, 55)),
                         completed_task_ids=[])
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("제출 일시", ctx.exception.message)
        self.assertNotEqual(self.gov["status"], "CONFIRMED")

    def test_same_submitted_at_is_accepted(self):
        self._mark_submitted()
        res = self.confirm(completed_task_ids=[])
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertEqual(self.gov["submitted_at_ms"], SUBMITTED)


# =========================================================================== E-4 동일 건 검사
class TestSuccessSentenceSameCase(ReceiptCase):
    def test_success_sentence_without_target_identity_is_rejected(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 서류 접수 확인",
                    body="사업계획서 보완 서류를 정상 접수했습니다. "
                         "다른 기관 예산서는 정상 접수되었습니다.",
                    quote="예산서는 정상 접수되었습니다.", sid="mail:other-case")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:other-case",
                                   "quote": "예산서는 정상 접수되었습니다."})
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("동일 건", ctx.exception.message)

    def test_success_sentence_with_target_identity_passes(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 서류 접수 확인",
                    body="사업계획서 보완 서류를 정상 접수했습니다. "
                         "다른 기관 예산서는 정상 접수되었습니다.",
                    quote="사업계획서 보완 서류를 정상 접수했습니다.", sid="mail:my-case")
        res = self.confirm(evidence={"source_id": "mail:my-case",
                                     "quote": "사업계획서 보완 서류를 정상 접수했습니다."})
        self.assertTrue(res["same_case"])
        self.assertEqual(res["status"], "CONFIRMED")

    def test_success_only_outside_quote_is_rejected(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다. 문의는 담당자에게 해 주세요.",
                    quote="문의는 담당자에게 해 주세요.", sid="mail:outside")
        with self.assertRaises(MagamError) as ctx:
            self.confirm(evidence={"source_id": "mail:outside",
                                   "quote": "문의는 담당자에게 해 주세요."})
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")


# =========================================================================== E-5 미래 제출 시각
class TestFutureSubmittedAt(ReceiptCase):
    def test_live_mode_blocks_future_submission(self):
        future = T.to_iso(T.to_ms(2026, 12, 9, 19, 30))
        # 호출자 now는 제출 이후(19:40)로 주장해도, 서버 실제 시각(security_now 18:20)보다 미래면 막힌다.
        with self.assertRaises(MagamError) as ctx:
            self.confirm(submitted_at=future, now=T.to_ms(2026, 12, 9, 19, 40),
                         settings={"approval_secret": SECRET, "real_mode": True},
                         approval=core.issue_confirm_approval(
                             self.doc, self.did, future,
                             {"source_id": "mail:r1", "quote": "보완 서류를 정상 접수했습니다."},
                             SECRET, now=T.to_ms(2026, 12, 9, 19, 40), completed_task_ids=self.completed),
                         security_now=NOW)
        self.assertEqual(ctx.exception.code, "E_CONFLICT")
        self.assertIn("미래", ctx.exception.message)

    def test_demo_mode_allows_future_for_simulation(self):
        future = T.to_iso(T.to_ms(2026, 12, 9, 19, 30))
        add_receipt(self.doc, now=T.to_ms(2026, 12, 9, 19, 35),
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:future-receipt")
        res = self.confirm(submitted_at=future, now=T.to_ms(2026, 12, 9, 19, 40),
                           security_now=NOW,
                           evidence={"source_id": "mail:future-receipt"})
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertFalse(res["on_time"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
