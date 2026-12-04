"""v0.4.2 사전 개발 종료판 — ChatGPT 4차 검증이 요청한 최종 4가지 수정 회귀.

MVP Freeze 유지: 새 제품 기능 없음. 계약·계산만 고친다.

  A  테스트 환경 독립성 — build_app이 어댑터(gog·Notion) 초기화 **전에** 필수 보안 설정을 검사한다
  B  단일 시간 모델 — 점수의 `workable`을 `capacity_until`로 통합(공휴일·일정 점유가 준비 점수에 반영)
  C  검토 시간·순절감 통합 — pending은 `hours − review/60`, 실행 중(running)도 검토 시간을 사용자 부담에 포함
  D  접수 동일 건 — 성공 문장이 하나뿐이어도 대상 마감과 이어지는지 문장·문단·제목으로 확인
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import collect as collect_mod, core, fixtures, schema, server  # noqa: E402
from magam import timeutil as T                                            # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore                 # noqa: E402
from magam.errors import MagamError                                       # noqa: E402

BASE = fixtures.DEFAULT_BASE
NOW = T.to_ms(2026, 12, 9, 18, 20)
SUBMITTED = T.to_ms(2026, 12, 9, 17, 40)
SECRET = "v042-real-account-secret"
ENV_KEYS = ("MAGAM_GOOGLE_SOURCE_MODE", "MAGAM_MCP_TOKEN", "MAGAM_STORE_BACKEND",
            "MAGAM_STORE_PATH", "MAGAM_APPROVAL_SECRET", "MAGAM_GOG_BIN", "MAGAM_DEMO_MODE")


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


# =========================================================================== A. 환경 독립성
class TestBuildAppChecksSecurityBeforeAdapters(unittest.TestCase):
    """실계정·실저장 모드에서 비밀키·토큰 검사가 어댑터 생성보다 먼저 일어난다.

    gog가 설치돼 있지 않은 환경(=PATH에 없음)에서도 같은 설정 오류가 같은 코드로 나와야 하고,
    검사 단계에서 어댑터를 만들지 않아야 한다(외부 설치 여부에 의존하지 않는 테스트).
    """

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ENV_KEYS}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tearDown(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _real_mode_env(self) -> None:
        os.environ["MAGAM_GOOGLE_SOURCE_MODE"] = "gog"
        os.environ["MAGAM_STORE_BACKEND"] = "json"
        os.environ["MAGAM_STORE_PATH"] = str(Path(self.tmp.name) / "store.json")
        os.environ["MAGAM_GOG_BIN"] = "gog"          # 설치돼 있든 없든 결과가 같아야 한다
        os.environ["MAGAM_DEMO_MODE"] = "0"

    def test_missing_secret_reports_before_gog_is_touched(self):
        self._real_mode_env()
        os.environ["MAGAM_MCP_TOKEN"] = "token"
        os.environ.pop("MAGAM_APPROVAL_SECRET", None)
        with mock.patch("magam.adapters.google_sources.from_env",
                        side_effect=AssertionError("어댑터를 먼저 만들면 안 된다")):
            with self.assertRaises(MagamError) as ctx:
                server.build_app()
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

    def test_missing_token_reports_before_gog_is_touched(self):
        self._real_mode_env()
        os.environ.pop("MAGAM_MCP_TOKEN", None)
        os.environ["MAGAM_APPROVAL_SECRET"] = SECRET
        with mock.patch("magam.adapters.google_sources.from_env",
                        side_effect=AssertionError("어댑터를 먼저 만들면 안 된다")):
            with self.assertRaises(MagamError) as ctx:
                server.build_app()
        self.assertEqual(ctx.exception.code, "E_SOURCE_AUTH")

    def test_missing_secret_blocks_even_without_any_gog_binary(self):
        self._real_mode_env()
        os.environ["MAGAM_MCP_TOKEN"] = "token"
        os.environ["MAGAM_GOG_BIN"] = "magam-no-such-gog-binary"
        os.environ.pop("MAGAM_APPROVAL_SECRET", None)
        with self.assertRaises(MagamError) as ctx:
            server.build_app()
        self.assertEqual(ctx.exception.code, "E_APPROVAL_REQUIRED")

    def test_local_fixture_mode_still_builds(self):
        os.environ["MAGAM_GOOGLE_SOURCE_MODE"] = "fixture"
        os.environ["MAGAM_STORE_BACKEND"] = "json"
        os.environ["MAGAM_STORE_PATH"] = str(Path(self.tmp.name) / "store.json")
        os.environ.pop("MAGAM_MCP_TOKEN", None)
        os.environ.pop("MAGAM_APPROVAL_SECRET", None)
        app = server.build_app()
        self.assertEqual(app.store_name, "json")
        self.assertFalse(app.real_mode)


# =========================================================================== B. 단일 시간 모델
def time_deadline(hours: float, due: int) -> dict:
    return schema.make_deadline("DL-v042time01", "k", "시간 모델", due,
                                tasks=[schema.make_task("작업", hours, task_id="DL-v042time01#t1")])


class TestScoreUsesCapacity(unittest.TestCase):
    def setUp(self):
        self.now = T.to_ms(2026, 12, 23, 9, 0)       # 수 09:00
        self.due = T.to_ms(2026, 12, 28, 18, 0)      # 월 18:00 (12/25 금 공휴일)

    def test_workable_equals_capacity_until(self):
        deadline = time_deadline(1.0, self.due)
        model = core.TimeModel(self.now, 4.0)
        self.assertEqual(model.score(deadline)["workable"],
                         model.capacity_until(self.due))

    def test_holiday_lowers_workable_and_raises_prep(self):
        deadline = time_deadline(8.0, self.due)
        plain = core.TimeModel(self.now, 4.0).score(deadline)
        holiday = core.TimeModel(self.now, 4.0, holidays={"2026-12-25"}).score(deadline)
        self.assertGreater(plain["workable"], holiday["workable"])
        self.assertGreater(holiday["prep_ratio"], plain["prep_ratio"])
        self.assertGreater(holiday["prep"], plain["prep"])
        self.assertGreater(holiday["total"], plain["total"])

    def test_busy_intervals_lower_workable(self):
        deadline = time_deadline(8.0, self.due)
        plain = core.TimeModel(self.now, 4.0).score(deadline)
        busy = core.TimeModel(self.now, 4.0, busy_intervals=[
            (T.to_ms(2026, 12, 24, 9), T.to_ms(2026, 12, 24, 18))]).score(deadline)
        self.assertLess(busy["workable"], plain["workable"])
        self.assertGreaterEqual(busy["prep"], plain["prep"])
        self.assertEqual(busy["need_hours"], plain["need_hours"])

    def test_no_capacity_still_scores_without_crash(self):
        # 마감이 오늘 밤(작업창 밖) → 가용 0 → 최소 0.5로 나눠 준비 위험 최대
        night = T.to_ms(2026, 12, 23, 23, 0)
        deadline = time_deadline(2.0, night)
        score = core.TimeModel(T.to_ms(2026, 12, 23, 22, 30), 4.0).score(deadline)
        self.assertEqual(score["workable"], 0.5)
        self.assertEqual(score["prep"], 25)
        self.assertTrue(score["scored"])


# =========================================================================== C. 검토 시간·순절감
class TestReviewAndNetSaving(unittest.TestCase):
    def setUp(self):
        self.doc = new_doc()
        collect_fixtures(self.doc)
        ingest(self.doc, ids=["mail:m4", "mail:m1"])
        self.gov = by_action(self.doc, "서류 보완 회신")
        self.did = self.gov["deadline_id"]
        self.now = T.to_ms(2026, 12, 9, 9, 0)

    def _after(self) -> float:
        """이 마감만의 누적 after (= need − 위임 예정 순절감)."""
        return core.cumulative_plan([self.gov], self.now, 4.0)["rows"][0]["after"]

    def test_pending_saved_is_net_of_review(self):
        task = self.gov["tasks"][0]
        task["delegate_selected"] = True
        self.assertEqual(core.pending_saved_hours(self.gov),
                         core.r2(float(task["hours"]) - float(task["review_minutes"]) / 60.0))

    def test_running_review_minutes_count_as_user_burden(self):
        task = self.gov["tasks"][0]
        task["owner"] = "agent"
        task["status"] = "running"
        task["review_minutes"] = 12
        self.assertAlmostEqual(core.review_hours(self.gov), 0.2, places=2)
        # running 작업은 open_user_tasks에 들어가지 않으므로 부담이 두 번 세지지 않는다
        self.assertNotIn(task, core.open_user_tasks(self.gov))
        user_hours = sum(float(t.get("hours") or 0) for t in core.open_user_tasks(self.gov))
        self.assertAlmostEqual(core.need_hours(self.gov), core.r2(user_hours + 0.2), places=2)

    def test_no_double_subtraction_across_stages(self):
        """위임 전 → 실행 중 → 승인 대기 → 승인 완료 → 반려 전환에서 부담·절감이 튀지 않는다."""
        before_need = core.need_hours(self.gov)
        before_after = self._after()
        self.assertEqual(before_need, 3.0)                  # 0.3+1.5+0.7+0.3+0.2
        self.assertEqual(before_after, 3.0)                 # 위임 예정 없음

        run = core.execute_delegated_task(self.doc, self.did, "run", self.now)
        self.assertEqual(run["status"], "awaiting_review")
        awaiting_need = core.need_hours(self.gov)
        awaiting_after = self._after()
        review = core.review_hours(self.gov)
        self.assertAlmostEqual(awaiting_need, core.r2(0.5 + review), places=2)
        self.assertAlmostEqual(awaiting_after, awaiting_need, places=1)   # pending 0
        self.assertAlmostEqual(review, 20 / 60, places=2)

        approval = core.issue_approval(self.doc, self.did, SECRET, now=self.now)
        approved = core.execute_delegated_task(self.doc, self.did, "approve", self.now,
                                               approval=approval,
                                               settings={"approval_secret": SECRET})
        self.assertEqual(core.review_hours(self.gov), 0)
        self.assertEqual(core.need_hours(self.gov), 0.5)     # 승인 뒤 검토 시간 소멸
        self.assertEqual(self._after(), 0.5)
        # 승인 기준 추정 순절감 = Σ소요 − 검토분/60, 누적 표의 after와 같은 방향
        self.assertEqual(approved["net_saved_hours"], 2.17)
        self.assertEqual(core.actual_saved_hours(self.gov), 2.17)
        self.assertLess(self._after(), awaiting_after)
        self.assertLess(before_after - self._after(), before_need)   # 과대 절감 아님

    def test_reject_restores_burden_without_review_leftover(self):
        core.execute_delegated_task(self.doc, self.did, "run", self.now)
        core.execute_delegated_task(self.doc, self.did, "reject", self.now)
        self.assertEqual(core.review_hours(self.gov), 0)
        self.assertEqual(core.need_hours(self.gov), 3.0)     # 원래 부담으로 복귀
        self.assertEqual(self._after(), 3.0)
        self.assertEqual(core.actual_saved_hours(self.gov), 0.0)

    def test_delegate_selected_to_running_keeps_after_stable(self):
        task = self.gov["tasks"][1]                          # 예산 산출 근거 1.5h, 검토 10분
        task["delegate_selected"] = True
        planned_after = self._after()                        # 3.0 − (1.5 − 10/60)
        task["delegate_selected"] = False
        task["owner"] = "agent"
        task["status"] = "running"
        running_after = self._after()                        # 실행이 시작돼도 남는 부담은 같다
        self.assertAlmostEqual(planned_after, running_after, places=1)


# =========================================================================== D. 접수 동일 건
class ReceiptCase(unittest.TestCase):
    def setUp(self):
        self.doc = new_doc()
        collect_fixtures(self.doc)
        ingest(self.doc, ["mail:m4", "mail:m1"])
        self.gov = by_action(self.doc, "서류 보완 회신")
        self.gov["target"] = self.gov.get("target") or "사업계획서"
        self.did = self.gov["deadline_id"]
        self.completed = [t["task_id"] for t in self.gov.get("tasks", [])
                          if t.get("status") != "done" and not core.is_submission_task(t)]

    def confirm(self, sid: str, quote: str, **over):
        ev = {"source_id": sid, "quote": quote}
        ev.update(over.pop("evidence", {}))
        return core.confirm_submission(
            self.doc, self.did, over.pop("submitted_at", T.to_iso(SUBMITTED)), ev,
            over.pop("now", NOW),
            completed_task_ids=over.pop("completed_task_ids", self.completed))


class TestSingleSuccessSentenceSameCase(ReceiptCase):
    def test_normal_single_receipt_mail_still_confirms(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:ok-single")
        res = self.confirm("mail:ok-single", "보완 서류를 정상 접수했습니다.")
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertTrue(res["same_case"])

    def test_single_success_about_other_document_is_blocked(self):
        # 제목·원문 전체에는 대상(사업계획서)이 있지만, 성공 문장은 다른 서류(예산서)만 말한다.
        add_receipt(self.doc,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="예산서는 정상 접수되었습니다.",
                    quote="예산서는 정상 접수되었습니다.", sid="mail:other-only")
        with self.assertRaises(MagamError) as ctx:
            self.confirm("mail:other-only", "예산서는 정상 접수되었습니다.")
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")
        self.assertIn("확인 필요", ctx.exception.message)
        self.assertIn("다른 서류", ctx.exception.message)
        self.assertEqual(self.gov["status"], "DISCOVERED")

    def test_single_success_without_identity_anywhere_needs_confirmation(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 서류 접수 안내",
                    body="접수가 완료되었습니다.",
                    quote="접수가 완료되었습니다.", sid="mail:no-identity")
        with self.assertRaises(MagamError) as ctx:
            self.confirm("mail:no-identity", "접수가 완료되었습니다.")
        self.assertEqual(ctx.exception.code, "E_NO_EVIDENCE")
        self.assertIn("확인 필요", ctx.exception.message)

    def test_single_success_naming_the_target_passes(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 접수 결과 안내",
                    body="사업계획서 보완 서류를 정상 접수했습니다.",
                    quote="사업계획서 보완 서류를 정상 접수했습니다.", sid="mail:named")
        res = self.confirm("mail:named", "사업계획서 보완 서류를 정상 접수했습니다.")
        self.assertEqual(res["status"], "CONFIRMED")

    def test_section_heading_can_link_the_sentence(self):
        # 본문에 대상이 없어도 바로 위 제목/머리말이 대상을 밝히면 같은 건으로 본다.
        add_receipt(self.doc,
                    subject="[정부지원 과제] 접수 결과 안내",
                    body="[사업계획서 보완 서류]\n보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:heading")
        res = self.confirm("mail:heading", "보완 서류를 정상 접수했습니다.")
        self.assertEqual(res["status"], "CONFIRMED")

    def test_link_result_is_reported_in_detail(self):
        add_receipt(self.doc,
                    subject="[정부지원 과제] 사업계획서 보완 서류 접수 확인",
                    body="보완 서류를 정상 접수했습니다.",
                    quote="보완 서류를 정상 접수했습니다.", sid="mail:detail")
        try:
            self.confirm("mail:detail", "보완 서류를 정상 접수했습니다.")
        except MagamError as exc:                            # 이 경로는 성공해야 한다
            self.fail(f"정상 단일 접수 메일이 막혔다: {exc.message}")
        verdict = core.verify_evidence(
            self.gov, [s for s in self.doc["sources"] if s["source_id"] == "mail:detail"][0],
            {"source_id": "mail:detail", "quote": "보완 서류를 정상 접수했습니다."})
        self.assertIn("case_link", verdict)
        self.assertTrue(verdict["case_link"]["linked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
