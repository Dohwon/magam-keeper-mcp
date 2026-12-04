"""실계정 Google Calendar 읽기 전용 어댑터 실측 프로브.

목적
  `GogGoogleSources`의 캘린더 경로가 실제 연결 계정(연결된 Google 계정)의
  기본 캘린더를 `gog --readonly` 로 조회해 수집 항목으로 파싱하고,
  그 항목이 `upsert_deadline` → `compute_risk_and_schedule`(단일 시간 모델)까지
  실제로 흘러가는지 1회 확인한다.

원칙
  - Gmail 호출은 빈 결과로 대체한다 — 메일 본문을 읽지 않는다.
  - Calendar 호출만 실제 gog 로 나가며, 항상 `--readonly` 가 붙는다.
  - 일정 제목·ID 같은 개인정보는 코드에 넣지 않고, 출력도 마스킹한다.
  - 실계정 데이터는 저장하지 않는다(메모리 문서만 사용).

실행
  python3 scripts/live_calendar_probe.py
  MAGAM_GOG_ACCOUNT=<email> python3 scripts/live_calendar_probe.py   # 계정이 여러 개일 때
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import core, schema          # noqa: E402
from magam import timeutil as T          # noqa: E402
from magam.adapters import GogGoogleSources  # noqa: E402

DAILY_HOURS = float(os.environ.get("MAGAM_DAILY_HOURS") or 4)
_MASK_KEEP = 1


def mask(text: str, keep: int = _MASK_KEEP) -> str:
    """제목 등 자유 텍스트를 앞 글자만 남겨 마스킹한다."""
    text = (text or "").strip()
    if not text:
        return ""
    return text[:keep] + "…" + f"(len={len(text)})"


def _mask_cumulative(row: dict | None) -> dict | None:
    if not isinstance(row, dict):
        return row
    out = dict(row)
    if isinstance(out.get("names"), list):
        out["names"] = [mask(n) for n in out["names"]]
    return out


def main() -> int:
    now = T.now_ms()
    src = GogGoogleSources(
        gog_bin=os.environ.get("MAGAM_GOG_BIN") or "gog",
        account=os.environ.get("MAGAM_GOG_ACCOUNT") or "",
        timeout=int(os.environ.get("MAGAM_GOG_TIMEOUT") or 60),
    )
    real_run = src._run
    seen_argv: list[list[str]] = []

    def runner(argv: list[str]) -> dict:
        seen_argv.append(list(argv))
        if "gmail" in argv:                      # 메일 본문은 읽지 않는다
            return {"ok": True, "data": {"messages": []}}
        return real_run(argv)

    src.runner = runner

    report: dict = {"now": T.to_iso(now), "daily_hours": DAILY_HOURS, "steps": {}}

    # ---------------------------------------------------------------- 1) 수집
    res = src.collect(now=now, mail_days=14, calendar_days=30, max_items=20)
    cal_items = [i for i in res["items"] if i["kind"] == "calendar"]
    report["steps"]["collect"] = {
        "mode": res["mode"],
        "counts": res["counts"],
        "failures": res["failures"],
        "windows": res["windows"],
        "calendar_items": len(cal_items),
        "argv": [" ".join(a) for a in seen_argv],
    }
    if not cal_items:
        report["steps"]["collect"]["note"] = (
            "수집 창(전일~+30일) 안에 캘린더 일정이 0건 — 어댑터 실패가 아니라 계정에 예정 일정이 없는 상태."
        )

    # 항목 형태 점검(마스킹)
    shapes = []
    for it in cal_items:
        attributes = sorted(k for k in it.keys())
        shapes.append({
            "source_id_prefix": it["source_id"].split(":")[0],
            "received_at": it["received_at"],
            "subject": mask(it.get("subject", "")),
            "body_has_time": "시간:" in (it.get("body") or ""),
            "body_len": len(it.get("body") or ""),
            "has_url": bool(it.get("url")),
            "trust_level": it.get("trust_level"),
            "keys": attributes,
        })
    report["steps"]["collect"]["item_shapes"] = shapes

    # 캘린더 항목이 end(종료시각)·location·attendees 를 담는지 — 어댑터 계약 점검
    report["steps"]["field_contract"] = {
        "keeps": [k for k in ("source_id", "kind", "received_at", "from_label", "subject",
                              "body", "url", "trust_level") if cal_items and
                  all(k in it for it in cal_items)],
        "drops_event_fields": ["end", "location", "attendees", "status", "organizer"],
        "end_time_via": "busy_intervals() — start/end를 epoch ms 구간으로 따로 돌려준다",
    }

    # ---------------------------------------------------------------- 2) 시간 모델 반영
    doc = schema.new_doc(DAILY_HOURS)
    created = []
    for it in cal_items:
        extraction = {
            "source_id": it["source_id"],
            "facts": {
                "action": it.get("subject") or "일정",
                "due": {"mode": "absolute", "due_local": it["received_at"]},
                "category": "기타",
                "loss": {"level": "low"},
                "recoverable": "unknown",
            },
            "evidence_quote": (it.get("subject") or it.get("body") or "일정")[:200],
        }
        out = core.upsert_deadline(doc, extraction, source=it, now=now, plan=None)
        created.append({"action": out.get("action"), "due_mode": None,
                        "name": mask((out.get("deadline") or {}).get("name", "")),
                        "deadline_id": out.get("deadline_id")})
    report["steps"]["upsert"] = {"created": created, "doc_deadlines": len(doc["deadlines"])}

    sched = core.compute_risk_and_schedule(doc, now, daily_hours=DAILY_HOURS)
    report["steps"]["compute"] = {
        "items": [{"name": mask(i["name"]), "due": i["due"], "due_label": i["due_label"],
                   "status": i["status"], "score": i["score"], "need_hours": i["need_hours"],
                   "workable": i["workable"], "deficit": i["deficit"],
                   "needs_user": i["needs_user"], "scored": i["scored"]}
                  for i in sched["items"]],
        "cumulative_worst": _mask_cumulative(sched["cumulative"]["worst"]),
        "now": sched["now"],
    }

    # ---------------------------------------------------------------- 2-b) '마감 전' 시점 가정
    # 실제 일정 1건은 오늘 14:00 이라 23시 실측에서는 이미 지난 마감이 된다(compute.items 비어 있음).
    # 같은 실데이터·같은 어댑터 결과에 '마감 전' now 를 넣어 점수·가용시간 경로까지 확인한다.
    if cal_items:
        first = T.parse_iso(cal_items[0]["received_at"])
        if first:
            p = T.parts(first)
            pre_now = T.to_ms(p.y, p.mo, p.da, max(0, p.h - 5), p.mi)
            doc2 = schema.new_doc(DAILY_HOURS)
            it = cal_items[0]
            core.upsert_deadline(doc2, {
                "source_id": it["source_id"],
                "facts": {"action": it.get("subject") or "일정",
                          "due": {"mode": "absolute", "due_local": it["received_at"]},
                          "category": "기타", "loss": {"level": "low"},
                          "recoverable": "unknown"},
                "evidence_quote": (it.get("subject") or "일정")[:200],
            }, source=it, now=pre_now, plan=None)
            sched2 = core.compute_risk_and_schedule(doc2, pre_now, daily_hours=DAILY_HOURS)
            report["steps"]["before_due"] = {
                "assumed_now": T.to_iso(pre_now),
                "deadline_due": it["received_at"],
                "items": [{"name": mask(i["name"]), "due": i["due"], "status": i["status"],
                           "score": i["score"], "need_hours": i["need_hours"],
                           "workable": i["workable"], "recommended_start": i["recommended_start"],
                           "deficit": i["deficit"], "needs_user": i["needs_user"]}
                          for i in sched2["items"]],
                "cumulative_worst": _mask_cumulative(sched2["cumulative"]["worst"]),
            }

    # 가용시간이 일정(점유 시간)을 차감하는가? — 같은 마감 시각으로 두 모델 비교
    #    * 기본 모델은 now·daily_hours·작업창만 쓴다(기존 동작).
    #    * busy_intervals를 주면 작업창 안 겹치는 시간만큼 깎는다(12/1 확장).
    holidays_res = src.holiday_dates(now=now, months=3)
    busy_res = src.busy_intervals(now=now, days=14)
    holidays = holidays_res.get("dates") or []
    intervals = [(i["start_ms"], i["end_ms"]) for i in busy_res.get("intervals") or []]
    model = core.TimeModel(now, DAILY_HOURS)
    p = T.parts(T.add_days(T.start_of_day(now), 3))
    horizon = T.to_ms(p.y, p.mo, p.da, 18, 0)
    plain_capacity = model.capacity_until(horizon)
    model_full = core.TimeModel(now, DAILY_HOURS, holidays=holidays, busy_intervals=intervals)
    full_capacity = model_full.capacity_until(horizon)
    breakdown = model_full.capacity_breakdown(horizon)
    report["steps"]["time_model"] = {
        "horizon": T.to_iso(horizon),
        "capacity_hours_plain": plain_capacity,
        "capacity_hours_with_busy_holidays": full_capacity,
        "capacity_formula": "daily_hours × (평일·비공휴일 작업창 09:00–22:00 중 일정 점유를 뺀 비율)",
        "holidays": {"ok": bool(holidays_res.get("ok")), "count": len(holidays),
                     "filtered_anniversaries": holidays_res.get("filtered_anniversaries")},
        "busy": {"ok": bool(busy_res.get("ok")), "intervals": len(intervals),
                 "skipped_all_day": busy_res.get("skipped_all_day"),
                 "skipped_free": busy_res.get("skipped_free")},
        "breakdown": breakdown,
        "subtracts_calendar_busy": bool(intervals),
        "note": ("busy_intervals·holidays를 주면 작업창 안 점유 시간과 공휴일을 반영한다. "
                 "주지 않으면 예전과 같이 now·daily_hours·작업창만 쓴다(하위 호환)."),
    }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    ok = (bool(cal_items) and bool(report["steps"]["upsert"]["created"]) and
          all(c["action"] in ("created", "merged", "updated", "unchanged") for c in created))
    print("\nLIVE CALENDAR PROBE " + ("OK" if ok else "PARTIAL"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
