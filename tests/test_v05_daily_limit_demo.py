"""v0.5 데모 확장 — 하루 제출 2회 제한 시나리오(한빛물공단 AI 챌린지).

사용자 요청: "지금 케이워터처럼 하루에 두번 제한있어서 시간 나눠서 해야하는 일정도 추가해바".
데모 시드에 **같은 날 두 번만 낼 수 있는** 경진대회 제출을 1차(11:30)·2차(21:00) 두 창으로 넣고,
그 제한(`daily_limit`)과 배분 규칙(`constraints`)이 가용시간·계획·브리핑에 함께 드러나는지 고정한다.

  A  시드: 1차 11:30 · 2차 21:00, 하루 2회 제한·제약 문장, 제출 작업은 위임 불가
  B  계산: 누적 표가 같은 날 11:30과 21:00을 **따로** 계산한다
  C  기존 시연 줄기 유지: 10:00 코드나무 0.5h 부족 → 승인 후 0h
  D  노출: 일정·에이전트 요약·브리핑 문구에 제약이 나온다
  E  계약: daily_limit 범위·constraints 개수/길이 검증, 병합 시 중복 없이 채움
  F  재수집: 같은 공지가 다른 마감으로 중복 생성되지 않는다(하루 2회 제한 마감은 정확히 2건)
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import core, demo, schema, tools                      # noqa: E402
from magam import timeutil as T                                 # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore       # noqa: E402
from magam.errors import MagamError                              # noqa: E402

BASE = T.to_ms(2026, 12, 9, 9, 0)          # 데모 기준 시각(수 09:00)
NOTICE = "mail:demo-c-notice"
KEYWORD = "한빛물공단"


class DailyLimitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mgr = demo.DemoManager(root=Path(self.tmp.name) / "tenants", base_now=BASE,
                                    public_base_url="")
        self.ctx = tools.ToolContext(JsonStore(Path(self.tmp.name) / "main.json"),
                                     FixtureGoogleSources(), settings={}, tenants=self.mgr)

    # ---------------------------------------------------------------- 도우미
    def tenant(self, conversation: str = "conv-1") -> "demo.Tenant":
        tenant = self.mgr.create()
        out = tools.dispatch(self.ctx, "run_agent_cycle",
                             {"demo": {"action": "link"}, "link_code": tenant.code},
                             conversation=conversation)
        self.assertTrue(out.get("ok"), out)
        return tenant

    def schedule(self, conversation: str = "conv-1") -> dict:
        out = tools.dispatch(self.ctx, "compute_risk_and_schedule", {}, conversation=conversation)
        self.assertTrue(out.get("ok"), out)
        return out

    def named(self, rows, needle):
        found = [r for r in rows if needle in (r.get("name") or "")]
        self.assertTrue(found, f"{needle} 항목 없음: {[r.get('name') for r in rows]}")
        return found


class TestSeedScenario(DailyLimitCase):
    """A — 하루 2회 제한 시나리오가 시드에 두 제출 창으로 들어간다."""

    def test_two_submission_windows_with_daily_limit(self):
        tenant = self.tenant()
        doc = tenant.store.load()
        rows = self.named(doc["deadlines"], KEYWORD)
        self.assertEqual(len(rows), 2, [d["name"] for d in rows])
        first = self.named(rows, "1차")[0]
        second = self.named(rows, "2차")[0]
        self.assertEqual(first["due_ms"], T.to_ms(2026, 12, 9, 11, 30))
        self.assertEqual(second["due_ms"], T.to_ms(2026, 12, 9, 21, 0))
        for deadline in (first, second):
            self.assertEqual(deadline["daily_limit"], 2)
            self.assertTrue(deadline["constraints"])
            self.assertTrue(any("2회" in c for c in deadline["constraints"]), deadline["constraints"])
            self.assertEqual(deadline["notice_id"], "HB-2026-AI")
            self.assertEqual(deadline["status"], "PLANNED")
        # 1차는 오전, 2차는 밤 — 두 창의 시각이 다르고 둘 다 오늘이다.
        self.assertLess(first["due_ms"], second["due_ms"])
        self.assertEqual(T.day_key(first["due_ms"]), T.day_key(second["due_ms"]))

    def test_submit_tasks_are_user_only(self):
        tenant = self.tenant()
        for deadline in self.named(tenant.store.load()["deadlines"], KEYWORD):
            submits = [t for t in deadline["tasks"] if "제출" in t["title"]]
            self.assertTrue(submits, deadline["name"])
            for task in submits:
                self.assertFalse(task["delegable"], task["title"])
                self.assertFalse(task["auto_run"], task["title"])

    def test_notice_is_recorded_but_not_reanalyzed(self):
        tenant = self.tenant()
        records = [r for r in tenant.store.load()["sources"] if r["source_id"] == NOTICE]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["analysis_status"], "analyzed")
        self.assertIn("하루 제출 2회", records[0]["raw_text"])
        # 재수집 목록에서는 빠져 있다 — 같은 공지가 다른 마감으로 또 생기지 않는다.
        self.assertNotIn(NOTICE, [i["source_id"] for i in tenant.sources.collect()["items"]])
        self.assertIn(NOTICE, [i["source_id"] for i in tenant.source_items])


class TestScheduleSplit(DailyLimitCase):
    """B·C — 누적 표는 두 제출 창을 따로 계산하고, 기존 시연 줄기는 그대로다."""

    def test_cumulative_rows_split_noon_and_night(self):
        self.tenant()
        rows = self.schedule()["cumulative"]["rows"]
        dues = [row["due"] for row in rows]
        self.assertIn(T.to_ms(2026, 12, 9, 11, 30), dues)
        self.assertIn(T.to_ms(2026, 12, 9, 21, 0), dues)
        by_due = {row["due"]: row for row in rows}
        self.assertGreater(by_due[T.to_ms(2026, 12, 9, 21, 0)]["need"],
                           by_due[T.to_ms(2026, 12, 9, 11, 30)]["need"])

    def test_existing_demo_story_keeps_0_5_deficit(self):
        tenant = self.tenant()
        schedule = self.schedule()
        # 10:00 코드나무 구간만 0.5h 부족 — 하루 2회 제한 시나리오가 이 줄기를 흔들지 않는다.
        worst = schedule["cumulative"]["worst"]
        self.assertEqual(T.to_ms(2026, 12, 9, 10, 0), worst["due"])
        self.assertEqual(worst["deficit"], 0.5)
        deficits = {row["due"]: row["deficit"] for row in schedule["cumulative"]["rows"]}
        self.assertEqual(deficits[T.to_ms(2026, 12, 9, 11, 30)], 0.0)
        self.assertEqual(deficits[T.to_ms(2026, 12, 9, 21, 0)], 0.0)
        # 승인 뒤에는 부족이 0h로 풀린다(시연 2:50 장면).
        run = tools.dispatch(self.ctx, "run_agent_cycle", {"drafts": 2}, conversation="conv-1")
        self.assertTrue(run.get("ok"), run)
        pending = self.mgr.pending_for_page(tenant)
        target = [r for r in pending if "코드나무" in r["deadline_name"]][0]
        self.mgr.apply(tenant, target["request_id"], target["csrf"])
        after = self.schedule()
        self.assertEqual(after["cumulative"]["worst"]["deficit"], 0.0)
        self.assertEqual(after["cumulative"]["worst_after"]["deficit"], 0.0)

    def test_daily_limit_items_carry_constraints(self):
        self.tenant()
        items = self.named(self.schedule()["items"], KEYWORD)
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertEqual(item["daily_limit"], 2)
            self.assertTrue(item["constraints"])
            self.assertIn("하루 2회 제한", " ".join(item["constraints"]))


class TestConstraintSurfaces(DailyLimitCase):
    """D — 제약이 에이전트 요약과 브리핑 문구에 함께 나온다."""

    def test_agent_schedule_and_briefing_show_constraint(self):
        self.tenant()
        out = tools.dispatch(self.ctx, "run_agent_cycle", {"drafts": 0}, conversation="conv-1")
        self.assertTrue(out.get("ok"), out)
        # 요약은 이름을 가리므로(mask_name) 하루 2회 제한 마크로 찾는다.
        rows = [r for r in out["schedule"]["items"] if r.get("daily_limit") == 2]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertTrue(row["constraints"])
        preview = out["steps"]["briefing"]["preview"]
        self.assertIn("하루 2회 제한", preview)
        self.assertIn("1차", preview)
        self.assertIn("21:00", preview)


class TestDailyLimitContract(unittest.TestCase):
    """E — daily_limit·constraints 계약(범위·개수·길이)과 병합."""

    def doc(self):
        return schema.new_doc(13.0)

    def extraction(self, **facts_extra):
        facts = {"institution": "예시기관", "action": "모델 제출", "round": "2026",
                 "target": "결과물", "notice_id": "EX-1", "category": "공모전",
                 "due": {"mode": "absolute", "due_local": "2026-12-09T18:00"},
                 "loss": {"level": "high"}, "recoverable": "no"}
        facts.update(facts_extra)
        return {"source_id": "mail:x", "facts": facts,
                "evidence_quote": "2026-12-09 18:00까지 제출입니다."}

    def upsert(self, doc, extraction, source=None):
        return core.upsert_deadline(doc, extraction,
                                    source or {"source_id": "mail:x", "kind": "mail",
                                               "trust_level": "official"}, BASE)

    def test_daily_limit_saved_and_validated(self):
        doc = self.doc()
        out = self.upsert(doc, self.extraction(daily_limit=2,
                                               constraints=["하루 2회 제한", "오전 1차 · 오후 2차"]))
        deadline = schema.find_deadline(doc, out["deadline_id"])
        self.assertEqual(deadline["daily_limit"], 2)
        self.assertEqual(deadline["constraints"], ["하루 2회 제한", "오전 1차 · 오후 2차"])
        self.assertEqual(out["deadline"]["daily_limit"], 2)
        self.assertEqual(len(out["deadline"]["constraints"]), 2)

    def test_daily_limit_out_of_range_is_rejected(self):
        for bad in (0, 11, -1, True, "2", 2.5):
            with self.assertRaises(MagamError) as ctx:
                self.upsert(self.doc(), self.extraction(daily_limit=bad))
            self.assertEqual(ctx.exception.code, "E_PARSE", bad)

    def test_constraints_are_capped_and_trimmed(self):
        doc = self.doc()
        long_text = "가" * 300
        out = self.upsert(doc, self.extraction(
            constraints=[" 1차 11:30 ", "", long_text, "2차 21:00", "넘치는 문장"]))
        deadline = schema.find_deadline(doc, out["deadline_id"])
        self.assertLessEqual(len(deadline["constraints"]), schema.MAX_CONSTRAINTS)
        self.assertEqual(deadline["constraints"][0], "1차 11:30")
        self.assertNotIn("", deadline["constraints"])
        self.assertLessEqual(len(deadline["constraints"][1]), schema.MAX_CONSTRAINT_CHARS)

    def test_constraints_must_be_sentences(self):
        for bad in ("하루 2회", [1, 2]):
            with self.assertRaises(MagamError) as ctx:
                self.upsert(self.doc(), self.extraction(constraints=bad))
            self.assertEqual(ctx.exception.code, "E_PARSE", bad)

    def test_merge_fills_constraints_once(self):
        doc = self.doc()
        first = self.upsert(doc, self.extraction(daily_limit=2, constraints=["하루 2회 제한"]))
        second = core.upsert_deadline(
            doc, self.extraction(daily_limit=2, constraints=["하루 2회 제한", "2차가 마지막"]),
            {"source_id": "mail:y", "kind": "mail", "trust_level": "official"}, BASE + 60_000)
        self.assertEqual(second["action"], "merged")
        deadline = schema.find_deadline(doc, first["deadline_id"])
        self.assertEqual(deadline["constraints"], ["하루 2회 제한", "2차가 마지막"])


class TestNoDuplicateDeadline(DailyLimitCase):
    """F — 재수집해도 같은 공지가 다른 마감으로 또 생기지 않는다."""

    def test_repeated_cycles_keep_two_windows(self):
        tenant = self.tenant()
        for _ in range(2):
            out = tools.dispatch(self.ctx, "run_agent_cycle", {"drafts": 0}, conversation="conv-1")
            self.assertTrue(out.get("ok"), out)
        rows = self.named(tenant.store.load()["deadlines"], KEYWORD)
        self.assertEqual(len(rows), 2, [d["name"] for d in rows])
        self.assertFalse([d for d in rows if "안내" in d["name"]], [d["name"] for d in rows])
        schedule = self.schedule()
        dues = [item["due"] for item in self.named(schedule["items"], KEYWORD)]
        self.assertEqual(sorted(dues), ["2026-12-09T11:30:00+09:00", "2026-12-09T21:00:00+09:00"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
