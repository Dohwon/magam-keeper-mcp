"""LLM 자율 Agent — 수집 → 추출 → 계획 → 저장 → 위험·일정 → 근거 수집 → 동적 초안 → 승인 대기.

한 바퀴(`run_cycle`)가 하는 일
  1) `collect_sources`로 메일·캘린더를 읽고(읽기 전용) 본문 대신 인용·발췌만 받는다.
  2) 항목별로 Step 1(사실) → Step 2(계획)를 LLM에 물어 `upsert_deadline(extraction, plan)`으로 저장한다.
     키가 없거나 호출이 실패하면 규칙 기반 폴백으로 내려가고, 그 사실을 보고에 남긴다.
  3) `compute_risk_and_schedule`로 점수·누적을 계산한다(공휴일·일정 점유 시간 반영).
  4) 계획이 추론한 검색어로 `search_drive_files` → `read_drive_file`(PDF·DOCX 발췌 포함)을 호출하고,
     메일이면 `fetch_mail_attachment`로 텍스트 읽을 수 있는 첨부 1건까지 확인해 **실제 자료**를 모은다.
  5) 모은 자료의 핵심 문장을 반영한 **동적 초안**을 만들어 `execute_delegated_task(run)`으로
     '승인 대기' 상태로 올린다. 발송·제출·결제는 어느 단계에서도 하지 않는다.
  6) 브리핑 계획과 미리보기(문구)를 만들어 돌려준다 — 실제 발송은 사용자의 승인 뒤 별도 도구로만.

안전 경계
  - 이 모듈은 `send_briefing(dry_run=false)`·`confirm_submission`을 호출하지 않는다.
  - 수집 어댑터는 `gog --readonly`만 쓴다(어댑터가 인자를 강제).
  - 보고에는 개인정보·파일명 원문을 남기지 않는다(마스킹).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from . import core, llm as llm_mod, schema, tools
from . import collect as collect_mod
from . import timeutil as T
from .errors import E_APPROVAL_REQUIRED, E_DUPLICATE, E_STATE, MagamError

AGENT_VERSION = "magam-agent/1"
_READABLE_EXT = (".txt", ".md", ".csv", ".json", ".pdf", ".docx")
_TEXT_MIMES = ("text/", "application/json", "application/pdf",
               "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
_NATIVE_DOC = "application/vnd.google-apps.document"


# =========================================================================== 마스킹 헬퍼
def mask_name(name: str) -> str:
    """파일명·제목을 앞 2자 + 확장자만 남겨 마스킹한다(보고·초안용)."""
    name = (name or "").strip()
    if not name:
        return "(이름 없음)"
    p = Path(name)
    ext = p.suffix
    stem = p.stem or name
    keep = stem[:2]
    return f"{keep}…{ext}(len={len(name)})" if ext else f"{keep}…(len={len(name)})"


def mask_label(text: str, keep: int = 1) -> str:
    text = (text or "").strip()
    return f"{text[:keep]}…(len={len(text)})" if text else ""


def _fmt_for(file_row: dict) -> str:
    name = (file_row.get("name") or "").lower()
    mime = (file_row.get("mime_type") or "")
    if mime.startswith("application/vnd.google-apps."):
        return "pdf" if mime == "application/vnd.google-apps.presentation" else "txt"
    for ext, fmt in ((".pdf", "pdf"), (".docx", "docx"), (".md", "md"), (".csv", "csv")):
        if name.endswith(ext):
            return fmt
    return "txt"


def _readable(file_row: dict) -> bool:
    name = (file_row.get("name") or "").lower()
    mime = (file_row.get("mime_type") or "")
    if mime == _NATIVE_DOC or mime.startswith("application/vnd.google-apps."):
        return mime in (_NATIVE_DOC, "application/vnd.google-apps.presentation")
    if any(name.endswith(ext) for ext in _READABLE_EXT):
        return True
    return any(mime.startswith(m) for m in _TEXT_MIMES)


def fingerprint(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


# =========================================================================== 자료 → 초안
def materials_from_store(doc: dict, deadline: dict, limit: int = 3) -> list[dict]:
    """저장된 수집 원문(마스킹 발췌)을 초안 생성기의 자료 모양으로 바꾼다.

    외부 호출 없이 문서만 읽으므로 MCP `execute_delegated_task(run)`도 같은
    동적 초안(material_draft)을 쓸 수 있다.
    """
    by_id = {s.get("source_id"): s for s in doc.get("sources", [])}
    out: list[dict] = []
    for sid in deadline.get("source_ids") or []:
        record = by_id.get(sid)
        if not record:
            continue
        raw = (record.get("raw_text") or "").strip()
        if not raw:
            continue
        out.append({"source_id": sid, "kind": record.get("kind") or "source",
                    "display_name": mask_name(record.get("subject") or ""),
                    "chars": len(raw), "excerpt": raw, "extractor": "stored_excerpt",
                    "truncated": False, "trust_level": record.get("trust_level")})
        if len(out) >= limit:
            break
    return out


def build_material_artifact(deadline: dict, task: dict, materials: list[dict],
                            llm=None) -> dict:
    """실제 자료를 반영한 초안 1건 — 생성 방식·자료 부족·인용/수치 검증을 함께 남긴다."""
    result = llm_mod.material_draft_ex(deadline, task, materials, llm=llm)
    points = result.get("points") or []
    return {
        "task_id": task.get("task_id"),
        "kind": task.get("artifact_kind") or "generic",
        "title": f"{task.get('title')} 초안",
        "body_markdown": result["body"],
        "assumptions": ["숫자·금액·일정은 수집 자료에 있는 값만 옮겼습니다."],
        "verify_points": ["자료 최신본 여부", "자료에 없는 값(금액·담당자·형식)"],
        "source_refs": list(dict.fromkeys([p["source_id"] for p in points]
                                          + (deadline.get("source_ids") or [])))[:6],
        "generated_at": None,
        "approved": False,
        "grounded_points": len(points),
        "materials_used": len(materials),
        "generation_mode": result.get("generation_mode"),
        "insufficient_materials": bool(result.get("insufficient_materials")),
        "quote_verified": bool(result.get("quote_verified")),
        "unverified_quotes": result.get("unverified_quotes") or [],
        # 수치·날짜까지 자료와 대조했는지(P1-3) — 문장 인용 확인과 구분해 기록한다.
        "facts_verified": bool(result.get("facts_verified")),
        "unverified_facts": result.get("unverified_facts") or [],
        "verification": result.get("verification") or "",
        "material_based": bool(materials),
        "draft_status": result.get("draft_status") or ("material" if materials else "insufficient"),
    }


def gather_external_materials(ctx: tools.ToolContext, deadline: dict, keywords=None,
                              include_attachments: bool = True, search_limit: int = 2,
                              failures: list | None = None) -> list[dict]:
    """MCP 개별 run에서도 Drive·첨부 발췌를 읽어 자료로 쓴다(P1-2, 읽기 전용).

    AgentRunner와 같은 수집기를 쓰므로 자료 범위 차이가 줄어든다. 외부 호출이 발생하므로
    `execute_delegated_task(evidence=true)`일 때만 호출한다.
    """
    runner = AgentRunner(ctx.store, ctx.sources, llm=ctx.settings.get("llm"),
                         settings=ctx.settings, clock=ctx.clock,
                         search_limit=search_limit)
    materials: list[dict] = []
    failures = failures if failures is not None else []
    queries = [k for k in (keywords or []) if k] or [deadline.get("name") or ""]
    seen_ids = {s.get("source_id") for s in (ctx.load().get("sources") or [])}
    runner._gather_drive(queries, materials, failures, seen_ids, [3])
    if include_attachments:
        for sid in (deadline.get("source_ids") or [])[:2]:
            runner._gather_attachment(sid, materials, failures, [1])
    return materials


def material_builder(ctx: tools.ToolContext, doc: dict | None = None,
                     deadline_id: str | None = None, gather_external: bool = False,
                     include_attachments: bool = True):
    """MCP 도구 경로용 동적 초안 생성기. 저장된 자료가 없으면 None(고정 양식으로 내려감).

    `gather_external=True`면 Drive·첨부 발췌까지 읽어 자료로 쓴다(외부 호출 발생).
    서버에 설정된 LLM 인스턴스(`ctx.settings["llm"]`)를 그대로 쓴다.
    """
    doc = doc if isinstance(doc, dict) else ctx.load()
    deadline = schema.find_deadline(doc, deadline_id or "") if deadline_id else None
    if deadline is None:
        return None
    materials = materials_from_store(doc, deadline)
    if gather_external:
        try:
            extra = gather_external_materials(ctx, deadline, include_attachments=include_attachments)
        except MagamError:
            extra = []
        have = {m.get("source_id") for m in materials}
        materials += [m for m in extra if m.get("source_id") not in have]
    if not materials:
        return None
    llm = ctx.settings.get("llm")

    def builder(task, dl, refs, constraints, _mats=tuple(materials)):
        return build_material_artifact(dl, task, list(_mats), llm=llm)

    return builder


# =========================================================================== Agent
class AgentRunner:
    def __init__(self, store, sources, llm=None, settings: dict | None = None, clock=None,
                 evidence_limit: int = 3, search_limit: int = 2, draft_limit: int = 2,
                 max_attachment_downloads: int = 1, tenant=None, generation: int | None = None):
        # 설정 딕셔너리는 **공유**한다 — 수집한 holidays/busy 스냅샷을 같은 서버의
        # 개별 compute 호출이 그대로 쓰기 위해서다(P1-1, 복사 금지).
        shared = settings if isinstance(settings, dict) else {}
        self.ctx = tools.ToolContext(store, sources, clock=clock or T.now_ms, settings=shared,
                                     tenant=tenant, generation=generation)
        self.llm = llm if llm is not None else llm_mod.from_env()
        self.fallback = llm_mod.DeterministicFallbackLLM(reason="Agent 내부 폴백")
        self.evidence_limit = int(evidence_limit)
        self.search_limit = int(search_limit)
        self.draft_limit = int(draft_limit)
        self.max_attachment_downloads = int(max_attachment_downloads)
        self._stats = {"calls": 0, "fallbacks": 0, "errors": []}

    # ---------------------------------------------------------------- LLM 호출(폴백 포함)
    def _call(self, method: str, *args):
        """LLM 호출 1회. 실패하면 규칙 폴백으로 같은 결과를 만든다(조용히 비지 않게)."""
        fn = getattr(self.llm, method)
        try:
            self._stats["calls"] += 1
            return fn(*args), ("llm" if not getattr(self.llm, "is_fallback", False) else "fallback")
        except Exception as exc:                     # 모델/네트워크/형식 실패
            self._stats["fallbacks"] += 1
            self._stats["errors"].append({"step": method,
                                          "code": getattr(exc, "code", "E_LLM"),
                                          "message": str(exc)[:200]})
            return getattr(self.fallback, method)(*args), "fallback_after_error"

    # ---------------------------------------------------------------- 수집 상태
    def _mark(self, source_id: str, status: str, error: str | None, now: int) -> None:
        """분석 상태를 저장한다 — 실패는 다음 실행에서 재처리되게 남긴다."""
        if not source_id:
            return
        try:
            doc = self.ctx.load()
            if collect_mod.mark_analysis(doc, source_id, status, now, error) is not None:
                self.ctx.save(doc)
        except MagamError as exc:            # 상태 기록 실패를 성공으로 바꾸지 않는다
            self._stats["errors"].append({"step": "mark_analysis", "code": exc.code,
                                          "message": exc.message[:120]})

    # ---------------------------------------------------------------- 시간 입력
    def _time_inputs(self, now: int, calendar_days: int) -> tuple[list[str], list[dict], dict]:
        holidays: list[str] = []
        busy: list[dict] = []
        info: dict = {}
        if hasattr(self.ctx.sources, "holiday_dates"):
            res = self.ctx.sources.holiday_dates(now=now, months=6)
            info["holidays"] = {"ok": bool(res.get("ok")), "count": res.get("count", 0),
                                "filtered": res.get("filtered_anniversaries", 0),
                                **({"error": res.get("error")} if res.get("error") else {})}
            holidays = list(res.get("dates") or [])
        if hasattr(self.ctx.sources, "busy_intervals"):
            res = self.ctx.sources.busy_intervals(now=now, days=max(7, calendar_days))
            info["busy"] = {"ok": bool(res.get("ok")), "count": res.get("count", 0),
                            "skipped_all_day": res.get("skipped_all_day", 0),
                            "skipped_free": res.get("skipped_free", 0),
                            **({"error": res.get("error")} if res.get("error") else {})}
            busy = [{"start_ms": i["start_ms"], "end_ms": i["end_ms"]}
                    for i in (res.get("intervals") or [])]
        self.ctx.settings["holidays"] = holidays
        self.ctx.settings["busy_intervals"] = busy
        # 같은 스냅샷을 이후 개별 compute가 쓰도록 출처·시각을 함께 남긴다.
        self.ctx.settings["time_snapshot"] = {
            "taken_at": T.to_iso(now), "source": "agent",
            "holidays": len(holidays), "busy_intervals": len(busy),
        }
        info["snapshot"] = dict(self.ctx.settings["time_snapshot"])
        return holidays, busy, info

    # ---------------------------------------------------------------- 자료 수집
    def _gather_drive(self, keywords: list[str], materials: list[dict], failures: list[dict],
                      used_files: set, budget: list[int]) -> None:
        if not keywords:
            return
        for keyword in keywords[:self.search_limit]:
            if budget[0] <= 0:
                return
            found = tools.dispatch(self.ctx, "search_drive_files",
                                   {"query": keyword, "max_results": 3})
            if not found.get("ok"):
                failures.append({"step": "search_drive_files", "query": mask_label(keyword),
                                 "error": (found.get("error") or {}).get("code")})
                continue
            picked = None
            for row in found.get("files") or []:
                if row.get("file_id") in used_files or not _readable(row):
                    continue
                picked = row
                break
            if picked is None:
                continue
            used_files.add(picked["file_id"])
            budget[0] -= 1
            read = tools.dispatch(self.ctx, "read_drive_file",
                                  {"file_id": picked["file_id"], "fmt": _fmt_for(picked)})
            if read.get("ok") and read.get("text_extracted"):
                materials.append({
                    "source_id": f"drive:{picked['file_id']}",
                    "kind": "drive",
                    "display_name": mask_name(picked.get("name") or ""),
                    "chars": len(read.get("text_excerpt") or ""),
                    "excerpt": read.get("text_excerpt") or "",
                    "extractor": read.get("extractor"),
                    "truncated": bool(read.get("truncated")),
                })
            else:
                failures.append({"step": "read_drive_file", "file": mask_name(picked.get("name") or ""),
                                 "error": ((read.get("error") or {}).get("code")
                                           or (read.get("text_extract_error") or {}).get("code"))})

    def _gather_attachment(self, source_id: str, materials: list[dict], failures: list[dict],
                           budget: list[int]) -> None:
        if budget[0] <= 0 or not source_id.startswith("mail:"):
            return
        message_id = source_id.split(":", 1)[1]
        listing = tools.dispatch(self.ctx, "fetch_mail_attachment", {"message_id": message_id})
        if not listing.get("ok"):
            failures.append({"step": "fetch_mail_attachment", "source": source_id,
                             "error": (listing.get("error") or {}).get("code")})
            return
        for att in listing.get("attachments") or []:
            name = (att.get("filename") or "").lower()
            mime = att.get("mime_type") or ""
            if not (name.endswith(_READABLE_EXT) or any(mime.startswith(m) for m in _TEXT_MIMES)):
                continue
            budget[0] -= 1
            got = tools.dispatch(self.ctx, "fetch_mail_attachment",
                                 {"message_id": message_id, "attachment_id": att.get("attachment_id"),
                                  "name": att.get("filename"), "download": True})
            if got.get("ok") and got.get("text_extracted"):
                materials.append({
                    "source_id": f"{source_id}/{att.get('attachment_id')}",
                    "kind": "attachment",
                    "display_name": mask_name(att.get("filename") or ""),
                    "chars": len(got.get("text_excerpt") or ""),
                    "excerpt": got.get("text_excerpt") or "",
                    "extractor": got.get("extractor"),
                    "truncated": bool(got.get("truncated")),
                    "saved_path": got.get("saved_path"),
                })
            else:
                failures.append({"step": "fetch_mail_attachment", "file": mask_name(att.get("filename") or ""),
                                 "error": ((got.get("error") or {}).get("code")
                                           or (got.get("text_extract_error") or {}).get("code"))})
            return                                   # 편당 1건만

    # ---------------------------------------------------------------- 초안
    def _build_draft(self, deadline: dict, task: dict, materials: list[dict]) -> dict:
        artifact = build_material_artifact(deadline, task, materials, llm=self.llm)
        artifact["task_id"] = task.get("task_id")
        return artifact

    # ---------------------------------------------------------------- 한 바퀴
    def run_cycle(self, now: int | None = None, mail_days: int = 7, calendar_days: int = 30,
                  max_items: int = 10, evidence: bool = True, auto_run: bool = True,
                  include_attachments: bool = True, drafts: int | None = None) -> dict:
        now = int(now or self.ctx.clock())
        self._stats = {"calls": 0, "fallbacks": 0, "errors": []}
        report: dict = {
            "ok": True, "agent": AGENT_VERSION, "now": T.to_iso(now),
            "llm": {"provider": getattr(self.llm, "name", "?"),
                    "model": getattr(self.llm, "model", ""),
                    "is_fallback": bool(getattr(self.llm, "is_fallback", False)),
                    "reason": getattr(self.llm, "reason", "")},
            "steps": {}, "warnings": [],
            "guards": {"sent": 0, "submitted": 0, "external_actions": 0,
                       "readonly": True, "dry_run": True},
        }
        holidays, busy, time_info = self._time_inputs(now, calendar_days)
        report["steps"]["time_inputs"] = time_info

        # 1) 수집 ---------------------------------------------------------
        collected = tools.dispatch(self.ctx, "collect_sources", {
            "now": T.to_iso(now), "mail_days": mail_days,
            "calendar_days": calendar_days, "max_items": max_items})
        if not collected.get("ok"):
            report.update({"ok": False, "error": collected.get("error"),
                           "message": "수집에 실패해 한 바퀴를 멈췄습니다(발송·제출 없음)."})
            return report
        # 수집 상한은 collect_sources가 **소스별**로 이미 적용했다.
        # 여기서 items[:max_items]를 또 자르면 메일이 캘린더를 다시 밀어낸다(무력화 금지).
        items = list(collected.get("items") or [])
        seen_ids = {i.get("source_id") for i in items}
        doc_now = self.ctx.load()
        retried = 0
        for record in collect_mod.pending_sources(doc_now, limit=max(3, max_items * 3)):
            sid = record.get("source_id")
            if not sid or sid in seen_ids:
                continue
            items.append(collect_mod.item_from_source_record(record))
            seen_ids.add(sid)
            retried += 1
        report["steps"]["collect"] = {"counts": collected.get("counts"),
                                      "failures": collected.get("failures"),
                                      "mode": collected.get("mode"),
                                      "analyzed_now": len(items), "retried_pending": retried,
                                      "note": "수집(collected)와 분석(analyzed)을 분리 — 실패·미처리는 다음 실행에서 다시 처리"}

        # 2) 추출 + 계획 + 저장 -------------------------------------------
        keywords_by_deadline: dict[str, list[str]] = {}
        extracted, upserted, conflicts, errors = [], [], 0, []
        no_deadline = 0
        for item in items:
            source_id = item.get("source_id")
            try:
                extraction, via_ex = self._call("extract_facts", item, now)
                plan, via_pl = self._call("plan_tasks", extraction, item, now)
                source = {"source_id": source_id, "kind": item.get("kind"),
                          "received_at": item.get("received_at"),
                          "trust_level": item.get("trust_level"),
                          "content_hash": item.get("content_hash")}
                out = tools.dispatch(self.ctx, "upsert_deadline", {
                    "now": T.to_iso(now), "extraction": extraction, "source": source, "plan": plan,
                    "change": extraction.get("change")})
                if not out.get("ok"):
                    err = out.get("error") or {}
                    errors.append({"source_id": source_id, "error": err.get("code"),
                                   "message": err.get("message")})
                    self._mark(source_id, collect_mod.ANALYSIS_FAILED, err.get("code"), now)
                    continue
                if out.get("action") == "no_deadline":
                    no_deadline += 1
                    self._mark(source_id, collect_mod.ANALYSIS_ANALYZED, None, now)
                    extracted.append({"source_id": source_id, "action": "no_deadline",
                                      "deadline_id": None, "name": "", "due": None,
                                      "status": None, "needs_confirm": False,
                                      "task_count": 0, "questions": [], "search_keywords": [],
                                      "via": sorted({via_ex, via_pl})})
                    continue
                deadline_id = out.get("deadline_id")
                if plan.get("search_keywords") and deadline_id:
                    keywords_by_deadline.setdefault(deadline_id, []).extend(plan["search_keywords"])
                if out.get("action") == "conflict":
                    conflicts += 1
                upserted.append(out)
                self._mark(source_id, collect_mod.ANALYSIS_ANALYZED, None, now)
                extracted.append({
                    "source_id": source_id,
                    "action": out.get("action"),
                    "deadline_id": deadline_id,
                    "name": mask_name((out.get("deadline") or {}).get("name") or ""),
                    "due": (out.get("deadline") or {}).get("due"),
                    "status": (out.get("deadline") or {}).get("status"),
                    "needs_confirm": (out.get("deadline") or {}).get("needs_confirm"),
                    "task_count": (out.get("deadline") or {}).get("task_count"),
                    "daily_limit": (out.get("deadline") or {}).get("daily_limit"),
                    "constraints": list((out.get("deadline") or {}).get("constraints") or []),
                    "questions": plan.get("questions") or [],
                    "search_keywords": [mask_label(k) for k in (plan.get("search_keywords") or [])],
                    "via": sorted({via_ex, via_pl}),
                    "change": (extraction.get("change") or {}).get("kind"),
                })
            except MagamError as exc:
                errors.append({"source_id": source_id, "error": exc.code,
                               "message": exc.message})
                self._mark(source_id, collect_mod.ANALYSIS_FAILED, exc.code, now)
        report["steps"]["extract_plan"] = {"items": extracted, "upserted": len(upserted),
                                           "conflicts": conflicts, "no_deadline": no_deadline,
                                           "errors": errors, "llm": dict(self._stats)}

        # 3) 위험·일정 -----------------------------------------------------
        schedule = tools.dispatch(self.ctx, "compute_risk_and_schedule",
                                  {"now": T.to_iso(now), "scope": "open"})
        if not schedule.get("ok"):
            report.update({"ok": False, "error": schedule.get("error")})
            return report
        report["steps"]["schedule_before_drafts"] = _schedule_summary(schedule)

        # 4) 근거 자료 수집 -------------------------------------------------
        materials_by_deadline: dict[str, list[dict]] = {}
        evidence_failures: list[dict] = []
        evidence_calls = 0
        used_files: set = set()
        att_budget = [self.max_attachment_downloads]
        if evidence:
            ranked = sorted(schedule.get("items") or [], key=lambda i: -(i.get("score") or 0))
            for row in ranked[:self.evidence_limit]:
                if row.get("due") is None:
                    continue
                did = row["deadline_id"]
                materials: list[dict] = []
                before = len(materials)
                drive_budget = [3]
                self._gather_drive(keywords_by_deadline.get(did, []), materials,
                                   evidence_failures, used_files, drive_budget)
                if include_attachments:
                    doc = self.ctx.load()
                    deadline = schema.find_deadline(doc, did) or {}
                    for sid in (deadline.get("source_ids") or [])[:2]:
                        self._gather_attachment(sid, materials, evidence_failures, att_budget)
                evidence_calls += len(materials) - before
                if materials:
                    materials_by_deadline[did] = materials

        # 5) 동적 초안 → 승인 대기 ------------------------------------------
        draft_rows, approvals, draft_errors = [], [], []
        limit = self.draft_limit if drafts is None else int(drafts)
        if auto_run and limit > 0:
            doc = self.ctx.load()
            ranked = sorted(schedule.get("items") or [], key=lambda i: -(i.get("score") or 0))
            for row in ranked:
                if len(approvals) >= limit:
                    break
                did = row["deadline_id"]
                deadline = schema.find_deadline(doc, did)
                if deadline is None:
                    continue
                mats = materials_by_deadline.get(did, [])

                def builder(task, dl, refs, constraints, _mats=mats):
                    return self._build_draft(dl, task, _mats)

                # 한 번의 실행에 올릴 작업은 자동 실행 가능한 것 중 최대 2개(검토 부담 억제)
                runnable = sorted([t["task_id"] for t in deadline.get("tasks", [])
                                   if t.get("status") == "todo" and t.get("owner") == "user"
                                   and t.get("auto_run")],
                                  key=lambda tid: float((schema.find_task(deadline, tid) or {}).get("hours") or 0))
                task_ids = runnable[:2] or None
                try:
                    out = core.execute_delegated_task(doc, did, "run", now, task_ids=task_ids,
                                                      builder=builder)
                    self.ctx.save(doc)
                    approvals.append({"deadline_id": did, "run_id": out.get("run_id"),
                                      "name": mask_name(deadline.get("name") or ""),
                                      "task_count": len(out.get("task_ids") or []),
                                      "review_hours": out.get("review_hours")})
                    for art in out.get("artifacts") or []:
                        body = art.get("body_markdown") or ""
                        draft_rows.append({
                            "deadline_id": did, "task_id": art.get("task_id"),
                            "kind": art.get("kind"), "state": "awaiting_review",
                            "materials_used": len(mats), "chars": len(body),
                            "fingerprint": fingerprint(body),
                            "generation_mode": art.get("generation_mode"),
                            "insufficient_materials": bool(art.get("insufficient_materials")),
                            "quote_verified": bool(art.get("quote_verified")),
                            "has_material_text": bool(
                                any((m.get("excerpt") or "")[:16] in body for m in mats)),
                            "body_markdown": body[:1200],
                        })
                except MagamError as exc:
                    if exc.code == E_APPROVAL_REQUIRED:
                        # 사전 동의가 없으면 초안을 만들지 않는다(자동 실행 게이트).
                        report["warnings"].append(
                            "초안 자동 실행 동의(consent.auto_run)가 없어 초안을 만들지 않았습니다.")
                        draft_errors.append({"deadline_id": did, "code": exc.code,
                                             "message": exc.message})
                        break
                    if exc.code in (E_STATE, E_DUPLICATE):
                        todo = [t for t in deadline.get("tasks", [])
                                if t.get("status") == "todo" and t.get("owner") == "user"]
                        if todo and exc.code == E_STATE:
                            art = self._build_draft(deadline, todo[0], mats)
                            draft_rows.append({
                                "deadline_id": did, "task_id": todo[0].get("task_id"),
                                "kind": art["kind"], "state": "preview",
                                "materials_used": len(mats), "chars": len(art["body_markdown"]),
                                "fingerprint": fingerprint(art["body_markdown"]),
                                "generation_mode": art.get("generation_mode"),
                                "insufficient_materials": bool(art.get("insufficient_materials")),
                                "quote_verified": bool(art.get("quote_verified")),
                                "has_material_text": art["grounded_points"] > 0,
                                "body_markdown": art["body_markdown"][:1200]})
                        continue
                    draft_errors.append({"deadline_id": did, "code": exc.code,
                                         "message": exc.message})
        report["steps"]["evidence"] = {
            "enabled": bool(evidence), "materials": evidence_calls,
            "by_deadline": {k: [{"source_id": m["source_id"], "kind": m["kind"],
                                 "display_name": m["display_name"], "chars": m["chars"],
                                 "extractor": m.get("extractor")} for m in v]
                            for k, v in materials_by_deadline.items()},
            "failures": evidence_failures,
        }
        report["steps"]["drafts"] = draft_rows
        report["steps"]["approvals_pending"] = approvals
        report["steps"]["draft_errors"] = draft_errors

        # 6) 초안 반영 후 다시 계산 + 브리핑 계획 ---------------------------
        final = tools.dispatch(self.ctx, "compute_risk_and_schedule",
                               {"now": T.to_iso(now), "scope": "open"})
        if final.get("ok"):
            report["schedule"] = _schedule_summary(final)
            report["steps"]["briefing"] = _briefing_preview(self.ctx, final, now)
        else:
            report["warnings"].append("초안 반영 후 재계산에 실패했습니다.")

        report["steps"]["llm"] = dict(self._stats)
        report["warnings"] += [f"{e['source_id']}: {e['message']}" for e in errors][:10]
        report["ok"] = True
        return report


# =========================================================================== 보고 헬퍼
def _schedule_summary(schedule: dict) -> dict:
    items = []
    for row in (schedule.get("items") or [])[:12]:
        items.append({"deadline_id": row.get("deadline_id"),
                      "name": mask_name(row.get("name") or ""),
                      "due": row.get("due"), "status": row.get("status"),
                      "score": row.get("score"), "band": row.get("band"),
                      "need_hours": row.get("need_hours"),
                      "deficit": row.get("deficit_after"),
                      "needs_user": row.get("needs_user"),
                      "needs_confirm": row.get("needs_confirm"),
                      "daily_limit": row.get("daily_limit"),
                      "constraints": list(row.get("constraints") or [])})
    totals = schedule.get("totals") or {}
    return {"items": items, "count": len(schedule.get("items") or []),
            "totals": {"need_hours": totals.get("need_hours"),
                       "overdue_count": totals.get("overdue_count"),
                       "needs_confirm_count": totals.get("needs_confirm_count")},
            "time_model": schedule.get("time_model")}


def _briefing_preview(ctx: tools.ToolContext, schedule: dict, now: int) -> dict:
    """발송하지 않는 미리보기 — 실제 발송은 사용자 승인 뒤 별도 도구."""
    doc = ctx.load()
    model = core.TimeModel(now, doc["meta"]["settings"].get("daily_hours", 4),
                           holidays=ctx.settings.get("holidays"),
                           busy_intervals=ctx.settings.get("busy_intervals"))
    plan = core.send_briefing_plan(doc, now, doc["meta"]["settings"].get("daily_hours", 4),
                                   model=model)
    text = core.compose_briefing(doc, plan, now, mode="demo", model=model)
    return {"dry_run": True, "sent": False, "urgent": len(plan["urgent"]) + len(plan["urgent_overdue"]),
            "general": len(plan["take_general"]), "review": len(plan["review"]),
            "quota": plan["quota"], "preview": text[:1500]}
