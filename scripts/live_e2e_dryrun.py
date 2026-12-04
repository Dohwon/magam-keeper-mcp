"""실계정 읽기 전용 E2E 드라이런 — Gmail·Calendar·Drive → Agent 한 바퀴.

하는 일
  1) `gog --readonly`로 실제 Gmail(최근 몇 건)·Calendar(일정+공휴일)·Drive(검색 1회)를 읽는다.
  2) 로컬 임시 JSON store에 `AgentRunner.run_cycle`을 1회 실행한다
     (추출 → 계획 → 저장 → 위험/일정 → 근거 수집 → 동적 초안 → 승인 대기).
  3) 결과를 **완전 마스킹한 요약**으로 `scripts/live_e2e_dryrun.sample.json`에 남기고
     마지막 줄에 `LIVE E2E DRYRUN OK`를 출력한다.

안전
  - 발송·제출·결제·일정 쓰기 없음. 모든 gog 호출은 `--readonly`.
  - 메일 제목·본문·주소·파일명은 파일에 쓰지 않는다(개수·길이·코드만).
  - 임시 store와 `downloads/magam_live`는 끝나면 삭제한다.
  - 원문 전체는 저장하지 않는다(에이전트도 인용·발췌만 다룬다).

실행
  python3 scripts/live_e2e_dryrun.py
  MAGAM_GOG_ACCOUNT=<email> python3 scripts/live_e2e_dryrun.py   # 계정이 여러 개일 때
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import agent, core, llm as llm_mod               # noqa: E402
from magam import schema                                   # noqa: E402
from magam import timeutil as T                            # noqa: E402
from magam.adapters import GogGoogleSources, JsonStore     # noqa: E402
from magam.errors import MagamError                        # noqa: E402

DAILY_HOURS = float(os.environ.get("MAGAM_DAILY_HOURS") or 4)
SAMPLE = ROOT / "scripts" / "live_e2e_dryrun.sample.json"
DOWNLOAD_DIR = "downloads/magam_live"
MAIL_DAYS = int(os.environ.get("MAGAM_LIVE_MAIL_DAYS") or 3)
CAL_DAYS = int(os.environ.get("MAGAM_LIVE_CAL_DAYS") or 21)
MAX_ITEMS = int(os.environ.get("MAGAM_LIVE_MAX_ITEMS") or 5)


def mask_len(text) -> str:
    text = (text or "").strip()
    return f"len={len(text)}" if text else ""


def rel(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return path.name


def main() -> int:
    now = T.now_ms()
    download_dir = ROOT / DOWNLOAD_DIR
    tmpdir = Path(tempfile.mkdtemp(prefix="magam-live-"))
    store = JsonStore(tmpdir / "store.json", daily_hours=DAILY_HOURS)
    report: dict = {"generated_at": T.to_iso(now), "timezone": "Asia/Seoul",
                    "mode": {"source": "gog", "readonly": True, "store": "temp(json)",
                             "download_dir": DOWNLOAD_DIR},
                    "now": T.to_iso(now), "daily_hours": DAILY_HOURS,
                    "steps": {}, "guards": {}, "cleanup": {}}
    calls: list[list[str]] = []
    ok = False
    try:
        src = GogGoogleSources(
            gog_bin=os.environ.get("MAGAM_GOG_BIN") or "gog",
            account=os.environ.get("MAGAM_GOG_ACCOUNT") or "",
            timeout=int(os.environ.get("MAGAM_GOG_TIMEOUT") or 60),
            download_dir=str(download_dir),
        )
        real_run = src._run

        def runner(argv):
            calls.append(list(argv))
            return real_run(argv)

        src.runner = runner
        client = llm_mod.from_env()
        report["mode"]["llm"] = f"{getattr(client, 'name', '?')}:{getattr(client, 'model', '')}"

        runner_obj = agent.AgentRunner(store, src, llm=client, clock=lambda: now,
                                       evidence_limit=2, search_limit=1, draft_limit=1,
                                       max_attachment_downloads=1)
        result = runner_obj.run_cycle(now=now, mail_days=MAIL_DAYS, calendar_days=CAL_DAYS,
                                      max_items=MAX_ITEMS, evidence=True,
                                      include_attachments=True, drafts=1,
                                      auto_run=True)
        ok = bool(result.get("ok"))

        # 3-1) 수집·시간 입력 -------------------------------------------------
        collect = result["steps"]["collect"]
        report["steps"]["collect"] = {
            "counts": collect.get("counts"),
            "failures": [{"kind": f.get("kind"), "code": f.get("code")}
                         for f in (collect.get("failures") or [])],
            "analyzed_now": collect.get("analyzed_now"),
            "retried_pending": collect.get("retried_pending"),
            "gog_calls": len(calls),
            "all_readonly": all("--readonly" in c for c in calls),
        }
        report["steps"]["time_inputs"] = _scrub_time(result["steps"]["time_inputs"])

        # 3-2) 추출·계획 ------------------------------------------------------
        ex = result["steps"]["extract_plan"]
        report["steps"]["extract_plan"] = {
            "upserted": ex.get("upserted"), "conflicts": ex.get("conflicts"),
            "errors": [{"source_kind": (e.get("source_id") or "").split(":")[0],
                        "code": e.get("error")} for e in ex.get("errors") or []],
            "llm_calls": ex.get("llm", {}).get("calls"),
            "llm_fallbacks": ex.get("llm", {}).get("fallbacks"),
            "items": [{"source_kind": (i.get("source_id") or "").split(":")[0],
                       "upsert": i.get("action"),
                       "due": i.get("due"), "needs_confirm": i.get("needs_confirm"),
                       "task_count": i.get("task_count"),
                       "keywords": len(i.get("search_keywords") or []),
                       "via": i.get("via")} for i in ex.get("items") or []],
        }

        # 3-3) Drive 검색 1회 보장 + 근거 자료 -------------------------------
        drive_calls = [c for c in calls if "drive" in c and "search" in c]
        report["steps"]["drive_search"] = {"calls": len(drive_calls),
                                           "argv_readonly": all("--readonly" in c for c in drive_calls)}
        if not drive_calls:
            keyword = "계획서"
            try:
                found = src.search_drive(keyword, max_results=3)
                report["steps"]["drive_search"].update({"fallback_search": True,
                                                        "ok": bool(found.get("ok")),
                                                        "count": found.get("count")})
            except Exception as exc:                  # 실패는 숨기지 않고 코드만 남긴다
                report["steps"]["drive_search"].update({
                    "fallback_search": True, "ok": False,
                    "error": getattr(exc, "code", type(exc).__name__)})
        ev = result["steps"]["evidence"]
        mats = [m for v in (ev.get("by_deadline") or {}).values() for m in v]
        report["steps"]["evidence"] = {
            "materials": ev.get("materials"),
            "kinds": {k: len([m for m in mats if m.get("kind") == k]) for k in ("drive", "attachment")},
            "extractors": sorted({m.get("extractor") for m in mats if m.get("extractor")}),
            "chars_total": sum(int(m.get("chars") or 0) for m in mats),
            "failures": [{"step": f.get("step"), "error": f.get("error")}
                         for f in (ev.get("failures") or [])],
        }

        # 3-4) 초안·승인 대기·브리핑 ------------------------------------------
        report["steps"]["drafts"] = [{
            "state": d.get("state"), "kind": d.get("kind"), "chars": d.get("chars"),
            "materials_used": d.get("materials_used"),
            "has_material_text": d.get("has_material_text"),
            "generation_mode": d.get("generation_mode"),
            "insufficient_materials": d.get("insufficient_materials"),
            "quote_verified": d.get("quote_verified"),
            "fingerprint": d.get("fingerprint"),
        } for d in result["steps"]["drafts"]]
        report["steps"]["approvals_pending"] = len(result["steps"]["approvals_pending"])
        report["steps"]["draft_errors"] = [{"code": e.get("code")}
                                           for e in result["steps"].get("draft_errors") or []]
        brief = result["steps"].get("briefing") or {}
        report["steps"]["briefing"] = {"dry_run": brief.get("dry_run"),
                                       "sent": brief.get("sent"),
                                       "urgent": brief.get("urgent"),
                                       "general": brief.get("general"),
                                       "review": brief.get("review"),
                                       "preview_chars": len(brief.get("preview") or "")}
        sched = result.get("schedule") or {}
        report["steps"]["schedule"] = {
            "count": sched.get("count"),
            "totals": sched.get("totals"),
            "time_model": {k: v for k, v in (sched.get("time_model") or {}).items()
                           if k in ("holiday_count", "busy_intervals", "busy_hours_total",
                                    "busy_rejected")},
            "items": [{"due": i.get("due"), "status": i.get("status"), "score": i.get("score"),
                       "band": i.get("band"), "need_hours": i.get("need_hours"),
                       "deficit": i.get("deficit"), "needs_user": i.get("needs_user"),
                       "needs_confirm": i.get("needs_confirm")}
                      for i in sched.get("items") or []],
        }
        report["steps"]["llm"] = {"calls": result["steps"]["llm"].get("calls"),
                                  "fallbacks": result["steps"]["llm"].get("fallbacks"),
                                  "errors": [{"step": e.get("step"), "code": e.get("code")}
                                             for e in result["steps"]["llm"].get("errors") or []],
                                  "provider": result.get("llm", {}).get("provider")}
        report["guards"] = dict(result.get("guards") or {})
        report["guards"]["all_gog_readonly"] = all("--readonly" in c for c in calls)
        report["guards"]["argv_count"] = len(calls)
        report["guards"]["no_external_send"] = report["guards"].get("sent") == 0

        # 3-5) 발송·신뢰도 게이트 실측 -----------------------------------------
        #  발송 어댑터가 연결되어 있지 않으므로 dry_run=false 는 **E_NOT_CONNECTED** 여야 하고
        #  발송 횟수·중복 서명은 그대로 0 이어야 한다(허위 성공 금지).
        doc_after = store.load()
        gate: dict = {"send_adapter_connected": False}
        # 발송 후보가 없으면 게이트 자체가 실행되지 않는다(허위 성공도 아님). 실측을 결정적으로
        # 만들기 위해 '오늘 마감' 합성 항목 1건을 **메모리에만** 넣는다 — 저장소에는 쓰지 않는다.
        gate["candidates_from_real_data"] = len(doc_after.get("deadlines") or [])
        probe = schema.make_deadline("DL-livegate01", "live-gate", "발송 게이트 점검",
                                     now + 2 * T.HOUR_MS, loss="high", recoverable="no",
                                     trust="verified", needs_confirm=False,
                                     tasks=[schema.make_task("점검", 1.0,
                                                             task_id="DL-livegate01#t1")])
        probe["status"] = "PLANNED"
        doc_after["deadlines"].append(probe)
        doc_after["meta"]["settings"]["consent"]["briefing"] = {"channel": "email",
                                                                 "channels": ["email"]}
        try:
            core.send_briefing(doc_after, now, channel="email", dry_run=False)
            gate["send_without_adapter"] = "UNEXPECTED_SENT"
        except MagamError as exc:
            gate["send_without_adapter"] = exc.code
        gate["gate_probe"] = "synthetic_today_deadline(memory_only)"
        notify = doc_after["meta"]["notify"]
        gate["notify_after"] = {"generalSent": notify.get("generalSent"),
                                "urgentSent": notify.get("urgentSent"),
                                "sentSigs": len(notify.get("sentSigs") or [])}
        trust_counts: dict[str, int] = {}
        for record in doc_after.get("sources", []):
            trust_counts[record.get("trust_level") or "unverified"] = \
                trust_counts.get(record.get("trust_level") or "unverified", 0) + 1
        gate["source_trust"] = trust_counts
        gate["analysis"] = {}
        for record in doc_after.get("sources", []):
            status = record.get("analysis_status") or "collected"
            gate["analysis"][status] = gate["analysis"].get(status, 0) + 1
        gate["approval_secret_set"] = bool(os.environ.get("MAGAM_APPROVAL_SECRET"))
        report["steps"]["gates"] = gate
        report["guards"]["false_send_blocked"] = gate["send_without_adapter"] == "E_NOT_CONNECTED"

        # 원시 제목·주소·파일명이 섞여 들어오지 않았는지 자체 점검(마스킹 규약)
        raw = json.dumps(report, ensure_ascii=False)
        report["guards"]["masking_selfcheck"] = {"email_like_found": "@" in raw}
    except Exception as exc:
        report["ok"] = False
        report["error"] = {"code": getattr(exc, "code", type(exc).__name__),
                           "message": str(exc)[:300]}
        ok = False
    finally:
        removed_downloads = True
        if download_dir.exists():
            shutil.rmtree(download_dir, ignore_errors=True)
            removed_downloads = not download_dir.exists()
        shutil.rmtree(tmpdir, ignore_errors=True)
        report["cleanup"] = {"downloads_removed": removed_downloads,
                             "store_removed": not tmpdir.exists(),
                             "download_dir": DOWNLOAD_DIR}

    report.setdefault("ok", ok)
    if ok:
        report["ok"] = True
    SAMPLE.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({k: report.get(k) for k in ("ok", "generated_at", "mode", "guards", "cleanup")},
                     ensure_ascii=False, indent=2))
    print(f"sample: {rel(SAMPLE)}")
    counts = (report.get("steps", {}).get("collect") or {}).get("counts") or {}
    failures = (report.get("steps", {}).get("collect") or {}).get("failures") or []
    # 읽기 증거: 마감 후보로 채택된 건이 있거나, 원문을 읽었지만 마감 문장이 없어 건너뛴 건이 있어야 한다.
    read_happened = ((int(counts.get("mail") or 0) + int(counts.get("calendar") or 0)) > 0
                     or int(counts.get("skipped_no_quote") or 0) > 0)
    report.setdefault("steps", {}).setdefault("collect", {})["read_evidence"] = {
        "accepted": int(counts.get("mail") or 0) + int(counts.get("calendar") or 0),
        "skipped_no_quote": int(counts.get("skipped_no_quote") or 0),
        "note": "원문은 읽었지만 마감 문장이 없어 건너뛴 건도 '읽기 발생'으로 센다(마감 추출 0건과 구분).",
    }
    mail_read_ok = not any(f.get("kind") == "mail" for f in failures)
    good = (report.get("ok") is True
            and read_happened and mail_read_ok
            and report.get("guards", {}).get("all_gog_readonly") is True
            and report.get("guards", {}).get("sent", 0) == 0
            and report.get("guards", {}).get("false_send_blocked") is True
            and report.get("guards", {}).get("masking_selfcheck", {}).get("email_like_found") is False
            and report.get("cleanup", {}).get("downloads_removed") is True
            and report.get("cleanup", {}).get("store_removed") is True)
    print("\nLIVE E2E DRYRUN " + ("OK" if good else "PARTIAL"))
    return 0 if good else 1


def _scrub_time(info: dict) -> dict:
    out = {}
    for key, val in (info or {}).items():
        if not isinstance(val, dict):
            continue
        out[key] = {k: v for k, v in val.items() if k in ("ok", "count", "filtered",
                                                          "skipped_all_day", "skipped_free")}
        if val.get("error"):
            out[key]["error"] = val["error"].get("code")
    return out


if __name__ == "__main__":
    raise SystemExit(main())
