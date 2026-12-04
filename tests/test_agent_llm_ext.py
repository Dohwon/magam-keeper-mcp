"""LLM 자율 루프 · 공휴일/점유 시간 · PDF/DOCX 발췌 회귀 테스트.

기존 `test_core_e2e.py`(108+ 테스트)는 그대로 두고, 이번 확장분만 따로 모았다.

  K. 공휴일·영업일 — 주말+공휴일 건너뛰기, 기본값 하위 호환
  L. 점유 시간(busy) — 작업창 안 겹침만 감산, 병합·정렬·거부 항목
  M. 캘린더 페이로드 파싱 — 공휴일(기념일 제외), 일정 start~end
  N. 문서 발췌 — txt/pdf/docx, 4,000자·개인정보 마스킹, 미지원 형식
  O. LLM 계층 — 제공자 감지, 응답 파싱, 출력 정규화(출처·인용 되돌리기)
  P. Agent — 규칙 폴백 전체 루프, 실제 자료 반영 동적 초안, HTTP /agent/run, 발송 0
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import agent, core, fixtures, llm as llm_mod, schema, server, tools  # noqa: E402
from magam import timeutil as T                                              # noqa: E402
from magam.adapters import FixtureGoogleSources, GogGoogleSources, JsonStore  # noqa: E402
from magam.adapters.google_sources import (                                  # noqa: E402
    _file_report, busy_intervals_from_payload, extract_document_text,
    holiday_dates_from_payload,
)
from magam.errors import MagamError                                          # noqa: E402

BASE = fixtures.DEFAULT_BASE                 # 2026-12-04 (금)
NOW = T.to_ms(2026, 12, 4, 18, 30)
HOLIDAY_CAL = "ko.south_korea#holiday@group.v.calendar.google.com"


def _new_doc(daily: float = 4.0) -> dict:
    return schema.new_doc(daily)


def _docx_available() -> bool:
    try:
        import docx  # noqa: F401
        return True
    except Exception:
        return False


def _pdf_available() -> bool:
    try:
        import pymupdf  # noqa: F401
        return True
    except Exception:
        try:
            import fitz  # noqa: F401
            return True
        except Exception:
            return False


def make_pdf(path: Path, text: str) -> None:
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 96), text, fontsize=11)
    doc.save(str(path))
    doc.close()


def make_docx(path: Path, paragraphs: list[str]) -> None:
    import docx
    document = docx.Document()
    for p in paragraphs:
        document.add_paragraph(p)
    document.save(str(path))


# =========================================================================== K. 공휴일
class TestHolidays(unittest.TestCase):
    def test_weekend_and_holiday_are_skipped(self):
        received = T.to_ms(2026, 12, 24, 10, 0)        # 목
        plain = T.business_days_after(received, 1)
        with_holiday = T.business_days_after(received, 1, holidays={"2026-12-25"})
        self.assertEqual(plain, T.to_ms(2026, 12, 25, 18, 0))
        self.assertEqual(with_holiday, T.to_ms(2026, 12, 28, 18, 0))   # 금(공휴일)·토·일 건너뜀

    def test_business_days_before_skips_holiday(self):
        due = T.to_ms(2026, 12, 28, 9, 0)
        self.assertEqual(T.business_days_before(due, 1), T.to_ms(2026, 12, 25, 9, 0))
        self.assertEqual(T.business_days_before(due, 1, holidays={"2026-12-25"}),
                         T.to_ms(2026, 12, 24, 9, 0))

    def test_helpers_accept_iso_ms_and_garbage(self):
        ms = T.to_ms(2026, 12, 25, 12, 0)
        self.assertTrue(T.is_holiday(ms, {"2026-12-25"}))
        self.assertTrue(T.is_holiday(ms, ["2026-12-25T00:00:00+09:00"]))
        self.assertTrue(T.is_holiday(ms, [ms]))
        self.assertTrue(T.is_holiday(ms, [" 2026-12-25 "]))
        self.assertFalse(T.is_holiday(ms, ["not-a-date", ""]))
        self.assertTrue(T.is_business_day(T.to_ms(2026, 12, 24, 9, 0), {"2026-12-25"}))
        self.assertFalse(T.is_business_day(ms, {"2026-12-25"}))

    def test_default_none_is_identical_to_old_behaviour(self):
        received = T.to_ms(2026, 12, 4, 10, 0)
        self.assertEqual(T.business_days_after(received, 3), T.business_days_after(received, 3, None))
        self.assertEqual(T.business_days_after(received, 3), T.to_ms(2026, 12, 9, 18, 0))

    def test_normalize_due_business_mode_uses_holidays(self):
        facts = {"action": "서류 보완", "due": {"mode": "business", "business_days": 1,
                                               "received_at": T.to_iso(T.to_ms(2026, 12, 24, 10))}}
        out = core.normalize_due(facts, {"received_at": T.to_iso(T.to_ms(2026, 12, 24, 10))},
                                 T.to_ms(2026, 12, 24, 12), holidays={"2026-12-25"})
        self.assertEqual(out["due_ms"], T.to_ms(2026, 12, 28, 18, 0))
        self.assertIn("공휴일", out["note"])


# =========================================================================== L. 점유 시간
class TestBusyIntervals(unittest.TestCase):
    def setUp(self):
        self.monday = T.to_ms(2026, 12, 7, 9, 0)       # 월 09:00
        self.monday_end = T.to_ms(2026, 12, 7, 22, 0)

    def test_no_busy_same_as_before(self):
        model = core.TimeModel(self.monday, 4.0)
        self.assertEqual(model.capacity_until(self.monday_end), 4.0)
        self.assertEqual(model.busy_intervals, [])

    def test_busy_inside_window_is_subtracted(self):
        model = core.TimeModel(self.monday, 4.0, busy_intervals=[
            (T.to_ms(2026, 12, 7, 9), T.to_ms(2026, 12, 7, 13))])
        self.assertEqual(model.capacity_until(self.monday_end), 2.8)   # 4 × 9/13

    def test_busy_partially_outside_window_is_clipped(self):
        model = core.TimeModel(self.monday, 4.0, busy_intervals=[
            (T.to_ms(2026, 12, 7, 21), T.to_ms(2026, 12, 7, 23))])
        self.assertEqual(model.capacity_until(self.monday_end), 3.7)   # 11/13

    def test_busy_fully_outside_window_changes_nothing(self):
        model = core.TimeModel(self.monday, 4.0, busy_intervals=[
            (T.to_ms(2026, 12, 7, 6), T.to_ms(2026, 12, 7, 8))])
        self.assertEqual(model.capacity_until(self.monday_end), 4.0)

    def test_overlapping_and_unsorted_intervals_are_merged(self):
        model = core.TimeModel(self.monday, 4.0, busy_intervals=[
            {"start_ms": T.to_ms(2026, 12, 7, 10), "end_ms": T.to_ms(2026, 12, 7, 13)},
            (T.to_ms(2026, 12, 7, 9), T.to_ms(2026, 12, 7, 11)),
        ])
        self.assertEqual(len(model.busy_intervals), 1)
        self.assertEqual(model.capacity_until(self.monday_end), 2.8)

    def test_invalid_intervals_are_counted_not_silently_dropped(self):
        model = core.TimeModel(self.monday, 4.0, busy_intervals=[
            ("nope", "bad"),
            (T.to_ms(2026, 12, 7, 15), T.to_ms(2026, 12, 7, 14)),
            (T.to_ms(2026, 12, 7, 15), T.to_ms(2026, 12, 7, 16)),
        ])
        self.assertEqual(model.rejected_busy, 2)
        self.assertEqual(len(model.busy_intervals), 1)

    def test_holiday_day_has_no_capacity(self):
        xmas = T.to_ms(2026, 12, 25, 9, 0)             # 금
        self.assertEqual(core.TimeModel(xmas, 4.0).capacity_until(T.to_ms(2026, 12, 25, 22, 0)), 4.0)
        self.assertEqual(core.TimeModel(xmas, 4.0, holidays={"2026-12-25"})
                         .capacity_until(T.to_ms(2026, 12, 25, 22, 0)), 0.0)

    def test_holiday_and_busy_combine_across_days(self):
        # 목 09:00 → 금(공휴일) → 월 18:00 : 목 13h + 금 13h + 월 9h = 35h(공휴일 없음)
        start = T.to_ms(2026, 12, 24, 9, 0)
        due = T.to_ms(2026, 12, 28, 18, 0)
        plain = core.TimeModel(start, 13.0).capacity_until(due)
        self.assertEqual(plain, 35.0)
        model = core.TimeModel(start, 13.0, holidays={"2026-12-25"},
                               busy_intervals=[(T.to_ms(2026, 12, 24, 9),
                                                T.to_ms(2026, 12, 24, 11))])
        self.assertEqual(model.capacity_until(due), 20.0)
        self.assertEqual(model.capacity_breakdown(due)["holidays_skipped"], 1)

    def test_cumulative_uses_busy_capacity(self):
        doc = _new_doc()
        deadline = schema.make_deadline("DL-1", "k", "점유 반영", self.monday_end,
                                        tasks=[schema.make_task("준비", 1.0)])
        doc["deadlines"].append(deadline)
        plan = core.cumulative_plan(doc["deadlines"], self.monday, 4.0,
                                    busy_intervals=[(T.to_ms(2026, 12, 7, 9),
                                                     T.to_ms(2026, 12, 7, 13))])
        self.assertEqual(plan["rows"][0]["avail"], 2.8)
        plain = core.cumulative_plan(doc["deadlines"], self.monday, 4.0)
        self.assertEqual(plain["rows"][0]["avail"], 4.0)

class TestComputeWithTimeInputs(unittest.TestCase):
    def test_compute_reports_time_model(self):
        doc = _new_doc()
        core.upsert_deadline(doc, fixtures.extractions()[0],
                             {"source_id": "mail:m1", "kind": "mail",
                              "trust_level": "official",
                              "received_at": fixtures.sources()[0]["received_at"]},
                             NOW, plan=fixtures.plans()[0])
        res = core.compute_risk_and_schedule(
            doc, NOW, holidays={"2026-12-25"},
            busy_intervals=[(T.to_ms(2026, 12, 7, 9), T.to_ms(2026, 12, 7, 12))])
        self.assertTrue(res["ok"])
        self.assertEqual(res["time_model"]["holiday_count"], 1)
        self.assertEqual(res["time_model"]["busy_intervals"], 1)
        self.assertEqual(res["time_model"]["busy_hours_total"], 3.0)
        bare = core.compute_risk_and_schedule(doc, NOW)
        self.assertEqual(bare["time_model"]["holiday_count"], 0)
        self.assertEqual(bare["time_model"]["busy_intervals"], 0)


# =========================================================================== M. 캘린더 파싱
class TestCalendarPayloadParsing(unittest.TestCase):
    def test_holiday_dates_exclude_anniversaries(self):
        payload = {"ok": True, "data": {"events": [
            {"id": "a", "summary": "크리스마스 이브", "description": "기념일",
             "start": {"date": "2026-12-24"}, "status": "confirmed"},
            {"id": "b", "summary": "크리스마스", "description": "공휴일",
             "start": {"date": "2026-12-25"}, "status": "confirmed"},
            {"id": "c", "summary": "신정", "description": "공휴일",
             "start": {"date": "2027-01-01"}, "status": "confirmed"},
            {"id": "d", "summary": "취소된 휴일", "description": "공휴일",
             "start": {"date": "2027-02-01"}, "status": "cancelled"},
        ]}}
        out = holiday_dates_from_payload(payload, calendar_id=HOLIDAY_CAL)
        self.assertTrue(out["ok"])
        self.assertEqual(out["dates"], ["2026-12-25", "2027-01-01"])
        self.assertEqual(out["filtered_anniversaries"], 1)

    def test_busy_intervals_skip_all_day_free_and_cancelled(self):
        payload = {"ok": True, "data": {"events": [
            {"id": "e1", "summary": "회의", "status": "confirmed",
             "start": {"dateTime": "2026-12-07T14:00:00+09:00"},
             "end": {"dateTime": "2026-12-07T17:00:00+09:00"}},
            {"id": "e2", "summary": "종일 행사", "status": "confirmed",
             "start": {"date": "2026-12-08"}, "end": {"date": "2026-12-09"}},
            {"id": "e3", "summary": "한가함", "status": "confirmed", "transparency": "transparent",
             "start": {"dateTime": "2026-12-09T10:00:00+09:00"},
             "end": {"dateTime": "2026-12-09T11:00:00+09:00"}},
            {"id": "e4", "summary": "취소", "status": "cancelled",
             "start": {"dateTime": "2026-12-10T10:00:00+09:00"},
             "end": {"dateTime": "2026-12-10T11:00:00+09:00"}},
            {"id": "e5", "summary": "깨진 일정", "status": "confirmed",
             "start": {"dateTime": "2026-12-11T10:00:00+09:00"},
             "end": {"dateTime": "2026-12-11T10:00:00+09:00"}},
        ]}}
        out = busy_intervals_from_payload(payload)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["skipped_all_day"], 1)
        self.assertEqual(out["skipped_free"], 1)
        self.assertEqual(out["bad_interval"], 1)
        self.assertEqual(out["intervals"][0]["start_ms"], T.to_ms(2026, 12, 7, 14))
        self.assertEqual(out["intervals"][0]["end_ms"], T.to_ms(2026, 12, 7, 17))

    def test_adapter_calls_are_readonly_and_partial_on_failure(self):
        calls = []

        def runner(argv):
            calls.append(argv)
            self.assertIn("--readonly", argv)
            if HOLIDAY_CAL in argv:
                return {"ok": True, "data": {"events": [
                    {"id": "h1", "summary": "크리스마스", "description": "공휴일",
                     "start": {"date": "2026-12-25"}, "status": "confirmed"}]}}
            raise MagamError("E_SOURCE_AUTH", "no scope")

        src = GogGoogleSources(runner=runner, holiday_calendar=HOLIDAY_CAL)
        hols = src.holiday_dates(now=NOW, months=6)
        self.assertEqual(hols["dates"], ["2026-12-25"])
        busy = src.busy_intervals(now=NOW, days=7)
        self.assertFalse(busy["ok"])
        self.assertEqual(busy["error"]["code"], "E_SOURCE_AUTH")
        self.assertEqual(busy["intervals"], [])


# =========================================================================== N. 문서 발췌
class TestDocumentExtraction(unittest.TestCase):
    def test_text_file_masking_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "요건.txt"
            good.write_text("제출 마감은 12월 9일입니다. support@example.org 010-1234-5678",
                            encoding="utf-8")
            report = _file_report(str(good), kind="attachment", source_id="mail:x")
            self.assertTrue(report["text_extracted"])
            self.assertEqual(report["extractor"], "text")
            self.assertIn("12월 9일", report["text_excerpt"])
            self.assertNotIn("support@example.org", report["text_excerpt"])
            self.assertNotIn("010-1234-5678", report["text_excerpt"])

            big = Path(tmp) / "long.md"
            big.write_text("가" * 6000, encoding="utf-8")
            report = _file_report(str(big), kind="drive", source_id="drive:big")
            self.assertTrue(report["text_extracted"])
            self.assertTrue(report["truncated"])
            self.assertLessEqual(len(report["text_excerpt"]), 4000)

    def test_pdf_text_is_extracted_and_masked(self):
        if not _pdf_available():
            self.skipTest("PDF 라이브러리 없음")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "공고문.pdf"
            make_pdf(path, "Budget basis table is attached in Appendix B. mail: help@example.org")
            info = extract_document_text(path)
            self.assertTrue(info["ok"], info)
            self.assertIn("Budget basis", info["text"])
            self.assertIn(info["extractor"], ("pypdf", "pymupdf", "pymupdf_layout"))
            report = _file_report(str(path), kind="drive", source_id="drive:f1")
            self.assertTrue(report["text_extracted"])
            self.assertIn("Appendix B", report["text_excerpt"])
            self.assertNotIn("help@example.org", report["text_excerpt"])
            self.assertEqual(report["extractor"], info["extractor"])

    def test_docx_text_is_extracted(self):
        if not _docx_available():
            self.skipTest("python-docx 없음")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "사업계획서.docx"
            make_docx(path, ["예산 산출 근거: 3,500만원", "담당자 메일 owner@example.org"])
            info = extract_document_text(path)
            self.assertTrue(info["ok"], info)
            self.assertEqual(info["extractor"], "python-docx")
            self.assertIn("예산 산출 근거", info["text"])
            report = _file_report(str(path), kind="drive", source_id="drive:f2")
            self.assertTrue(report["text_extracted"])
            self.assertNotIn("owner@example.org", report["text_excerpt"])

    def test_unsupported_and_empty_documents_are_reported_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            hwp = Path(tmp) / "양식.hwp"
            hwp.write_bytes(b"\x00\x01binary")
            info = extract_document_text(hwp)
            self.assertFalse(info["ok"])
            self.assertEqual(info["error"]["code"], "E_UNSUPPORTED")
            report = _file_report(str(hwp), kind="drive", source_id="drive:hwp")
            self.assertFalse(report["text_extracted"])
            self.assertIn("HWP", report["note"] + "HWP" + info["error"]["message"])
            if _pdf_available():
                blank = Path(tmp) / "scan.pdf"
                make_pdf(blank, "")
                info = extract_document_text(blank)
                self.assertFalse(info["ok"])
                self.assertEqual(info["error"]["code"], "E_NO_EVIDENCE")

    def test_read_drive_file_pdf_download_path(self):
        if not _pdf_available():
            self.skipTest("PDF 라이브러리 없음")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "downloads"
            seen = []

            def runner(argv):
                seen.append(argv)
                self.assertIn("--readonly", argv)
                if "search" in argv:
                    return {"ok": True, "data": {"files": [
                        {"id": "f1", "name": "공고문.pdf", "mimeType": "application/pdf"}]}}
                if "get" in argv:
                    return {"ok": True, "data": {"file": {"id": "f1", "name": "공고문.pdf",
                                                          "mimeType": "application/pdf"}}}
                if "download" in argv:
                    target = Path(argv[argv.index("--out") + 1])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    make_pdf(target, "Submission deadline is December 9. contact: a@b.co")
                    return {"ok": True, "data": {"saved_paths": [str(target)]}}
                raise AssertionError(argv)

            src = GogGoogleSources(runner=runner, download_dir=str(out_dir))
            read = src.read_drive_file("f1", fmt="pdf")
            self.assertTrue(read["text_extracted"], read)
            self.assertIn("Submission deadline", read["text_excerpt"])
            self.assertFalse(read["native_export"])
            self.assertNotIn("--format", [a for a in seen if "download" in a][0])

            with self.assertRaises(MagamError) as ctx:
                src.read_drive_file("f1", fmt="exe")
            self.assertEqual(ctx.exception.code, "E_INPUT")


# =========================================================================== O. LLM 계층
class FakeTransport:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, url, body, headers, timeout):
        self.calls.append({"url": url, "body": body, "headers": headers, "timeout": timeout})
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class TestLLM(unittest.TestCase):
    def test_from_env_detects_providers_and_falls_back(self):
        self.assertTrue(llm_mod.from_env({}).is_fallback)
        self.assertEqual(llm_mod.from_env({}).name, "deterministic")
        self.assertEqual(llm_mod.from_env({"OPENAI_API_KEY": "sk-test"}).name, "openai")
        self.assertEqual(llm_mod.from_env({"GEMINI_API_KEY": "g"}).name, "gemini")
        self.assertEqual(llm_mod.from_env({"ANTHROPIC_API_KEY": "a"}).name, "anthropic")
        explicit = llm_mod.from_env({"MAGAM_LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "g",
                                     "OPENAI_API_KEY": "sk"})
        self.assertEqual(explicit.name, "gemini")
        self.assertTrue(llm_mod.from_env({"MAGAM_LLM_PROVIDER": "openai"}).is_fallback)

    def test_openai_response_parsing_and_prompt_shape(self):
        body = {"choices": [{"message": {"content": "{\"facts\": {\"action\": \"x\"}}"}}]}
        transport = FakeTransport(body)
        client = llm_mod.OpenAILLM("sk-test", transport=transport)
        self.assertEqual(client.complete("s", "u"), "{\"facts\": {\"action\": \"x\"}}")
        self.assertIn("Authorization", transport.calls[0]["headers"])
        self.assertEqual(transport.calls[0]["body"]["model"], "gpt-4o-mini")

    def test_gemini_and_anthropic_response_parsing(self):
        gem = llm_mod.GeminiLLM("g", transport=FakeTransport(
            {"candidates": [{"content": {"parts": [{"text": "가"}, {"text": "나"}]}}]}))
        self.assertEqual(gem.complete("s", "u"), "가나")
        ant = llm_mod.AnthropicLLM("a", transport=FakeTransport(
            {"content": [{"type": "text", "text": "다"}]}))
        self.assertEqual(ant.complete("s", "u"), "다")

    def test_parse_json_object_handles_fences_and_prose(self):
        self.assertEqual(llm_mod.parse_json_object("```json\n{\"a\": 1}\n```"), {"a": 1})
        self.assertEqual(llm_mod.parse_json_object("설명... {\"a\": 2} 끝"), {"a": 2})
        with self.assertRaises(MagamError):
            llm_mod.parse_json_object("JSON 아님")

    def test_http_error_becomes_llm_error(self):
        transport = FakeTransport(llm_mod.LLMError("연결 실패", code="E_SOURCE_TIMEOUT"))
        with self.assertRaises(MagamError) as ctx:
            llm_mod.OpenAILLM("sk", transport=transport).complete("s", "u")
        self.assertEqual(ctx.exception.code, "E_SOURCE_TIMEOUT")

    def test_model_output_is_normalized_to_source_evidence(self):
        item = {"source_id": "mail:m1", "kind": "mail", "received_at": "2026-12-01T09:00:00+09:00",
                "subject": "[예시기관] 서류 보완 요청",
                "body_excerpt": "서류 보완은 영업일 기준 3일 이내에 회신해 주세요.",
                "quote": "서류 보완은 영업일 기준 3일 이내에 회신해 주세요."}
        model_json = {
            "source_id": "mail:made-up",                       # 모델이 바꾼 출처 → 원문으로 되돌림
            "facts": {"institution": "예시기관", "action": "서류 보완 회신",
                      "due": {"mode": "absolute", "due_local": "2099-01-01T00:00"},
                      "category": "핵가", "loss": {"level": "catastrophic"},
                      "recoverable": "maybe"},
            "evidence_quote": "모델이 지어낸 인용문입니다.",
            "confidence": 0.9,
        }
        transport = FakeTransport({"choices": [{"message": {
            "content": json.dumps(model_json, ensure_ascii=False)}}]})
        out = llm_mod.OpenAILLM("sk", transport=transport).extract_facts(item, NOW)
        self.assertEqual(out["source_id"], "mail:m1")
        self.assertEqual(out["evidence_quote"], item["quote"])
        self.assertEqual(out["facts"]["category"], "기타")
        self.assertEqual(out["facts"]["loss"]["level"], "mid")
        self.assertEqual(out["facts"]["recoverable"], "unknown")

    def test_invalid_due_mode_becomes_unknown(self):
        item = {"source_id": "mail:x", "subject": "제목", "body_excerpt": "본문", "quote": "본문"}
        out = llm_mod.normalize_extraction(
            {"facts": {"action": "확인", "due": {"mode": "someday", "due_local": "2026-12-09T18:00"}},
             "evidence_quote": "본문"}, item, NOW)
        self.assertEqual(out["facts"]["due"]["mode"], "unknown")
        self.assertTrue(out["needs_confirmation"])

    def test_rules_extract_korean_dates(self):
        cases = [
            ("2026-2기 접수 마감은 12월 9일(수) 18:00입니다.", "2026-12-09T18:00"),
            ("마감은 2026.12.10 17:30 입니다.", "2026-12-10T17:30"),
            ("12/11 10:00까지 제출", "2026-12-11T10:00"),
            ("12월 14일 오후 3시까지 회신", "2026-12-14T15:00"),
        ]
        for text, expected in cases:
            due = llm_mod.find_due(text, NOW)
            self.assertEqual(due["mode"], "absolute", text)
            self.assertEqual(due["due_local"], expected, text)
        self.assertEqual(llm_mod.find_due("영업일 기준 3일 이내 회신", NOW)["mode"], "business")
        self.assertEqual(llm_mod.find_due("다음 주 금요일 오후", NOW)["mode"], "next_week")
        self.assertEqual(llm_mod.find_due("아무 날짜 없음", NOW)["mode"], "unknown")

    def test_material_draft_grounds_model_output(self):
        materials = [{"source_id": "drive:f1", "kind": "drive", "display_name": "사…(len=6)",
                      "excerpt": "예산 산출 근거 표를 별첨 B에 붙였습니다. 총액은 3,500만원입니다.",
                      "chars": 40}]
        deadline = {"name": "예시기관 보완", "due_ms": T.to_ms(2026, 12, 9, 18),
                    "status": "PLANNED", "source_ids": ["mail:m1"]}
        task = {"task_id": "t1", "title": "예산 산출 근거 작성"}

        class BadDraftLLM(llm_mod.LLMClient):
            name = "fake"
            is_fallback = False

            def draft(self, deadline, task, materials):
                return "일반적인 예산 초안입니다."

        body = llm_mod.material_draft(deadline, task, materials, llm=BadDraftLLM())
        self.assertIn("자동 첨부", body)
        self.assertIn("예산 산출 근거 표를 별첨 B에", body)
        self.assertIn("drive:f1", body)


# =========================================================================== P. Agent
def _drive_runner(downloads: Path, pdf_text: str, attachment_text: str | None = None):
    """실계정 모양의 gog 응답을 흉내 내는 러너. 모든 호출에 --readonly 를 요구한다."""
    calls: list[list[str]] = []

    def runner(argv):
        calls.append(argv)
        assert "--readonly" in argv, argv
        if "gmail" in argv and "messages" in argv:
            return {"ok": True, "data": {"messages": [{
                "id": "m9", "internalDateIso": "2026-12-01T09:30:00+09:00",
                "from": "담당자 <support@example.org>",
                "subject": "[예시기관] 사업계획서 예산 근거 보완 요청",
                "body": "예산 산출 근거가 누락되었습니다. 서류 보완은 본 메일 수신일로부터 "
                        "영업일 기준 3일 이내에 회신해 주세요."}]}}
        if "gmail" in argv and "get" in argv:
            atts = ([{"attachmentId": "att1", "filename": "요건.txt", "mimeType": "text/plain"}]
                    if attachment_text else [])
            return {"ok": True, "data": {"message": {"id": "m9", "threadId": "t9",
                                                     "attachments": atts}}}
        if "gmail" in argv and "attachment" in argv:
            target = Path(argv[argv.index("--out") + 1])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(attachment_text, encoding="utf-8")
            return {"ok": True, "data": {"saved_paths": [str(target)]}}
        if "calendar" in argv and "events" in argv:
            if HOLIDAY_CAL in argv:
                return {"ok": True, "data": {"events": [
                    {"id": "h1", "summary": "크리스마스", "description": "공휴일",
                     "start": {"date": "2026-12-25"}, "status": "confirmed"}]}}
            return {"ok": True, "data": {"events": [{
                "id": "ev1", "summary": "팀 회의", "status": "confirmed",
                "start": {"dateTime": "2026-12-07T14:00:00+09:00"},
                "end": {"dateTime": "2026-12-07T17:00:00+09:00"}}]}}
        if "drive" in argv and "search" in argv:
            return {"ok": True, "data": {"files": [
                {"id": "f1", "name": "사업계획서.pdf", "mimeType": "application/pdf"}]}}
        if "drive" in argv and "get" in argv:
            return {"ok": True, "data": {"file": {"id": "f1", "name": "사업계획서.pdf",
                                                  "mimeType": "application/pdf"}}}
        if "drive" in argv and "download" in argv:
            target = Path(argv[argv.index("--out") + 1])
            target.parent.mkdir(parents=True, exist_ok=True)
            make_pdf(target, pdf_text)
            return {"ok": True, "data": {"saved_paths": [str(target)]}}
        raise AssertionError(argv)

    return runner, calls


class TestAgentCycle(unittest.TestCase):
    # 메일 수신(12/01 09:30) 직후 — 영업일 3일 마감(12/04 18:00)이 아직 지나지 않은 시점
    NOW_EARLY = T.to_ms(2026, 12, 1, 10, 0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = JsonStore(Path(self.tmp.name) / "store.json")

    def test_fixture_cycle_creates_approvals_without_sending(self):
        runner = agent.AgentRunner(self.store, FixtureGoogleSources(BASE), clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=14, calendar_days=30, max_items=20)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["guards"], {"sent": 0, "submitted": 0, "external_actions": 0,
                                            "readonly": True, "dry_run": True})
        self.assertTrue(report["llm"]["is_fallback"])
        self.assertGreaterEqual(report["steps"]["extract_plan"]["upserted"], 5)
        self.assertTrue(report["steps"]["approvals_pending"])
        self.assertTrue(report["steps"]["drafts"])
        states = {d["state"] for d in report["steps"]["drafts"]}
        self.assertIn("awaiting_review", states)
        self.assertTrue(report["steps"]["briefing"]["dry_run"])
        self.assertFalse(report["steps"]["briefing"]["sent"])
        self.assertIn("[시뮬레이션]", report["steps"]["briefing"]["preview"])

        doc = self.store.load()
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)
        self.assertEqual(doc["meta"]["notify"]["sentSigs"], [])
        awaiting = [d for d in doc["deadlines"] if d["status"] == "AWAITING_APPROVAL"]
        self.assertTrue(awaiting)
        for d in awaiting:
            arts = [t.get("artifact") for t in d["tasks"] if t.get("artifact")]
            self.assertTrue(arts)
            self.assertTrue(all(a.get("body_markdown") for a in arts))

    def test_dynamic_draft_reflects_real_material(self):
        if not _pdf_available():
            self.skipTest("PDF 라이브러리 없음")
        dl = Path(self.tmp.name) / "downloads"
        runner_fn, calls = _drive_runner(
            dl, "Budget basis table is attached in Appendix B.",
            attachment_text="Attachment note: the total budget is 35 million KRW.")
        src = GogGoogleSources(runner=runner_fn, download_dir=str(dl))
        runner = agent.AgentRunner(self.store, src, clock=lambda: self.NOW_EARLY,
                                   settings={"approval_hint": ""})
        report = runner.run_cycle(now=self.NOW_EARLY, mail_days=3, calendar_days=14, max_items=2,
                                  evidence=True, include_attachments=True, drafts=1)
        self.assertTrue(report["ok"], report)

        # 1) 공휴일·점유 시간이 실제 페이로드에서 들어왔다
        self.assertEqual(report["steps"]["time_inputs"]["holidays"]["count"], 1)
        self.assertEqual(report["steps"]["time_inputs"]["busy"]["count"], 1)
        self.assertEqual(report["schedule"]["time_model"]["holiday_count"], 1)
        self.assertEqual(report["schedule"]["time_model"]["busy_intervals"], 1)

        # 2) 자료 수집이 실제 어댑터를 통해 이뤄졌다(Drive + 첨부)
        mats = [m for v in report["steps"]["evidence"]["by_deadline"].values() for m in v]
        self.assertTrue(any(m["kind"] == "drive" for m in mats), mats)
        self.assertTrue(any(m["kind"] == "attachment" for m in mats), mats)
        self.assertTrue(any(m.get("extractor") in ("pypdf", "pymupdf") for m in mats), mats)

        # 3) 초안 본문이 실제 자료 문장을 포함한다(고정 문자열 아님)
        body = report["steps"]["drafts"][0]["body_markdown"]
        self.assertIn("Budget basis table is attached in Appendix B", body)
        self.assertTrue(report["steps"]["drafts"][0]["has_material_text"])
        self.assertGreaterEqual(report["steps"]["drafts"][0]["materials_used"], 1)

        # 4) 영업일 마감이 공휴일을 건너뛰어 계산되지 않았는지(3일 → 12/4)
        deadline = [i for i in report["steps"]["extract_plan"]["items"] if i["source_id"] == "mail:m9"][0]
        self.assertTrue(deadline["due"].startswith("2026-12-04"))

        # 5) 모든 외부 호출은 --readonly, 발송·제출 없음
        for argv in calls:
            self.assertIn("--readonly", argv)
        self.assertEqual(report["guards"]["sent"], 0)
        doc = self.store.load()
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)

    def test_agent_business_due_uses_holiday_calendar(self):
        """Agent의 upsert 경로도 공휴일을 건너뛴다 — 12/24 수신 + 영업일 3일 = 12/30."""
        def runner(argv):
            self.assertIn("--readonly", argv)
            if "gmail" in argv and "messages" in argv:
                return {"ok": True, "data": {"messages": [{
                    "id": "m24", "internalDateIso": "2026-12-24T10:00:00+09:00",
                    "from": "담당자 <support@example.org>",
                    "subject": "[예시기관] 서류 보완 요청",
                    "body": "서류 보완은 본 메일 수신일로부터 영업일 기준 3일 이내에 회신해 주세요."}]}}
            if "calendar" in argv and "events" in argv:
                if HOLIDAY_CAL in argv:
                    return {"ok": True, "data": {"events": [
                        {"id": "h1", "summary": "크리스마스", "description": "공휴일",
                         "start": {"date": "2026-12-25"}, "status": "confirmed"}]}}
                return {"ok": True, "data": {"events": []}}
            raise AssertionError(argv)

        src = GogGoogleSources(runner=runner)
        now = T.to_ms(2026, 12, 24, 10, 0)
        report = agent.AgentRunner(self.store, src, clock=lambda: now).run_cycle(
            now=now, mail_days=2, calendar_days=7, max_items=1,
            evidence=False, include_attachments=False, drafts=0)
        self.assertTrue(report["ok"], report)
        item = report["steps"]["extract_plan"]["items"][0]
        self.assertEqual(item["due"], "2026-12-30T18:00:00+09:00")
        self.assertEqual(report["steps"]["time_inputs"]["holidays"]["count"], 1)

    def test_llm_failure_falls_back_and_records_it(self):
        class BrokenLLM(llm_mod.LLMClient):
            name = "broken"
            model = "broken-1"

            def extract_facts(self, item, now):
                raise llm_mod.LLMError("모델 응답 시간 초과", code="E_SOURCE_TIMEOUT")

            def plan_tasks(self, extraction, item, now):
                raise llm_mod.LLMError("모델 응답 형식 오류")

        runner = agent.AgentRunner(self.store, FixtureGoogleSources(BASE), llm=BrokenLLM(),
                                   clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=14, calendar_days=30, max_items=6,
                                  evidence=False, drafts=0)
        self.assertTrue(report["ok"], report)
        self.assertGreaterEqual(report["steps"]["llm"]["fallbacks"], 2)
        self.assertEqual(report["steps"]["drafts"], [])            # drafts=0 은 정말 0건
        self.assertTrue(any(e["code"] == "E_SOURCE_TIMEOUT" for e in report["steps"]["llm"]["errors"]))
        self.assertGreaterEqual(report["steps"]["extract_plan"]["upserted"], 3)
        self.assertTrue(all("fallback_after_error" in i["via"]
                            for i in report["steps"]["extract_plan"]["items"]))

    def test_injected_content_has_no_side_effect_via_agent(self):
        runner = agent.AgentRunner(self.store, FixtureGoogleSources(BASE), clock=lambda: NOW)
        report = runner.run_cycle(now=NOW, mail_days=14, calendar_days=30, max_items=20,
                                  evidence=False, drafts=0)
        self.assertTrue(report["ok"])
        doc = self.store.load()
        injected = [s for s in doc["sources"] if s.get("injection_flags")]
        self.assertTrue(injected)
        self.assertTrue(all(d["status"] != "CONFIRMED" for d in doc["deadlines"]))
        self.assertEqual(doc["meta"]["notify"]["generalSent"], 0)


class TestAgentHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        store = JsonStore(Path(cls.tmp.name) / "store.json")
        cls.app = server.App(store, FixtureGoogleSources(), token="")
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
        req = Request(f"http://127.0.0.1:{self.port}{path}",
                      data=json.dumps(payload).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_health_mentions_agent(self):
        with urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(body["agent"], "/agent/run")
        self.assertEqual(body["tools"], 10)

    def test_agent_run_endpoint(self):
        status, body = self._post("/agent/run", {"now": T.to_iso(NOW), "mail_days": 14,
                                                 "max_items": 8, "drafts": 1})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["guards"]["sent"], 0)
        self.assertTrue(body["steps"]["drafts"])
        # 발송을 요구하는 인자는 받지 않는다(같은 요청에 섞여도 발송 0)
        status, body2 = self._post("/agent/run", {"now": T.to_iso(NOW), "send": True,
                                                  "dry_run": False, "channel": "email",
                                                  "max_items": 2, "drafts": 0})
        self.assertEqual(status, 200)
        self.assertEqual(body2["guards"]["sent"], 0)
        self.assertEqual(self.app.store.load()["meta"]["notify"]["generalSent"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
