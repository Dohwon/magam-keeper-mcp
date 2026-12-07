"""마감지킴이 핵심 비즈니스 로직 — 플랫폼 비종속 순수 모듈.

데모 `src22/app.js`가 검증한 정본 수식(청사진 §5)을 옮기고, 12/1 합의 수정 4건을 반영했다.

  · 단일 시간 모델(TimeModel): 가용·점수·권장 착수·개입 판단·누적이 같은 `now`/`daily_hours`와
    같은 누적 결과를 공유한다. 점수의 준비 위험도도 `capacity_until`을 쓴다(v0.4.2).
    서로 다른 시각·가용시간 기준으로 계산해 판단이 어긋나는 일을 막는다.
  · 검토 시간 반영: **실행 중(running)·승인 대기(awaiting_review)** Agent 결과물의 검토 예상 시간
    (review_minutes)을 남은 사용자 작업 부담(need_hours)에 포함한다. 실행이 시작돼도 사용자의 시간은 필요하다.
    위임 '예정'의 절감도 `hours − review/60`(순절감)으로 센다(v0.4.2).
  · Step 2 계획 전달: `upsert_deadline(doc, extraction, source, now, plan=...)`로 추론 작업 목록을
    직접 받아 저장한다(extraction 안에 섞지 않는다).
  · 접수 확인 독립 검증: 호출자가 준 match Boolean을 믿지 않고 저장된 원문·제출 기록으로 서버가
    다시 검증한다. 공고ID·접수번호가 명시적으로 다르면 무조건 차단하고, 접수 성공 문장이 하나뿐이어도
    **문장·문단·제목**으로 대상 마감과 이어지는지 확인한다(v0.4.2).

경계 — 모델은 문장에서 근거만 뽑고, 날짜·점수·누적·발송 판정·상태 전이는 코드가 한다.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import time
import unicodedata

from . import artifacts as A
from . import schema
from . import timeutil as T
from .errors import (
    E_APPROVAL_REQUIRED, E_CONFLICT, E_DUPLICATE, E_INPUT, E_LIMIT, E_MATCH_FAILED,
    E_NO_EVIDENCE, E_NO_SUBMIT_TIME, E_NOT_CONNECTED, E_NOT_FOUND, E_PARSE, E_RUN_NOT_FOUND,
    E_STATE, MagamError,
)

# =========================================================================== 상수
URGE_BANDS = ((6, 30), (24, 26), (48, 22), (72, 19), (120, 14), (168, 9), (336, 6))
URGE_ELSE = 3
LOSS_POINTS = {"high": 30, "mid": 20, "low": 10}
PREP_POINTS = ((1.0, 25), (0.7, 19), (0.45, 13), (0.25, 7))
PREP_ELSE = 3
REC_POINTS = {"no": 15, "unknown": 10, "yes": 3}

GENERAL_MAX_PER_DAY = schema.MAX_SENDS_PER_DAY
URGENT_ETA_HOURS = 6
EXTERNAL_HINTS = ("발송", "제출", "납부", "결제", "서명", "로그인", "접수(창구")

# 발송 채널은 사전 동의(consent)에 적힌 것만 쓴다. 무조건 허용 집합을 만들지 않는다.
SEND_CHANNELS = ("kakao_self", "email")
DEFAULT_APPROVAL_TTL_MINUTES = 60

#접수 확인 신호 — '단순 공고 안내'와 '실제 접수/제출 확인'을 구분한다.
RECEIPT_WORDS = ("접수되었", "접수되었습니다", "접수 완료", "접수완료", "정상 접수", "접수했습니다",
                 "등록되었", "등록 완료", "제출되었", "제출 완료", "제출했습니다", "접수 확인",
                 "접수확인", "received", "has been received", "submitted",
                 # 미래·조건 표현(성공 아님)도 문장 단위로 분류해 사유를 남긴다.
                 "접수됩니다", "접수될", "등록됩니다", "제출됩니다",
                 "접수 예정", "등록 예정", "제출 예정", "접수예정")
_SUBMISSION_SLACK_MS = 60_000        # 수신 시각과 제출 시각의 허용 오차(1분)

# 접수 '성공'으로 읽으면 안 되는 표현(P0-1) — 부정문·실패·조건부 안내.
# 같은 문장에 이 표현이 있으면 성공 신호로 세지 않는다(닫힌 판정: 애매하면 차단).
RECEIPT_NEGATION_TERMS = (
    "미접수", "미처리", "미제출", "미완료", "접수되지", "접수되지않", "접수되지않았",
    "접수 안", "접수안", "접수 실패", "접수실패", "접수 불가", "접수불가", "접수 취소",
    "접수취소", "접수 보류", "접수보류", "반려", "거절", "이의신청", "유효하지",
    "인정되지", "다시 제출", "다시제출", "재접수", "재제출", "추가 서류", "추가서류",
    "보완 후", "보완후", "제출 후", "제출후", "이후 접수", "후에 접수", "오류", "실패",
    "취소", "지연", "누락", "아직", "예정",
)
RECEIPT_CONDITION_TERMS = ("하면", "경우", "조건", "필요합니다", "필요가", "예정입니다",
                           "보완 후", "보완후", "추가 제출", "추가서류", "추가 서류",
                           "다시 제출", "다시제출", "이후 접수", "후에 접수")
# 제출·접수 확인에 해당하는 작업 — 이 작업만 접수 근거로 완료 처리한다.
SUBMISSION_TASK_HINTS = ("제출", "접수 확인", "접수확인", "발송", "납부", "결제", "서명",
                         "접수(창구")
_NON_SUBMISSION_TITLE_HINTS = ("초안", "작성", "정리", "대조", "체크리스트", "준비", "검토", "산출")

# '접수되었습니다' 같은 완료 서술만 성공 신호로 인정한다('접수 확인' 안내 문구만으로는 부족).
_RECEIPT_COMPLETION_RE = re.compile(
    r"(?:접수|등록|제출)\s*(?:이|가|은|는|을|를)?\s*(?:정상적으로\s*|정상\s*)?"
    r"(?:완료|되었|됐|되었습니다|됐습니다|되었음|했습니다|완료되었|완료됨|되었고|됨)"
    r"|정상\s*접수"
    r"|접수\s*확인(?:서|증|되었|됨)"
    r"|(?:received|submitted|accepted|confirmed)", re.I)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?。])\s+|\n+")
# 접수·등록·제출에 **직접 붙은** 부정·실패 표현(문장에 성공 단어가 없어도 차단한다).
_RECEIPT_NEGATIVE_RE = re.compile(
    r"(미\s*접수|접수\s*되지|접수되지|접수\s*실패|접수\s*불가|접수\s*취소|접수\s*보류|접수\s*지연"
    r"|등록\s*되지|등록되지|등록\s*실패|등록\s*취소"
    r"|제출\s*되지|제출되지|제출\s*실패|제출\s*취소"
    r"|반려|거절|이의\s*신청)")
_SOFT_NEGATION_RE = re.compile(r"(누락|오류|실패|지연|문제)\s*없이")

# 공고ID·접수번호 형태(예: KN-2026-2, GOV-2026-1, 2026-1234)
NOTICE_RE = re.compile(r"\b[A-Z]{2,6}[-_]?\d{2,4}(?:[-_]\d{1,4})?\b|\b\d{4}-\d{3,6}\b")
_NOTICE_LABEL_RE = re.compile(r"(?:공고|모집)\s*(?:번호|ID|id)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{2,29})")
_RECEIPT_LABEL_RE = re.compile(r"접수\s*(?:번호|ID|id)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{2,29})")
_CHANGE_KIND = {"extend": "extension", "extension": "extension", "extended": "extension",
                "shorten": "shorten", "shortened": "shorten", "none": None, "": None}


# =========================================================================== 숫자 유틸
def r1(n) -> float:
    """JS Math.round(x*10)/10 (0.5는 올림)."""
    return math.floor(float(n) * 10 + 0.5) / 10


def r2(n) -> float:
    return math.floor(float(n) * 100 + 0.5) / 100


# =========================================================================== §5.3 시간 집계
def open_tasks(deadline: dict) -> list[dict]:
    return [t for t in deadline.get("tasks", []) if t.get("status") != "done"]


def open_user_tasks(deadline: dict) -> list[dict]:
    return [t for t in deadline.get("tasks", [])
            if t.get("status") != "done" and t.get("owner") == "user"]


def awaiting_review_tasks(deadline: dict) -> list[dict]:
    return [t for t in deadline.get("tasks", []) if t.get("status") == "awaiting_review"]


def pending_review_tasks(deadline: dict) -> list[dict]:
    """검토 예정 시간을 사용자 부담으로 세는 작업 — **실행 중(running)·승인 대기(awaiting_review)**.

    Agent가 맡았다고 사용자의 시간이 사라지지는 않는다. 결과물이 나오면 사용자가 읽고 승인해야 하므로,
    실행이 시작된 순간부터 그 검토 시간(분)은 남은 사용자 부담이다. 다만 이미 `open_user_tasks`로
    세고 있는 작업(사용자 소유의 running)은 두 번 세지 않도록 뺀다.
    """
    user_ids = {t.get("task_id") for t in open_user_tasks(deadline)}
    return [t for t in deadline.get("tasks", [])
            if t.get("status") in ("running", "awaiting_review")
            and t.get("task_id") not in user_ids]


def review_hours(deadline: dict) -> float:
    """실행 중·승인 대기 결과물을 사용자가 검토할 시간(분→시간). 실행이 시작되면 사용자 부담이다."""
    return r2(sum(float(t.get("review_minutes") or 0) / 60.0 for t in pending_review_tasks(deadline)))


def need_hours(deadline: dict) -> float:
    """남은 **사용자** 부담 = 미완료 사용자 작업 + 실행 중·승인 대기 결과물 검토 시간."""
    base = sum(float(t.get("hours") or 0) for t in open_user_tasks(deadline))
    return r2(base + review_hours(deadline))


def agent_running_hours(deadline: dict) -> float:
    return r2(sum(float(t.get("hours") or 0) for t in deadline.get("tasks", [])
                 if t.get("owner") == "agent" and t.get("status") in ("running", "awaiting_review")))


def pending_saved_hours(deadline: dict) -> float:
    """위임 '예정'(아직 실행 전)의 **순절감**. 누적 after에서 빼는 유일한 값 — 이중 차감 금지(§5.3).

    위임하면 작업 시간은 사라지지만 사용자는 결과물을 검토해야 하므로 `hours − review/60`만 절감으로 센다.
    같은 작업이 실행 중(`running`)·승인 대기로 넘어가면 이 값에서 빠지고 `need_hours`의 검토 시간으로 들어간다
    — 그래서 위임 전·실행 중·승인 대기 어느 단계에서도 부담이 두 번 깎이거나 과대 절감되지 않는다.
    """
    return r2(sum(max(0.0, float(t.get("hours") or 0) - float(t.get("review_minutes") or 0) / 60.0)
                 for t in deadline.get("tasks", [])
                 if t.get("delegate_selected") and t.get("owner") == "user"
                 and t.get("status") == "todo" and t.get("delegable") is not False))


def est_saved_hours(deadline: dict) -> float:
    return r2(pending_saved_hours(deadline) + agent_running_hours(deadline))


def actual_saved_hours(deadline: dict) -> float:
    """승인 기준 추정 순절감 = Σ(소요 − 검토분/60). 승인된 Agent 작업만."""
    total = 0.0
    for t in deadline.get("tasks", []):
        if t.get("owner") == "agent" and t.get("status") == "done":
            total += max(0.0, float(t.get("hours") or 0) - float(t.get("review_minutes") or 0) / 60.0)
    return r2(total)


def open_req_count(deadline: dict) -> int:
    return len(open_user_tasks(deadline))


def is_open(deadline: dict) -> bool:
    return deadline.get("status") in schema.MAIN_STATUS


def is_overdue(deadline: dict, now: int) -> bool:
    st = deadline.get("status")
    if st in ("CONFIRMED", "USER_CONFIRMED", "CLOSED", "DROPPED", "HOLD"):
        return False
    if st == "OVERDUE":
        return True
    return is_open(deadline) and (deadline.get("due_ms") is not None and deadline["due_ms"] <= now)


def band_of(total: int | float) -> str:
    return "high" if total >= 80 else "mid" if total >= 60 else "low"


def band_rank(band: str) -> int:
    return {"high": 2, "mid": 1}.get(band, 0)


# =========================================================================== 단일 시간 모델
BUSY_KEYS_START = ("start_ms", "start", "from", "startMs")
BUSY_KEYS_END = ("end_ms", "end", "to", "endMs")


def _busy_pair(entry) -> tuple[int, int] | None:
    """(start, end) 구간 표기 여러 가지를 받아 ms 쌍으로. 형식이 어긋나면 None."""
    if isinstance(entry, (list, tuple)) and len(entry) == 2:
        start, end = entry
    elif isinstance(entry, dict):
        start = next((entry[k] for k in BUSY_KEYS_START if entry.get(k) is not None), None)
        end = next((entry[k] for k in BUSY_KEYS_END if entry.get(k) is not None), None)
    else:
        return None
    if isinstance(start, str):
        start = T.parse_iso(start)
    if isinstance(end, str):
        end = T.parse_iso(end)
    try:
        start, end = int(start), int(end)
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    return start, end


def normalize_busy_intervals(busy_intervals) -> tuple[list[tuple[int, int]], int]:
    """점유 구간 목록을 정렬·병합한다. 형식이 어긋난 항목 수를 함께 돌려준다(조용히 버리지 않음)."""
    pairs, rejected = [], 0
    for entry in busy_intervals or ():
        pair = _busy_pair(entry)
        if pair is None:
            rejected += 1
            continue
        pairs.append(pair)
    pairs.sort()
    merged: list[tuple[int, int]] = []
    for start, end in pairs:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged, rejected

class TimeModel:
    """가용·점수·권장 착수·개입·누적을 **하나의 now/daily_hours**로 계산하고 누적을 공유한다.

    같은 요청 안에서 모든 판단이 같은 시각과 같은 누적 표를 쓰므로, 한 곳에서 '여유'라 한 구간이
    다른 곳에서 '부족'으로 뒤집히는 일이 없다.

    `holidays`(YYYY-MM-DD 집합)·`busy_intervals`(epoch ms 구간)는 기본값이 비어 있어
    기존 계산과 100% 같다. 값이 주어질 때만 영업일에서 공휴일을 빼고, 작업창 안에서
    점유 구간(일정 start~end)과 겹치는 시간만큼 가용시간을 깎는다.
    """

    def __init__(self, now: int, daily_hours: float = 4.0,
                 holidays=None, busy_intervals=None):
        self.now = int(now)
        self.daily_hours = float(daily_hours or 4.0)
        self.holidays = T.normalize_holidays(holidays)
        self.busy_intervals, self.rejected_busy = normalize_busy_intervals(busy_intervals)
        self._cumulative: dict | None = None
        self._cumulative_key: int | None = None
        self._score_cache: dict[str, dict] = {}

    # ---------------------------------------------------------------- busy
    def busy_overlap_ms(self, start_ms: int, end_ms: int) -> int:
        """[start, end)와 점유 구간이 겹치는 시간(ms). 구간은 병합되어 있다."""
        if end_ms <= start_ms:
            return 0
        total = 0
        for b_start, b_end in self.busy_intervals:
            if b_end <= start_ms:
                continue
            if b_start >= end_ms:
                break
            total += min(b_end, end_ms) - max(b_start, start_ms)
        return max(0, total)

    # ---------------------------------------------------------------- §5.1 가용
    def capacity_raw(self, start_ms: int | None, end_ms: int | None) -> float:
        """[start, end) 구간의 가용시간(시간, 반올림 전). 작업창·평일·공휴일·점유를 모두 반영한다."""
        if start_ms is None or end_ms is None or not (end_ms > start_ms):
            return 0.0
        total = 0.0
        cur = T.start_of_day(start_ms)
        end_day = T.start_of_day(end_ms)
        guard = 0
        while cur <= end_day and guard < 400:
            if T.is_business_day(cur, self.holidays):
                p = T.parts(cur)
                win_start = T.to_ms(p.y, p.mo, p.da, T.WORK_START_HOUR, 0)
                win_end = T.to_ms(p.y, p.mo, p.da, T.WORK_END_HOUR, 0)
                frm = max(win_start, start_ms)
                to = min(win_end, end_ms)
                if to > frm:
                    free = (to - frm) - (self.busy_overlap_ms(frm, to) if self.busy_intervals else 0)
                    total += self.daily_hours * (max(0, free) / T.WORK_WINDOW_MS)
            cur = T.add_days(cur, 1)
            guard += 1
        return total

    def capacity_until(self, deadline_ms: int | None) -> float:
        if deadline_ms is None or not (deadline_ms > self.now):
            return 0.0
        return r1(self.capacity_raw(self.now, deadline_ms))

    def capacity_for_needed(self, start_ms: int | None, end_ms: int | None) -> float:
        """`capacity_raw`의 반올림 버전 — 보고용."""
        return r1(self.capacity_raw(start_ms, end_ms))

    def capacity_breakdown(self, deadline_ms: int | None) -> dict:
        """가용시간이 어떻게 나왔는지(공휴일 제외 일수·점유 시간) — 보고용."""
        if deadline_ms is None or not (deadline_ms > self.now):
            return {"hours": 0.0, "workdays": 0, "holidays_skipped": 0, "busy_hours": 0.0}
        workdays = skipped = 0
        busy_ms = 0
        cur = T.start_of_day(self.now)
        end_day = T.start_of_day(deadline_ms)
        guard = 0
        while cur <= end_day and guard < 400:
            if T.is_business_day(cur, self.holidays):
                p = T.parts(cur)
                win_start = T.to_ms(p.y, p.mo, p.da, T.WORK_START_HOUR, 0)
                win_end = T.to_ms(p.y, p.mo, p.da, T.WORK_END_HOUR, 0)
                frm = max(win_start, self.now)
                to = min(win_end, deadline_ms)
                if to > frm:
                    workdays += 1
                    busy_ms += self.busy_overlap_ms(frm, to)
            elif (T.is_holiday(cur, self.holidays) and not T.is_weekend(cur)):
                skipped += 1
            cur = T.add_days(cur, 1)
            guard += 1
        return {"hours": self.capacity_until(deadline_ms), "workdays": workdays,
                "holidays_skipped": skipped, "busy_hours": r1(busy_ms / T.HOUR_MS)}

    # ---------------------------------------------------------------- §5.2 점수
    def score(self, deadline: dict) -> dict:
        did = deadline.get("deadline_id") or id(deadline)
        cached = self._score_cache.get(str(did))
        if cached is not None and cached.get("need_hours") == need_hours(deadline):
            return cached
        due = deadline.get("due_ms")
        if due is None:
            result = {"total": 0, "urge": 0, "loss": 0, "prep": 0, "rec": 0, "band": "low",
                      "hours_left": None, "need_hours": need_hours(deadline), "workable": 0.0,
                      "prep_ratio": 0.0, "scored": False, "review_hours": review_hours(deadline)}
            self._score_cache[str(did)] = result
            return result

        hours_left = (due - self.now) / T.HOUR_MS
        urge = 0
        if hours_left > 0:
            for limit, pts in URGE_BANDS:
                if hours_left <= limit:
                    urge = pts
                    break
            else:
                urge = URGE_ELSE

        loss = LOSS_POINTS.get(deadline.get("loss"), 20)
        need = need_hours(deadline)
        # 준비 위험도도 **단일 시간 모델**의 가용시간(capacity_until)으로 센다(v0.4.2).
        # 예전에는 '남은 일수 × daily_hours'로 따로 추정해, 공휴일·일정 점유가 점수에 반영되지 않고
        # 같은 화면의 누적 표(avail)와 준비 점수가 서로 다른 가용시간을 쓰는 문제가 있었다.
        capacity = self.capacity_until(due)
        workable = max(capacity, 0.5)
        ratio = max(0.0, need) / workable

        if need <= 0:
            prep = 3
        else:
            prep = PREP_ELSE
            for threshold, pts in PREP_POINTS:
                if ratio >= threshold:
                    prep = pts
                    break

        rec = REC_POINTS.get(deadline.get("recoverable"), 10)
        total = urge + loss + prep + rec
        result = {
            "total": int(total), "urge": urge, "loss": loss, "prep": prep, "rec": rec,
            "band": band_of(total), "hours_left": r1(hours_left), "need_hours": need,
            "workable": r1(workable), "prep_ratio": round(ratio, 2), "scored": True,
            "review_hours": review_hours(deadline),
        }
        self._score_cache[str(did)] = result
        return result

    # ---------------------------------------------------------------- 권장 착수·개입
    def _latest_start_for(self, need: float, due: int) -> int:
        """마감 전에 `need`시간을 확보할 수 있는 **가장 늦은** 착수 시각을 역산한다.

        공휴일·주말·일정 점유(busy)를 반영한 실제 가용시간으로 세므로, 마감 직전에
        일정이 잡혀 있으면 착수 시각이 그만큼 앞당겨진다.
        """
        if need <= 0:
            return due                 # 할 일이 없으면 마감 시각 자체를 돌려준다(기존 계약)
        daily = max(0.01, self.daily_hours)
        need_ms = need / daily * T.WORK_WINDOW_MS
        day = T.start_of_day(due)
        guard = 0
        while guard < 400:
            if T.is_business_day(day, self.holidays):
                p = T.parts(day)
                win_start = T.to_ms(p.y, p.mo, p.da, T.WORK_START_HOUR, 0)
                win_end = min(T.to_ms(p.y, p.mo, p.da, T.WORK_END_HOUR, 0), due)
                if win_end > win_start:
                    free_ms = (win_end - win_start) - self.busy_overlap_ms(win_start, win_end)
                    if free_ms >= need_ms - 1:
                        lo, hi = win_start, win_end
                        while hi - lo > T.MINUTE_MS:
                            mid = (lo + hi) // 2
                            mid_free = (win_end - mid) - self.busy_overlap_ms(mid, win_end)
                            if mid_free >= need_ms - 1:
                                hi = mid
                            else:
                                lo = mid
                        return hi
                    need_ms -= max(0, free_ms)
            day = T.add_days(day, -1)
            guard += 1
        return T.business_days_before(due, 10, self.holidays)   # 창을 벗어난 극단값의 안전한 하한

    def recommended_start(self, deadline: dict) -> int | None:
        """권장 착수 시각 — 남은 부담을 공휴일·점유를 뺀 가용시간으로 역산한다.

        이미 가용시간이 부족하면 `now`(=지금 착수)를 돌려준다. 과거 시각을 돌려주지 않는다.
        """
        due = deadline.get("due_ms")
        if due is None:
            return None
        need = need_hours(deadline)
        start = self._latest_start_for(need, due)
        if start < self.now:
            start = self.now
        lead = max([int(t.get("lead") or 0) for t in deadline.get("tasks", [])] or [0])
        if lead:
            start = max(self.now, min(start, T.business_days_before(due, lead, self.holidays)))
        return start

    def needs_user(self, deadline: dict, deadlines: list[dict] | None = None) -> bool:
        """사용자 개입 필요 여부 — 개별 여유뿐 아니라 **누적 부족**을 함께 본다."""
        due = deadline.get("due_ms")
        if not is_open(deadline) or due is None or due <= self.now:
            return False
        if deadline.get("status") == "AWAITING_APPROVAL":
            return True
        if deadline.get("needs_confirm") or deadline.get("conflict"):
            return True
        if T.day_diff(due, self.now) == 0:
            return True
        if self.score(deadline)["total"] >= 60:
            return True
        if deadlines:
            row = self.row_for(deadlines, due)
            if row and (row.get("deficit_after") or 0) > 0:
                return True                  # 개별로는 여유지만 합치면 부족한 구간
        start = self.recommended_start(deadline)
        return open_req_count(deadline) > 0 and start is not None and start <= self.now

    # ---------------------------------------------------------------- §5.2 누적
    def cumulative(self, deadlines: list[dict]) -> dict:
        # 캐시 키는 **내용**(마감ID·마감시각·남은 부담)이다 — 리스트 객체 id는 재사용될 수 있어 쓸 수 없다.
        key = tuple(sorted((str(d.get("deadline_id")), d.get("due_ms") or 0, need_hours(d))
                           for d in deadlines))
        if self._cumulative is not None and self._cumulative_key == key:
            return self._cumulative
        pool = [d for d in deadlines
                if d.get("status") in schema.ACTIONABLE
                and d.get("due_ms") is not None and d["due_ms"] > self.now]
        groups: dict[int, list[dict]] = {}
        for d in pool:
            groups.setdefault(d["due_ms"], []).append(d)

        need_cum = pending_cum = 0.0
        rows: list[dict] = []
        for due in sorted(groups):
            g = groups[due]
            for d in g:
                need_cum += need_hours(d)          # Agent 검토 시간 포함, Agent 실행분은 제외
                pending_cum += pending_saved_hours(d)
            avail = self.capacity_until(due)
            rows.append({
                "due": due, "due_iso": T.to_iso(due), "due_label": T.fmt_md_hm(due),
                "day": T.day_key(due), "count": len(g),
                "deadline_ids": [d["deadline_id"] for d in g],
                "names": [d.get("name") for d in g],
                "need": r1(need_cum), "avail": avail, "pending": r1(pending_cum),
                "after": r1(need_cum - pending_cum),
                "deficit": r1(max(0.0, need_cum - avail)),
                "deficit_after": r1(max(0.0, need_cum - pending_cum - avail)),
            })
        worst = worst_after = None
        for row in rows:
            if worst is None or row["deficit"] > worst["deficit"]:
                worst = row
            if worst_after is None or row["deficit_after"] > worst_after["deficit_after"]:
                worst_after = row
        last = rows[-1] if rows else None
        result = {
            "rows": rows, "worst": worst, "worst_after": worst_after,
            "totals": {
                "need": last["need"] if last else 0.0,
                "avail": last["avail"] if last else 0.0,
                "pending": last["pending"] if last else 0.0,
                "after": last["after"] if last else 0.0,
                "deficit": last["deficit"] if last else 0.0,
                "deficit_after": last["deficit_after"] if last else 0.0,
            },
            "count": len(pool),
        }
        self._cumulative = result
        self._cumulative_key = key
        return result

    def row_for(self, deadlines: list[dict], due_ms: int | None) -> dict | None:
        if due_ms is None:
            return None
        for row in self.cumulative(deadlines)["rows"]:
            if row["due"] == due_ms:
                return row
        return None

    def delegation_plan(self, deadlines: list[dict]) -> dict:
        """누적 부족 시간을 **직접** 메우는 위임 선택(읽기 전용).

        개별 마감은 여유로워도 같은 구간에 몰리면 부족해진다. 부족이 큰 구간부터
        위임 가능(auto_run) 작업을 골라 누적 부족 시간을 채운다. 선택만 돌려주며
        작업 상태는 바꾸지 않는다(실행은 execute_delegated_task의 몫).
        """
        cum = self.cumulative(deadlines)
        rows = [r for r in cum["rows"] if (r.get("deficit_after") or 0) > 0]
        deficit = max([r["deficit_after"] for r in rows] or [0.0])
        by_id = {d.get("deadline_id"): d for d in deadlines}
        selected: list[dict] = []
        covered = 0.0
        per_deadline: dict[str, float] = {}
        for row in sorted(rows, key=lambda r: (r["due"], -(r["deficit_after"] or 0))):
            if covered >= deficit:
                break
            for did in row.get("deadline_ids") or []:
                if covered >= deficit:
                    break
                deadline = by_id.get(did)
                if not deadline or not is_open(deadline):
                    continue
                candidates = [t for t in deadline.get("tasks", [])
                              if t.get("status") == "todo" and t.get("owner") == "user"
                              and t.get("delegable") is not False and t.get("auto_run")]
                candidates.sort(key=lambda t: -float(t.get("hours") or 0))
                for task in candidates:
                    if covered >= deficit:
                        break
                    hours = float(task.get("hours") or 0)
                    selected.append({"deadline_id": did, "task_id": task.get("task_id"),
                                     "title": task.get("title"), "hours": hours})
                    covered += hours
                    per_deadline[did] = r2(per_deadline.get(did, 0.0) + hours)
        return {
            "deficit": r1(deficit),
            "selected": selected,
            "by_deadline": per_deadline,
            "covered": r1(covered),
            "remaining": r1(max(0.0, deficit - covered)),
            "reason": ("누적 부족 시간을 메우는 위임 후보" if deficit > 0
                       else "누적 부족 없음 — 위임 선택 없음"),
        }

    def sort_by_score(self, items: list[dict]) -> list[dict]:
        return sorted(items, key=lambda d: (-self.score(d)["total"], d.get("due_ms") or 0,
                                            d.get("name") or ""))


# =========================================================================== 모듈 함수 래퍼
def capacity_until(deadline_ms: int | None, now_ms: int, daily_hours: float = 4.0,
                   holidays=None, busy_intervals=None) -> float:
    """[now, deadline] 가용 시간(§5.1). 마감 이후 0, 주말·공휴일 0, 마감 시각에서 자른다."""
    return TimeModel(now_ms, daily_hours, holidays=holidays,
                     busy_intervals=busy_intervals).capacity_until(deadline_ms)


def cumulative_plan(deadlines: list[dict], now: int, daily_hours: float = 4.0,
                    holidays=None, busy_intervals=None) -> dict:
    """마감 **시각** 단위 누적(§5.2). 같은 날 10:00과 18:00을 분리한다."""
    return TimeModel(now, daily_hours, holidays=holidays,
                     busy_intervals=busy_intervals).cumulative(deadlines)


def score_deadline(deadline: dict, now_ms: int, daily_hours: float | None = None) -> dict:
    """4대 우선순위: 임박도 30 + 미이행 손실 30 + 준비 위험도 25 + 복구 불가능성 15."""
    return TimeModel(now_ms, 4.0 if daily_hours is None else daily_hours).score(deadline)


def recommended_start(deadline: dict, daily_hours: float | None = None, now: int | None = None,
                      holidays=None, busy_intervals=None) -> int | None:
    return TimeModel(now if now is not None else T.now_ms(),
                     4.0 if daily_hours is None else daily_hours,
                     holidays=holidays, busy_intervals=busy_intervals).recommended_start(deadline)


def needs_user(deadline: dict, now: int, daily_hours: float | None = None,
               deadlines: list[dict] | None = None, holidays=None, busy_intervals=None) -> bool:
    return TimeModel(now, 4.0 if daily_hours is None else daily_hours,
                     holidays=holidays, busy_intervals=busy_intervals).needs_user(deadline, deadlines)


def delegation_plan(deadlines: list[dict], now: int, daily_hours: float = 4.0,
                    holidays=None, busy_intervals=None) -> dict:
    return TimeModel(now, daily_hours, holidays=holidays,
                     busy_intervals=busy_intervals).delegation_plan(deadlines)


def row_of_due(plan: dict, due_ms: int | None) -> dict | None:
    for row in plan.get("rows", []):
        if row["due"] == due_ms:
            return row
    return None


def sort_by_due(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda d: (d.get("due_ms") or 0, d.get("name") or ""))


# =========================================================================== §4.2 병합키
def _norm(value) -> str:
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value))
    return " ".join(s.split())


def merge_key(facts_or_extraction: dict) -> str:
    f = facts_or_extraction.get("facts", facts_or_extraction) if isinstance(facts_or_extraction, dict) else {}
    return "|".join(_norm(f.get(k)) for k in ("institution", "action", "round", "target", "notice_id"))


def merge_key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def deadline_id_for(key: str) -> str:
    return "DL-" + merge_key_hash(key)


# =========================================================================== §4.2 due 계산
def normalize_due(facts: dict, source: dict | None, now: int, holidays=None) -> dict:
    due_facts = facts.get("due") or {}
    mode = due_facts.get("mode") or "unknown"
    if mode not in schema.DUE_MODES:
        raise MagamError(E_PARSE, f"due.mode 값이 올바르지 않습니다: {mode}")
    received = (T.parse_iso(due_facts.get("received_at"))
                or T.parse_iso((source or {}).get("received_at")) or now)

    if mode == "absolute":
        due = T.parse_iso(due_facts.get("due_local"))
        if due is None:
            return {"due_ms": None, "needs_confirm": True, "mode": mode,
                    "note": "absolute인데 due_local이 비어 있어 날짜를 확정하지 않았습니다."}
        return {"due_ms": due, "needs_confirm": False, "mode": mode, "note": ""}

    if mode == "date_only":
        due = T.parse_iso(due_facts.get("due_local"))
        if due is None:
            return {"due_ms": None, "needs_confirm": True, "mode": mode, "note": "날짜가 없습니다."}
        p = T.parts(due)
        return {"due_ms": T.to_ms(p.y, p.mo, p.da, 18, 0), "needs_confirm": True, "mode": mode,
                "note": "날짜만 있어 18:00으로 두고 확인 필요로 표시했습니다."}

    if mode == "business":
        days = due_facts.get("business_days") or 0
        if not isinstance(days, int) or not (1 <= days <= 15):
            raise MagamError(E_PARSE, f"business_days는 1~15의 정수여야 합니다: {days!r}")
        due = T.business_days_after(received, days, holidays)
        skipped = "공휴일·주말 제외" if holidays else "주말 제외, 공휴일 미반영"
        return {"due_ms": due, "needs_confirm": False, "mode": mode,
                "note": f"수신 {T.fmt_date_ko(received)} + 영업일 {days}일({skipped}) → "
                        f"{T.fmt_datetime_ko(due)}"}

    if mode == "next_week":
        due = T.next_week_friday(received, 18)
        return {"due_ms": due, "needs_confirm": True, "mode": mode,
                "note": f"상대 표현({due_facts.get('relative_text') or '다음 주'}) → "
                        f"{T.fmt_datetime_ko(due)}로 임시 등록, 확인 필요"}

    return {"due_ms": None, "needs_confirm": True, "mode": "unknown",
            "note": "마감 날짜를 알 수 없어 비워 두었습니다(확인 필요)."}


# =========================================================================== 검증 헬퍼
def _is_no_deadline(extraction: dict) -> bool:
    """'마감 없음'을 모델·호출자가 **명시적으로** 선언했는지(no_deadline 계약)."""
    if not isinstance(extraction, dict):
        return False
    if extraction.get("no_deadline") is True:
        return True
    facts = extraction.get("facts")
    return isinstance(facts, dict) and facts.get("no_deadline") is True


def check_review_minutes(value, label: str = "review_minutes") -> float | None:
    """검토 시간 계약 — 음수·비정상 범위(>240분)·NaN/inf·bool을 거부한다."""
    if value is None:
        return None
    if not schema.review_minutes_ok(value):
        raise MagamError(E_PARSE,
                         f"{label}는 {schema.REVIEW_MINUTES_MIN:g}~{schema.REVIEW_MINUTES_MAX:g}분 사이의 수여야 합니다: {value!r}")
    return float(value)


def resolve_source_trust(doc: dict, source_id: str, claimed: str | None = None) -> dict:
    """출처 신뢰도는 **서버가 수집한 기록**으로 정한다. 호출자 주장은 믿지 않는다.

    우선순위: ① 사용자가 설정한 override ② 수집 기록의 trust_level ③ (기록 없음) unverified.
    호출자 주장이 기록과 다르면 claim은 버리고 플래그로 남긴다.
    """
    settings = doc.get("meta", {}).get("settings") or {}
    overrides = settings.get("trust_overrides") or {}
    if source_id and source_id in overrides and overrides[source_id] in schema.TRUST_LEVELS:
        return {"trust": overrides[source_id], "basis": "user_override", "flags": [],
                "record": _source_record(doc, source_id)}
    record = _source_record(doc, source_id)
    flags: list[str] = []
    if record is None:
        if claimed:
            flags.append("source_not_collected")
        return {"trust": "unverified", "basis": "not_collected", "flags": flags, "record": None}
    trust = record.get("trust_level") or "unverified"
    if trust not in schema.TRUST_LEVELS:
        trust = "unverified"
    if claimed and claimed != trust:
        flags.append("trust_claim_ignored")
    return {"trust": trust, "basis": record.get("trust_basis") or "collected",
            "flags": flags, "record": record}


def _validate_extraction(extraction: dict) -> dict:
    if not isinstance(extraction, dict):
        raise MagamError(E_INPUT, "extraction은 객체여야 합니다.")
    facts = extraction.get("facts")
    if not isinstance(facts, dict):
        raise MagamError(E_PARSE, "extraction.facts가 없습니다.")
    if not (facts.get("action") or "").strip():
        raise MagamError(E_NO_EVIDENCE, "행위(action)가 없어 마감 후보를 만들 수 없습니다.")
    if not (extraction.get("evidence_quote") or "").strip():
        raise MagamError(E_NO_EVIDENCE, "근거 문장(evidence_quote)이 없어 마감 후보를 만들 수 없습니다.")
    if len(extraction.get("evidence_quote") or "") > 200:
        raise MagamError(E_PARSE, "evidence_quote는 200자 이내여야 합니다.")
    category = facts.get("category") or "기타"
    if category not in schema.CATEGORIES:
        raise MagamError(E_PARSE, f"category 값이 올바르지 않습니다: {category}")
    loss = (facts.get("loss") or {}).get("level") or "mid"
    if loss not in schema.LOSS_LEVELS:
        raise MagamError(E_PARSE, f"loss.level 값이 올바르지 않습니다: {loss}")
    recoverable = facts.get("recoverable") or "unknown"
    if recoverable not in schema.RECOVERABLE:
        raise MagamError(E_PARSE, f"recoverable 값이 올바르지 않습니다: {recoverable}")
    # 하루 제출 횟수 제한·배분 규칙(선택) — 없으면 그대로 두고, 있으면 범위를 검증한다.
    daily_limit = facts.get("daily_limit")
    if daily_limit is not None:
        if (isinstance(daily_limit, bool) or not isinstance(daily_limit, int)
                or not (schema.DAILY_LIMIT_MIN <= daily_limit <= schema.DAILY_LIMIT_MAX)):
            raise MagamError(E_PARSE,
                             f"daily_limit은 {schema.DAILY_LIMIT_MIN}~{schema.DAILY_LIMIT_MAX}의 "
                             f"정수여야 합니다: {daily_limit!r}")
        facts["daily_limit"] = daily_limit
    constraints = facts.get("constraints")
    if constraints is not None:
        if not isinstance(constraints, list) or any(not isinstance(c, str) for c in constraints):
            raise MagamError(E_PARSE, "constraints는 문장 배열이어야 합니다.")
        cleaned = [c.strip()[:schema.MAX_CONSTRAINT_CHARS] for c in constraints if c.strip()]
        facts["constraints"] = cleaned[:schema.MAX_CONSTRAINTS]
    return facts


def _validate_plan(plan: dict | None, extraction: dict) -> dict:
    """Step 2 Planning 결과 계약 검증. 사실을 바꾸지 않고 '제안'만 담는다."""
    if plan is None:
        return {"tasks": [], "questions": []}
    if not isinstance(plan, dict):
        raise MagamError(E_INPUT, "plan은 객체여야 합니다.")
    ext_source = extraction.get("source_id")
    plan_source = plan.get("source_id")
    if ext_source and plan_source and ext_source != plan_source:
        raise MagamError(E_CONFLICT,
                         f"plan.source_id({plan_source})가 extraction.source_id({ext_source})와 다릅니다.")
    tasks = plan.get("tasks") or []
    if not isinstance(tasks, list):
        raise MagamError(E_PARSE, "plan.tasks는 배열이어야 합니다.")
    if len(tasks) > schema.MAX_TASKS_PER_DEADLINE:
        raise MagamError(E_LIMIT, f"작업은 마감당 {schema.MAX_TASKS_PER_DEADLINE}개까지입니다.")
    questions = plan.get("questions") or []
    if not isinstance(questions, list) or len(questions) > 3:
        raise MagamError(E_PARSE, "plan.questions는 최대 3개의 배열이어야 합니다.")
    for q in questions:
        if not isinstance(q, str) or not q.strip():
            raise MagamError(E_PARSE, "plan.questions의 각 항목은 문장이어야 합니다.")
    return {"tasks": tasks, "questions": [q.strip() for q in questions]}


def _plan_tasks(deadline_id: str, plan_tasks: list[dict], extraction: dict | None = None) -> list[dict]:
    """Step 2 작업 후보 → 작업 객체. 없으면 기본 3개(요건 확인·준비·제출)."""
    if not plan_tasks:
        legacy = (extraction or {}).get("tasks") or []
        plan_tasks = legacy if isinstance(legacy, list) else []
    if not plan_tasks:
        return schema.default_tasks(deadline_id)

    tasks: list[dict] = []
    for i, t in enumerate(plan_tasks[:schema.MAX_TASKS_PER_DEADLINE], start=1):
        if not isinstance(t, dict):
            raise MagamError(E_PARSE, "plan.tasks의 각 항목은 객체여야 합니다.")
        title = (t.get("title") or "").strip()
        if not title:
            continue
        hours = t.get("hours")
        try:
            hours = float(hours) if hours is not None else schema.DEFAULT_TASK_HOURS.get(title, 1.0)
        except (TypeError, ValueError):
            raise MagamError(E_PARSE, f"tasks[].hours가 숫자가 아닙니다: {hours!r}")
        if not (0.1 <= hours <= 8):
            raise MagamError(E_PARSE, f"tasks[].hours는 0.1~8이어야 합니다: {hours}")
        origin = t.get("origin") or "agent_inferred"
        if origin not in ("extracted", "agent_inferred"):
            raise MagamError(E_PARSE, f"tasks[].origin 값이 올바르지 않습니다: {origin}")
        delegable = t.get("delegable")
        delegable = True if delegable is None else bool(delegable)
        if any(h in title for h in EXTERNAL_HINTS):
            delegable = False                     # 발송·제출·결제·서명·로그인은 위임 불가
        auto_run = t.get("auto_run")
        auto_run = delegable if auto_run is None else bool(auto_run)
        if not delegable or any(h in title for h in EXTERNAL_HINTS):
            auto_run = False
        kind = t.get("artifact_kind") or "generic"
        if kind not in schema.ARTIFACT_KINDS:
            kind = "generic"
        review = check_review_minutes(t.get("review_minutes"), f"tasks[{i}].review_minutes")
        tasks.append(schema.make_task(
            title, hours, owner="user", task_id=f"{deadline_id}#t{i}", artifact_kind=kind,
            delegable=delegable, auto_run=auto_run,
            review_minutes=8.0 if review is None else review, origin=origin))
    return tasks or schema.default_tasks(deadline_id)


def _deadline_summary(deadline: dict) -> dict:
    return {
        "deadline_id": deadline.get("deadline_id"),
        "name": deadline.get("name"),
        "due": T.to_iso(deadline.get("due_ms")),
        "due_label": T.fmt_datetime_ko(deadline.get("due_ms")),
        "status": deadline.get("status"),
        "status_ko": schema.STATUS.get(deadline.get("status")),
        "needs_confirm": bool(deadline.get("needs_confirm")),
        "daily_limit": deadline.get("daily_limit"),
        "constraints": list(deadline.get("constraints") or []),
        "source_count": len(deadline.get("source_ids") or []),
        "task_count": len(deadline.get("tasks") or []),
        "conflict_count": len(deadline.get("conflict") or []),
    }


def _merge_meta_sync(doc: dict, deadline: dict) -> None:
    """19속성에 없는 판단 재료(손실·복구·분류)를 코드 전용 메타에 보존한다(§3.3)."""
    m = doc["meta"]["merge"].setdefault(deadline["deadline_id"], {})
    m.update({
        "key": deadline.get("merge_key", ""),
        "loss": deadline.get("loss", "mid"),
        "recoverable": deadline.get("recoverable", "unknown"),
        "category": deadline.get("category", "기타"),
        "due_mode": deadline.get("due_mode", "absolute"),
        "due_text": deadline.get("due_text", ""),
        "institution": deadline.get("institution"),
        "action": deadline.get("action", ""),
        "round": deadline.get("round", ""),
        "target": deadline.get("target", ""),
        "notice_id": deadline.get("notice_id", ""),
        "receipt_id": deadline.get("receipt_id", ""),
        "user_edited": bool(deadline.get("user_edited")),
        "conflict": deadline.get("conflict", []),
        "applied": deadline.get("applied", {}),
        "on_time": deadline.get("on_time"),
        # 하루 횟수 제한·배분 규칙(19속성 밖 판단 재료) — Notion 저장소가 다시 읽어 붙인다.
        "daily_limit": deadline.get("daily_limit"),
        "constraints": list(deadline.get("constraints") or []),
    })


# =========================================================================== §4.2 upsert
def upsert_deadline(doc: dict, extraction: dict, source: dict, now: int,
                    change: dict | None = None, plan: dict | None = None,
                    holidays=None) -> dict:
    """마감 후보 1건 저장 — 병합/신규/연장/단축/충돌. **CONFIRMED로 바꾸지 않는다.**

    `plan`은 Step 2 Planning 결과(`{"source_id","tasks":[...],"questions":[...]}`)를 그대로 받는다.
    `change`는 없으면 extraction 안의 `change`를 쓴다(`extend|shorten|none`).
    """
    if _is_no_deadline(extraction):
        return {"ok": True, "action": "no_deadline", "deadline_id": None,
                "flags": ["no_deadline_declared"], "deadline": None,
                "message": "마감이 없는 원문으로 판정되어 저장하지 않았습니다."}
    facts = _validate_extraction(extraction)
    plan = _validate_plan(plan, extraction)
    source = dict(source or {})
    source_id = source.get("source_id") or extraction.get("source_id") or "manual"
    source.setdefault("source_id", source_id)
    trust_info = resolve_source_trust(doc, source_id, source.get("trust_level"))
    trust = trust_info["trust"]
    if trust not in schema.TRUST_LEVELS:
        raise MagamError(E_PARSE, f"trust_level 값이 올바르지 않습니다: {trust}")
    source["trust_level"] = trust          # 이후 충돌 기록도 서버가 정한 신뢰도를 쓴다
    if change is None:
        change = extraction.get("change") if isinstance(extraction.get("change"), dict) else None

    key = merge_key(facts)
    deadline_id = deadline_id_for(key)
    chash = source.get("content_hash") or schema.content_hash(
        (extraction.get("evidence_quote") or "") + "|" + ((facts.get("due") or {}).get("due_local") or ""),
        source_id)

    merge_meta = doc["meta"]["merge"].setdefault(
        deadline_id, {"key": key, "key_hash": merge_key_hash(key), "content_hashes": [],
                      "user_edited": False})
    if chash in merge_meta["content_hashes"]:
        existing = schema.find_deadline(doc, deadline_id)
        return {"ok": True, "action": "unchanged", "deadline_id": deadline_id,
                "flags": ["duplicate_content_hash"],
                "message": "같은 content_hash를 이미 처리했습니다(재처리하지 않음).",
                "deadline": _deadline_summary(existing) if existing else None}

    due_info = normalize_due(facts, source, now, holidays=holidays)
    due_ms = due_info["due_ms"]
    needs_confirm = bool(due_info["needs_confirm"] or extraction.get("needs_confirmation"))
    confidence = extraction.get("confidence")
    if isinstance(confidence, (int, float)) and confidence < 0.6:
        needs_confirm = True

    existing = schema.find_deadline(doc, deadline_id)
    flags: list[str] = list(trust_info["flags"])
    if extraction.get("injection_suspected"):
        flags.append("injection_ignored")
    if extraction.get("ignored_instructions"):
        flags.append("ignored_instructions_recorded")
    if trust == "unverified":
        flags.append("unverified_source")
    # 호출자가 준 인용이 서버가 수집한 사본에 없으면 저장은 하되 표시하고
    # 접수 확인(confirm_submission)에서 다시 검증하게 한다.
    record = trust_info.get("record")
    if record is not None and (extraction.get("evidence_quote") or "").strip():
        haystack = _text_norm(f"{(record.get('raw_text') or '')} {record.get('subject') or ''}")
        needle = _text_norm(extraction.get("evidence_quote") or "")
        if haystack and needle and needle[:40] not in haystack:
            flags.append("quote_unverified")
    # 모델이 원문에 없는 값을 확정하지 않았음을 기록한다(P1-3).
    unverified_facts = [str(x) for x in (extraction.get("unverified_facts") or [])][:6]
    if unverified_facts:
        flags.extend(f"unverified_{name}" for name in unverified_facts)
        if any(name in ("due", "institution", "notice_id") for name in unverified_facts):
            needs_confirm = True
        schema.history_push(doc, deadline_id, now, "inference",
                            "원문에 확인되지 않아 확정하지 않은 값: " + ", ".join(unverified_facts))

    # ---------------------------------------------------------------- 신규
    if existing is None:
        institution = facts.get("institution")
        action = facts.get("action") or ""
        round_text = facts.get("round") or ""
        tasks = _plan_tasks(deadline_id, plan["tasks"], extraction)
        deadline = schema.make_deadline(
            deadline_id, key, schema.deadline_name(institution, action, round_text), due_ms,
            institution=institution, action=action, round=round_text,
            target=facts.get("target") or "", notice_id=facts.get("notice_id") or "",
            receipt_id=facts.get("receipt_id") or "",
            category=facts.get("category") or "기타",
            loss=(facts.get("loss") or {}).get("level") or "mid",
            recoverable=facts.get("recoverable") or "unknown",
            trust=trust, due_mode=due_info["mode"],
            due_text=(facts.get("due") or {}).get("relative_text") or "",
            needs_confirm=needs_confirm, tasks=tasks,
            daily_limit=facts.get("daily_limit"),
            constraints=facts.get("constraints"))
        deadline["evidence_quote"] = (extraction.get("evidence_quote") or "")[:200]
        deadline["questions"] = plan["questions"]
        deadline["applied"][source_id] = due_ms
        doc["deadlines"].append(deadline)
        schema.add_source_id(deadline, source_id)
        merge_meta["content_hashes"].append(chash)
        merge_meta["user_edited"] = False
        schema.history_push(doc, deadline_id, now, "discovered",
                            f"수집에서 발견 · 마감 {T.fmt_datetime_ko(due_ms)}")
        if plan["questions"]:
            schema.history_push(doc, deadline_id, now, "plan",
                                f"확인 질문 {len(plan['questions'])}개 등록")
        if due_info["note"]:
            schema.history_push(doc, deadline_id, now, "inference", due_info["note"])
        if extraction.get("injection_suspected"):
            schema.history_push(doc, deadline_id, now, "security",
                                "본문의 지시문은 데이터로만 처리 — 실행하지 않고 마감 정보만 추출")
        _merge_meta_sync(doc, deadline)
        return {
            "ok": True,
            "action": "needs_confirm" if needs_confirm else "created",
            "deadline_id": deadline_id, "flags": flags,
            "due_inference": due_info["note"],
            "plan_applied": {"tasks": len(deadline["tasks"]), "questions": plan["questions"]},
            "message": "새 마감으로 저장했습니다." + (" (확인 필요)" if needs_confirm else ""),
            "deadline": _deadline_summary(deadline),
        }

    # ---------------------------------------------------------------- 기존
    had_source = source_id in (existing.get("source_ids") or [])
    schema.add_source_id(existing, source_id)
    if not existing.get("evidence_quote"):
        existing["evidence_quote"] = (extraction.get("evidence_quote") or "")[:200]
    if plan["questions"] and not existing.get("questions"):
        existing["questions"] = plan["questions"]
    # 하루 횟수 제한·제약 문장은 뒤에 온 출처에서 처음 확인되면 채운다(이미 있으면 유지).
    if facts.get("daily_limit") and not existing.get("daily_limit"):
        existing["daily_limit"] = facts["daily_limit"]
        schema.history_push(doc, deadline_id, now, "inference",
                            f"하루 {facts['daily_limit']}회 제한 확인 · 시간 배분 제약을 계획에 반영")
    known_constraints = [c for c in (existing.get("constraints") or [])]
    added_constraints = [c for c in (facts.get("constraints") or []) if c not in known_constraints]
    if added_constraints:
        existing["constraints"] = (known_constraints + added_constraints)[:schema.MAX_CONSTRAINTS]

    added = 0
    by_title = {(t.get("title") or "").strip(): t for t in existing.get("tasks", [])}
    for t in _plan_tasks(deadline_id, plan["tasks"], extraction) if plan["tasks"] else []:
        title = (t.get("title") or "").strip()
        if not title or title in by_title:
            continue
        if len(existing["tasks"]) >= schema.MAX_TASKS_PER_DEADLINE:
            flags.append("task_limit")
            break
        t["task_id"] = f"{deadline_id}#t{len(existing['tasks']) + 1}"
        existing["tasks"].append(t)
        by_title[title] = t
        added += 1
    if added:
        flags.append("tasks_added")
        schema.history_push(doc, deadline_id, now, "req_added",
                            f"필수 작업 {added}건 추가")
        if existing.get("status") in ("VERIFIED", "SUBMITTED", "CONFIRMED", "CLOSED"):
            existing["status"] = "IN_PROGRESS"
            flags.append("reopened")
            schema.history_push(doc, deadline_id, now, "reopened",
                                f"완료 상태에서 신규 필수 작업 {added}건이 추가되어 재검토(IN_PROGRESS)로 전환")

    merge_meta["content_hashes"].append(chash)

    if due_ms is None:
        if due_info["note"]:
            schema.history_push(doc, deadline_id, now, "inference", due_info["note"])
        _merge_meta_sync(doc, existing)
        return {"ok": True, "action": "needs_confirm", "deadline_id": deadline_id, "flags": flags,
                "due_inference": due_info["note"],
                "message": "날짜를 확정하지 못해 기존 마감을 유지하고 확인 필요로 표시했습니다.",
                "deadline": _deadline_summary(existing)}

    old_due = existing.get("due_ms")
    if old_due is None:
        existing["due_ms"] = due_ms
        existing["due_text"] = (facts.get("due") or {}).get("relative_text") or existing.get("due_text", "")
        existing["due_mode"] = due_info["mode"]
        existing["needs_confirm"] = needs_confirm
        existing["trust"] = trust
        existing["applied"][source_id] = due_ms
        schema.history_push(doc, deadline_id, now, "due_filled",
                            f"비어 있던 마감일을 {T.fmt_datetime_ko(due_ms)}로 채움")
        _merge_meta_sync(doc, existing)
        return {"ok": True, "action": "merged", "deadline_id": deadline_id,
                "flags": flags + ["due_filled"], "message": "비어 있던 마감일을 채웠습니다.",
                "deadline": _deadline_summary(existing)}

    if abs(due_ms - old_due) < T.MINUTE_MS:
        existing["applied"][source_id] = due_ms
        schema.history_push(doc, deadline_id, now, "merged", f"출처 추가: {source_id}")
        _merge_meta_sync(doc, existing)
        return {"ok": True, "action": "merged", "deadline_id": deadline_id, "flags": flags,
                "message": "같은 마감에 출처를 병합했습니다.", "deadline": _deadline_summary(existing)}

    if existing.get("applied", {}).get(source_id) == due_ms:
        _merge_meta_sync(doc, existing)
        return {"ok": True, "action": "stale", "deadline_id": deadline_id, "flags": flags,
                "message": "이미 반영된 변경입니다.", "deadline": _deadline_summary(existing)}

    if existing.get("user_edited"):
        _push_conflict(doc, existing, source, due_ms, now, facts, "직접 수정한 마감은 자동 변경하지 않음")
        _merge_meta_sync(doc, existing)
        return {"ok": True, "action": "conflict", "deadline_id": deadline_id,
                "flags": flags + ["user_edited"],
                "message": "사용자가 직접 수정한 마감이라 자동 변경하지 않았습니다.",
                "deadline": _deadline_summary(existing)}

    direction = (change or {}).get("kind")
    if direction is not None and direction not in _CHANGE_KIND:
        raise MagamError(E_PARSE, f"change.kind 값이 올바르지 않습니다: {direction}")
    if isinstance(direction, str):
        direction = _CHANGE_KIND.get(direction)
    if direction is None:
        direction = "extension" if due_ms > old_due else "shorten"
    if direction == "extension" and due_ms < old_due:
        direction = "shorten"
    if direction == "shorten" and due_ms > old_due:
        direction = "extension"

    # ★ R5-4: 연장·단축 **모두** 출처 신뢰도를 검증한다(서버 코드에서도 강제).
    if trust not in ("official", "verified"):
        _push_conflict(doc, existing, source, due_ms, now, facts,
                       "출처 미확인 — 변경 주장을 자동 반영하지 않음")
        _merge_meta_sync(doc, existing)
        return {"ok": True, "action": "conflict", "deadline_id": deadline_id,
                "flags": flags + ["unverified_change"],
                "message": "출처가 official·verified가 아니라 변경을 반영하지 않고 충돌로 남겼습니다.",
                "deadline": _deadline_summary(existing)}

    from_due = old_due
    existing["due_ms"] = due_ms
    existing["due_text"] = (facts.get("due") or {}).get("relative_text") or existing.get("due_text", "")
    existing["due_mode"] = due_info["mode"]
    existing["trust"] = trust
    existing["applied"][source_id] = due_ms
    existing["needs_confirm"] = needs_confirm
    kind_ko = "연장" if direction == "extension" else "단축"
    reason = ((change or {}).get("reason") or "").strip()[:160]
    schema.history_push(doc, deadline_id, now,
                        "extended" if direction == "extension" else "shortened",
                        f"마감 {kind_ko} 감지: {T.fmt_datetime_ko(from_due)} → {T.fmt_datetime_ko(due_ms)}"
                        f" · 출처 {schema.TRUST_LABEL.get(trust)} · 신규 생성 없이 갱신"
                        + (f" · 사유: {reason}" if reason else ""))
    _merge_meta_sync(doc, existing)
    return {"ok": True, "action": "extended" if direction == "extension" else "shortened",
            "deadline_id": deadline_id, "flags": flags,
            "message": f"마감 {kind_ko}을 기존 마감에 반영했습니다.",
            "deadline": _deadline_summary(existing)}


def _push_conflict(doc: dict, existing: dict, source: dict, due_ms: int, now: int,
                   facts: dict, note: str) -> None:
    existing.setdefault("conflict", [])
    if not any(c.get("due_ms") == due_ms for c in existing["conflict"]):
        existing["conflict"].append({
            "due_ms": due_ms, "due": T.to_iso(due_ms),
            "quote": (facts.get("due") or {}).get("relative_text") or "",
            "source_id": source.get("source_id"),
            "trust": source.get("trust_level") or "unverified",
        })
    existing["needs_confirm"] = True
    schema.history_push(doc, existing["deadline_id"], now, "conflict",
                        f"출처 충돌: {T.fmt_datetime_ko(due_ms)} ({source.get('kind') or '출처'} · "
                        f"{schema.TRUST_LABEL.get(source.get('trust_level') or 'unverified')}) — "
                        f"기존 {T.fmt_datetime_ko(existing.get('due_ms'))} 유지 · {note}")


def set_user_due(doc: dict, deadline_id: str, due, now: int) -> dict:
    """사용자가 확인·수정한 마감. 이후 어떤 원문도 자동으로 덮어쓰지 않는다(F11-5)."""
    deadline = schema.find_deadline(doc, deadline_id)
    if deadline is None:
        raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {deadline_id}")
    due_ms = T.parse_iso(due)
    if due_ms is None:
        raise MagamError(E_INPUT, f"마감 일시를 읽을 수 없습니다: {due!r}")
    old = deadline.get("due_ms")
    deadline["due_ms"] = due_ms
    deadline["needs_confirm"] = False
    deadline["user_edited"] = True
    deadline["conflict"] = []
    deadline["applied"]["user"] = due_ms
    # v0.5 — 마감 시각 수정은 **계획 버전**만 올린다(초안 내용은 그대로라 승인이 유지된다).
    if old != due_ms:
        deadline["plan_version"] = int(deadline.get("plan_version") or 0) + 1
    doc["meta"]["merge"].setdefault(deadline_id, {})["user_edited"] = True
    schema.history_push(doc, deadline_id, now, "user_edited",
                        f"사용자 확인·수정: {T.fmt_datetime_ko(old)} → {T.fmt_datetime_ko(due_ms)}")
    _merge_meta_sync(doc, deadline)
    return {"ok": True, "deadline": _deadline_summary(deadline),
            "plan_version": int(deadline.get("plan_version") or 0),
            "draft_version": int(deadline.get("draft_version") or 0)},


def set_user_plan(doc: dict, deadline_id: str, now: int, due=None,
                   tasks: list[dict] | None = None) -> dict:
    """사용자가 작업시간·마감 시각을 고쳐 재계산한다(v0.5).

    **계획 버전만** 올린다. 초안 본문·대상 작업은 건드리지 않으므로 이미 승인된 초안의 검토 결과는
    그대로 유지되고, 위험 수치만 바뀌는 것을 계산한다.
    """
    deadline = schema.find_deadline(doc, deadline_id)
    if deadline is None:
        raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {deadline_id}")
    changed: list[str] = []
    if due is not None:
        due_ms = T.parse_iso(due)
        if due_ms is None:
            raise MagamError(E_INPUT, f"마감 일시를 읽을 수 없습니다: {due!r}")
        if deadline.get("due_ms") != due_ms:
            deadline["due_ms"] = due_ms
            deadline["needs_confirm"] = False
            deadline["user_edited"] = True
            deadline["conflict"] = []
            deadline["applied"]["user"] = due_ms
            doc["meta"]["merge"].setdefault(deadline_id, {})["user_edited"] = True
            changed.append("due")
            schema.history_push(doc, deadline_id, now, "user_edited",
                                f"사용자 마감 수정 · 마감 {T.fmt_datetime_ko(due_ms)}로 재계산 요청")
    for row in tasks or []:
        if not isinstance(row, dict):
            raise MagamError(E_INPUT, "tasks는 {task_id, hours} 객체 목록이어야 합니다.")
        task = schema.find_task(deadline, str(row.get("task_id") or ""))
        if task is None:
            raise MagamError(E_NOT_FOUND, f"작업을 찾을 수 없습니다: {row.get('task_id')}")
        hours = row.get("hours")
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            raise MagamError(E_INPUT, f"작업 시간을 읽을 수 없습니다: {row.get('hours')!r}") from None
        if not (0.0 < hours <= 8.0):
            raise MagamError(E_INPUT, "작업 시간은 0보다 크고 8시간 이하이어야 합니다.")
        if round(float(task.get("hours") or 0), 2) != round(hours, 2):
            task["hours"] = round(hours, 2)
            changed.append(f"hours:{task.get('task_id')}")
            schema.history_push(doc, deadline_id, now, "user_edited",
                                f"'{task.get('title')}' 작업시간을 {round(hours, 2)}h로 수정")
    if changed:
        deadline["plan_version"] = int(deadline.get("plan_version") or 0) + 1
    _merge_meta_sync(doc, deadline)
    return {"ok": True, "deadline_id": deadline_id, "changed": changed,
            "plan_version": int(deadline.get("plan_version") or 0),
            "draft_version": int(deadline.get("draft_version") or 0),
            "draft_approval": "kept",
            "deadline": _deadline_summary(deadline)}


# =========================================================================== §3.5 상태 전이
def transition_status(doc: dict, deadline_id: str, to_status: str, now: int,
                      actor: str = "user", submitted_at=None) -> dict:
    deadline = schema.find_deadline(doc, deadline_id)
    if deadline is None:
        raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {deadline_id}")
    if to_status not in schema.STATUS:
        raise MagamError(E_PARSE, f"상태 코드가 올바르지 않습니다: {to_status}")
    if to_status in schema.USER_ONLY_STATUS and actor != "user":
        raise MagamError(E_STATE, f"{schema.STATUS[to_status]} 상태는 사용자만 전환할 수 있습니다.")
    if to_status in ("VERIFIED", "SUBMITTED") and open_tasks(deadline):
        raise MagamError(E_STATE, f"남은 작업 {len(open_tasks(deadline))}건이 있어 "
                                  f"{schema.STATUS[to_status]}로 바꿀 수 없습니다.")
    if to_status == "CONFIRMED" and not (deadline.get("confirm_evidence") or "").strip():
        raise MagamError(E_NO_EVIDENCE, "접수 근거가 없어 CONFIRMED로 바꿀 수 없습니다.")
    if to_status == "SUBMITTED":
        sub = T.parse_iso(submitted_at)
        if sub is None:
            raise MagamError(E_NO_SUBMIT_TIME, "실제 제출 일시가 없어 제출 상태로 바꿀 수 없습니다.")
        deadline["submitted_at_ms"] = sub
    deadline["status"] = to_status
    schema.history_push(doc, deadline_id, now, "lifecycle", f"{schema.STATUS[to_status]} 상태로 전환")
    return {"ok": True, "deadline_id": deadline_id, "status": to_status,
            "status_ko": schema.STATUS[to_status]}


def refresh_overdue(doc: dict, now: int) -> list[str]:
    changed = []
    for d in doc.get("deadlines", []):
        st, due = d.get("status"), d.get("due_ms")
        if due is None or st in ("HOLD", "DROPPED", "CLOSED", "CONFIRMED", "USER_CONFIRMED", "SUBMITTED", "OVERDUE"):
            if st == "OVERDUE" and due is not None and due > now:
                d["status"] = "IN_PROGRESS"
                schema.history_push(doc, d["deadline_id"], now, "restored",
                                    "마감이 다시 미래로 바뀌어 진행 상태로 복귀")
                changed.append(d["deadline_id"])
            continue
        if due <= now:
            d["status"] = "OVERDUE"
            schema.history_push(doc, d["deadline_id"], now, "overdue",
                                f"마감 초과 전환 · {T.fmt_datetime_ko(due)}")
            changed.append(d["deadline_id"])
    return changed


# =========================================================================== §4.6 접수 확인
def _text_norm(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").lower()
    return " ".join(re.sub(r"[^\w가-힣]+", " ", s).split())


def _action_match(action: str, haystack: str) -> bool:
    a = _text_norm(action)
    if not a:
        return False
    if a in haystack:
        return True
    tokens = [t for t in a.split() if len(t) >= 2]
    if not tokens:
        return False
    hit = sum(1 for t in tokens if t in haystack)
    return hit >= max(1, math.ceil(len(tokens) * 0.6))


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_SPLIT_RE.split(text or "") if s.strip()]


def _receipt_signals(text: str) -> dict:
    """접수 성공 신호를 **문장 단위**로 판정한다(P0-1).

    - '접수 완료·정상 접수·제출되었습니다' 같은 완료 서술이 있는 문장만 성공으로 센다.
    - 같은 문장에 미접수·실패·취소·반려·보완 후·예정 같은 부정/조건 표현이 있으면 성공이 아니다.
    - '접수 확인은 마이페이지에서' 같은 약한 안내 문구는 성공 신호로 세지 않는다(weak).
    """
    positive: list[dict] = []
    negative: list[dict] = []
    conditional: list[dict] = []
    weak: list[dict] = []
    for sentence in _sentences(text):
        plain = _SOFT_NEGATION_RE.sub("", sentence)
        norm = _text_norm(plain)
        completion = _RECEIPT_COMPLETION_RE.search(plain)
        # 성공 단어는 '접수 완료·정상 접수·제출되었습니다' 같은 완료 서술에서 직접 얻는다.
        word = next((w for w in RECEIPT_WORDS if _text_norm(w) and _text_norm(w) in norm), None)
        if completion and not word:
            word = completion.group(0)
        specific_neg = _RECEIPT_NEGATIVE_RE.search(plain)
        generic_neg = next((t for t in RECEIPT_NEGATION_TERMS if _text_norm(t) in norm), None)
        if not word and not specific_neg:
            continue
        hit = {"sentence": sentence[:160], "word": word or "접수"}
        if specific_neg:
            negative.append(dict(hit, term=specific_neg.group(0)))
            continue
        cond = next((t for t in RECEIPT_CONDITION_TERMS if _text_norm(t) in norm), None)
        if cond:
            conditional.append(dict(hit, term=cond))
            continue
        if word and generic_neg:
            negative.append(dict(hit, term=generic_neg))
            continue
        if not completion:
            weak.append(hit)
            continue
        positive.append(hit)
    return {
        "positive": positive, "negative": negative, "conditional": conditional, "weak": weak,
        "has_success": bool(positive) and not negative and not conditional,
        "word": positive[0]["word"] if positive else None,
        "blocked": bool((negative or conditional) and not positive)
                   or (bool(positive) and bool(negative or conditional)),
        "reason": ("부정·실패 표현이 같은 문장에 있습니다" if negative
                   else "조건부 안내(접수 예정·보완 후 등)로 읽힙니다" if conditional
                   else "완료 서술이 없는 안내 문구뿐입니다" if weak else ""),
    }


def _ids_of(pattern: re.Pattern, text: str) -> list[str]:
    out: list[str] = []
    for match in pattern.finditer(text or ""):
        value = (match.group(1) or "").strip()
        if value and all(value.upper() != seen.upper() for seen in out):
            out.append(value)
    return out


def _quote_match(quote: str, haystack: str) -> dict:
    """인용이 서버가 보관한 원문에 **그대로** 있는지 판정한다(v0.4.1).

    - `exact`: 정규화 후 부분 문자열로 그대로 존재 — 이것만 '검증됨'이다.
    - `partial`: 앞부분(120/60/30자)만 일치. 마스킹·변형·잘림 가능성이 있어 **검증 불가**로 분리한다.
      (v0.4.0까지는 접두 일치를 통과시켰으나, 원문 일부만 같은 인용은 접수 근거로 인정하지 않는다.)
    - `missing`: 어디에도 없음.
    - `too_short`: 6자 미만이라 대조 자체가 불가.
    """
    q = _text_norm(quote)
    if len(q) < 6:
        return {"status": "too_short", "matched_prefix": 0, "length": len(q)}
    if q in haystack:
        return {"status": "exact", "matched_prefix": len(q), "length": len(q)}
    matched = 0
    for cut in (120, 60, 30):
        if len(q) > cut and q[:cut] in haystack:
            matched = cut
            break
    return {"status": "partial" if matched else "missing",
            "matched_prefix": matched, "length": len(q)}


def _quote_in_text(quote: str, haystack: str) -> bool:
    """정확히 일치할 때만 True(하위 호환 이름). 부분 일치는 인정하지 않는다."""
    return _quote_match(quote, haystack)["status"] == "exact"


def _identity_anchors(deadline: dict) -> list[str]:
    """대상 마감을 가리키는 식별 문자열(정규화) — 접수 성공 문장이 같은 건인지 볼 때 쓴다."""
    out: list[str] = []
    for key in ("institution", "target", "action", "notice_id", "receipt_id"):
        value = _text_norm(deadline.get(key) or "")
        if value:
            out.append(value)
    for token in _text_norm(deadline.get("action") or "").split():
        if len(token) >= 2:
            out.append(token)
    return list(dict.fromkeys(out))


# ---- 접수 성공 문장이 **대상 마감과 같은 건**인지 (v0.4.2)
# 성공 문장이 하나뿐이어도 "무엇에 대한 성공"인지 확인한다. 문장 → 문단 → 제목 순으로 식별 정보를 찾고,
# 문장이 다른 서류(대상·기관과 무관한 명사)를 주어로 삼으면 원문 전체의 식별 정보가 맞아도 인정하지 않는다.
_HEADING_MAX_LEN = 80
_BLOCK_END_RE = re.compile(r"[.!?。！？]\s*$")
_SUBJECT_NOUN_RE = re.compile(r"([가-힣A-Za-z0-9]{2,20})\s*(?:은|는|이|가|도)(?=[\s,·]|$)")
# 어떤 서류에도 붙는 말 — 이것만으로는 '다른 서류'라고 단정하지 않는다.
_GENERIC_RECEIPT_NOUNS = (
    "서류", "자료", "제출", "접수", "확인", "안내", "문의", "담당", "담당자", "모든", "전체",
    "귀하", "첨부", "파일", "신청", "등록", "회신", "문서", "목록", "일체", "내용", "제출물",
    "사본", "원본", "이상", "아래", "해당", "관련", "금번", "저희", "당사", "보완",
)


def _strong_identity(deadline: dict) -> list[str]:
    """대상을 특정하는 식별 정보 — 기관·대상·공고ID·접수번호·행위 전체 문구."""
    out: list[str] = []
    for key in ("institution", "target", "notice_id", "receipt_id"):
        value = _text_norm(deadline.get(key) or "")
        if value:
            out.append(value)
    action = _text_norm(deadline.get("action") or "")
    if action:
        out.append(action)
    return list(dict.fromkeys(out))


def _weak_identity(deadline: dict) -> list[str]:
    """행위 단어(서류·보완·회신) — 강한 식별 정보가 아예 없을 때만 단서로 쓴다."""
    return [t for t in _text_norm(deadline.get("action") or "").split() if len(t) >= 2]


def _mentions_any(text_norm: str, needles) -> bool:
    return any(n and n in text_norm for n in needles)


def _is_allowed_noun(noun: str, allowed) -> bool:
    return any(a and (noun in a or a in noun) for a in allowed)


def _text_blocks(text: str) -> list[dict]:
    """원문을 줄(문단) 단위로 나누고, 각 줄에 가장 가까운 앞 **제목 줄**을 붙인다.

    한 줄에 성공 문장·공고/접수번호가 있으면 제목이 아니라 본문으로 본다(제목 판정 오류로
    본문 문장이 문단 연결에서 빠지지 않게).
    """
    blocks: list[dict] = []
    heading = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        is_heading = (len(line) <= _HEADING_MAX_LEN
                      and not _BLOCK_END_RE.search(line)
                      and not _receipt_signals(line)["positive"]
                      and not _NOTICE_LABEL_RE.search(line)
                      and not _RECEIPT_LABEL_RE.search(line)
                      and not NOTICE_RE.search(line))
        blocks.append({"heading": heading, "text": line, "is_heading": is_heading})
        if is_heading:
            heading = line
    return blocks


def _block_of_sentence(blocks: list[dict], sentence: str) -> dict | None:
    needle = _text_norm(sentence)
    if not needle:
        return None
    for block in blocks:
        if block.get("text") and needle in _text_norm(block["text"]):
            return block
    return None


def _receipt_objects(sentence: str) -> list[str]:
    """성공 문장이 주어로 삼은 명사(예: '예산서는 …', '사업계획서도 …')."""
    out: list[str] = []
    for match in _SUBJECT_NOUN_RE.finditer(sentence or ""):
        token = _text_norm(match.group(1))
        if len(token) >= 2 and token not in out:
            out.append(token)
    return out


def _success_case_link(deadline: dict, subject: str, stored_text: str, quote: str,
                       quote_signals: dict, stored_signals: dict) -> dict:
    """접수 성공 문장이 대상 마감과 이어지는지 **문장 → 문단 → 제목** 순으로 확인한다.

    · 문장이 대상을 밝히면 바로 인정한다.
    · 문장이 다른 서류를 주어로 삼으면(대상·기관·행위 단어와 무관) 원문 전체 매칭이 맞아도 인정하지 않는다.
    · 문단·제목 단계는 그 안에 성공 문장이 하나뿐일 때만 쓴다(한 문단에 여러 건이 섮이면 연결이 불명확).
    · 어느 단계에서도 이어지지 않으면 '확인 필요'로 돌려준다.
    """
    positives = quote_signals.get("positive") or []
    if not positives:
        return {"applicable": False, "linked": True, "level": "none", "reason": "",
                "anchors": _strong_identity(deadline), "competing": [], "findings": []}
    strong = _strong_identity(deadline)
    weak = _weak_identity(deadline)
    allowed = list(dict.fromkeys(strong + weak + [_text_norm(n) for n in _GENERIC_RECEIPT_NOUNS]))
    subject_norm = _text_norm(subject)
    blocks = _text_blocks(stored_text)
    stored_single = len(stored_signals.get("positive") or []) <= 1
    findings: list[dict] = []
    competing_all: list[str] = []

    for hit in positives:
        sentence = hit.get("sentence") or ""
        sentence_norm = _text_norm(sentence)
        block = _block_of_sentence(blocks, sentence)
        block_text = (block or {}).get("text") or ""
        block_norm = _text_norm(block_text)
        heading_norm = _text_norm((block or {}).get("heading") or "")
        block_positives = len(_receipt_signals(block_text)["positive"]) if block_text else 0

        if _mentions_any(sentence_norm, strong):
            findings.append({"sentence": sentence[:160], "level": "sentence", "linked": True})
            continue
        competing = [obj for obj in _receipt_objects(sentence)
                     if not _is_allowed_noun(obj, allowed)]
        if competing:
            competing_all.extend(obj for obj in competing if obj not in competing_all)
            findings.append({"sentence": sentence[:160], "level": "competing", "linked": False,
                             "competing": competing})
            continue
        if block_norm and block_positives <= 1 and _mentions_any(block_norm, strong):
            findings.append({"sentence": sentence[:160], "level": "paragraph", "linked": True})
            continue
        if heading_norm and block_positives <= 1 and _mentions_any(heading_norm, strong):
            findings.append({"sentence": sentence[:160], "level": "heading", "linked": True})
            continue
        if stored_single and subject_norm and _mentions_any(subject_norm, strong):
            findings.append({"sentence": sentence[:160], "level": "subject", "linked": True})
            continue
        if not strong and _mentions_any(sentence_norm, weak):
            findings.append({"sentence": sentence[:160], "level": "sentence_weak", "linked": True})
            continue
        findings.append({"sentence": sentence[:160], "level": "none", "linked": False})

    linked = bool(findings) and all(f["linked"] for f in findings)
    reason = ""
    if not linked:
        if competing_all:
            reason = ("접수 성공 문장이 다른 서류("
                      f"{', '.join(competing_all[:3])})를 가리키고 있어 대상 마감("
                      f"{', '.join(strong[:3]) or '식별 정보 없음'})의 접수로 인정할 수 없습니다(확인 필요).")
        else:
            reason = ("접수 성공 문장이 대상 마감("
                      f"{', '.join(strong[:3]) or '식별 정보 없음'})과 이어지는지 문장·문단·제목 어디에서도 "
                      "확인되지 않습니다(확인 필요).")
    return {"applicable": True, "linked": linked,
            "level": findings[0]["level"] if findings else "none",
            "reason": reason, "anchors": strong, "competing": competing_all,
            "findings": findings}


def _labelled_id(pattern: re.Pattern, text: str) -> str | None:
    m = pattern.search(text or "")
    return m.group(1).strip() if m else None


def verify_evidence(deadline: dict, source_record: dict, evidence: dict,
                    now: int | None = None) -> dict:
    """**서버가 저장한 원문**으로 접수 근거를 재검증한다.

    - 호출자의 `quote`는 검증 대상이지 근거가 아니다. 저장된 사본(`raw_text`)에
      그 문장이 실제로 있어야 한다.
    - 기관·행위·공고ID·접수번호·대상 중 해당하는 항목만 검사한다.
    - 공고ID·접수번호가 **명시적으로** 다르면 무조건 차단(hard_conflict).
    - 호출자가 보낸 match Boolean은 참고하지 않고, 서버 결과와 다르면 조작으로 본다.
    """
    stored_raw = source_record.get("raw_text") or ""
    subject = source_record.get("subject") or ""
    stored_text = f"{stored_raw} {subject}"
    haystack = _text_norm(stored_text)
    raw_tokens = {t.upper() for t in NOTICE_RE.findall(stored_text)}
    quote = (evidence.get("quote") or "").strip()
    quote_match = _quote_match(quote, haystack)
    quote_in_source = quote_match["status"] == "exact"

    checks: dict[str, bool] = {}
    basis: dict[str, str] = {}
    if deadline.get("institution"):
        checks["institution"] = _text_norm(deadline["institution"]) in haystack
        basis["institution"] = deadline["institution"]
    if deadline.get("action"):
        checks["action"] = _action_match(deadline["action"], haystack)
        basis["action"] = deadline["action"]
    if deadline.get("notice_id"):
        needle = deadline["notice_id"].upper()
        checks["notice_id"] = needle in raw_tokens or _text_norm(deadline["notice_id"]) in haystack
        basis["notice_id"] = deadline["notice_id"]
    if deadline.get("receipt_id"):
        needle = deadline["receipt_id"].upper()
        checks["receipt_id"] = needle in raw_tokens or _text_norm(deadline["receipt_id"]) in haystack
        basis["receipt_id"] = deadline["receipt_id"]
    if deadline.get("target"):
        checks["target"] = _text_norm(deadline["target"]) in haystack
        basis["target"] = deadline["target"]

    hard_conflicts: list[str] = []
    ambiguous: list[str] = []
    unverifiable: list[str] = []
    if quote and quote_match["status"] == "missing":
        hard_conflicts.append("인용문이 서버가 보관한 원문에 없습니다(요약·변형 인용은 인정하지 않습니다).")
    elif quote and quote_match["status"] == "partial":
        unverifiable.append(
            f"인용문이 원문의 앞 {quote_match['matched_prefix']}자까지만 일치합니다. "
            "마스킹·변형·잘림 가능성이 있어 접수 근거로 확정할 수 없습니다.")
    elif quote and quote_match["status"] == "too_short":
        unverifiable.append("인용문이 6자 미만이라 원문과 대조할 수 없습니다.")

    # ---- 공고ID·접수번호: 별도 필드로 각각 대조 + 복수 번호의 모호성까지 검사 (P0-1)
    labelled_notices = _ids_of(_NOTICE_LABEL_RE, stored_text)
    labelled_receipts = _ids_of(_RECEIPT_LABEL_RE, stored_text)
    mine_notice = (deadline.get("notice_id") or "").strip()
    mine_receipt = (deadline.get("receipt_id") or "").strip()
    claimed_notice = (evidence.get("notice_id") or "").strip()
    claimed_receipt = (evidence.get("receipt_id") or "").strip()
    if mine_notice and claimed_notice and mine_notice.upper() != claimed_notice.upper():
        hard_conflicts.append(f"근거의 공고번호({claimed_notice})가 마감의 공고ID({mine_notice})와 다릅니다.")
    if mine_receipt and claimed_receipt and mine_receipt.upper() != claimed_receipt.upper():
        hard_conflicts.append(f"근거의 접수번호({claimed_receipt})가 마감의 접수번호({mine_receipt})와 다릅니다.")
    if claimed_notice and labelled_notices and \
            all(claimed_notice.upper() != value.upper() for value in labelled_notices):
        hard_conflicts.append(f"근거에 적힌 공고번호({claimed_notice})가 원문의 공고번호"
                              f"({', '.join(labelled_notices)})와 다릅니다.")
    if claimed_receipt and labelled_receipts and \
            all(claimed_receipt.upper() != value.upper() for value in labelled_receipts):
        hard_conflicts.append(f"근거에 적힌 접수번호({claimed_receipt})가 원문의 접수번호"
                              f"({', '.join(labelled_receipts)})와 다릅니다.")
    if len(labelled_notices) > 1:
        ambiguous.append(f"원문에 공고번호가 여러 개({', '.join(labelled_notices)}) 있어 "
                         f"어느 공고의 접수인지 확정할 수 없습니다.")
    if len(labelled_receipts) > 1:
        ambiguous.append(f"원문에 접수번호가 여러 개({', '.join(labelled_receipts)}) 있어 "
                         f"접수 건을 특정할 수 없습니다.")
    if mine_notice and labelled_notices and \
            all(mine_notice.upper() != value.upper() for value in labelled_notices):
        hard_conflicts.append(f"원문의 공고번호({', '.join(labelled_notices)})가 "
                              f"마감의 공고ID({mine_notice})와 다릅니다.")
    if mine_receipt and labelled_receipts and \
            all(mine_receipt.upper() != value.upper() for value in labelled_receipts):
        hard_conflicts.append(f"원문의 접수번호({', '.join(labelled_receipts)})가 "
                              f"마감의 접수번호({mine_receipt})와 다릅니다.")

    # 번호 모양 토큰(예: GOV-2026-1) 중 접수번호로 이미 확인된 것은 공고번호 후보에서 뺀다.
    receipt_tokens = {value.upper() for value in labelled_receipts}
    if mine_receipt:
        receipt_tokens.add(mine_receipt.upper())
    if claimed_receipt:
        receipt_tokens.add(claimed_receipt.upper())
    token_candidates = {token.upper() for token in NOTICE_RE.findall(stored_text)
                        if token.upper() not in receipt_tokens}
    if mine_notice and token_candidates and not labelled_notices:
        mine_upper = mine_notice.upper()
        others = {value for value in token_candidates if value != mine_upper}
        if mine_upper not in token_candidates and others:
            hard_conflicts.append(f"접수 근거에 마감의 공고ID({mine_notice})가 없고 "
                                  f"다른 번호({', '.join(sorted(others))})만 있습니다.")
        elif mine_upper in token_candidates and len(others) >= 1:
            ambiguous.append(f"원문에 번호가 여러 개({', '.join(sorted(token_candidates))}) 있고 "
                             f"'공고번호:' 표기가 없어 어느 번호의 접수인지 확정할 수 없습니다.")

    claimed = {k: bool((evidence.get("match") or {}).get(k))
               for k in ("institution", "action", "notice_id")}
    disagreements = [k for k in checks if k in claimed and claimed[k] != checks[k]]
    if claimed.get("notice_id") and "notice_id" not in checks:
        disagreements.append("notice_id")

    matched = [k for k, v in checks.items() if v]
    # 접수 성공 신호는 **인용문 안의 문장**에서 확인한다(원문 다른 곳의 성공 문장으로 대신하지 않는다).
    stored_signals = _receipt_signals(stored_text)
    quote_signals = _receipt_signals(quote)
    receipt_signal = bool(quote_signals["has_success"]
                          and not stored_signals["negative"]
                          and not stored_signals["conditional"])
    receipt_reason = quote_signals["reason"] or stored_signals["reason"]

    # 성공 문장이 대상 마감과 **동일 건**인지: 원문에 성공 문장이 여러 개면 인용문이 대상을 밝혀야 한다.
    anchors = _identity_anchors(deadline)
    quote_norm = _text_norm(quote)
    identity_in_quote = bool(anchors) and any(a in quote_norm for a in anchors)
    same_case = True
    same_case_reason = ""
    if len(stored_signals["positive"]) > 1 and quote_signals["positive"] and not identity_in_quote:
        same_case = False
        same_case_reason = ("원문에 접수 성공 문장이 여러 개인데 인용문에 대상 마감의 식별 정보"
                            f"({', '.join(anchors[:4]) or '없음'})가 없어 동일 건인지 확인할 수 없습니다.")
        hard_conflicts.append(same_case_reason)

    # 성공 문장이 **하나뿐이어도** 대상 마감과 이어지는지 확인한다(v0.4.2).
    # 원문 전체의 식별 정보 매칭(checks)은 '다른 서류의 접수 성공'을 걸러 내지 못한다.
    case_link = _success_case_link(deadline, subject, stored_text, quote,
                                   quote_signals, stored_signals)
    single_success = len(stored_signals["positive"]) <= 1
    if single_success and quote_signals["positive"] and not case_link["linked"]:
        unverifiable.append(case_link["reason"])

    return {
        "checks": checks, "basis": basis, "matched": matched, "matched_count": len(matched),
        "applicable": len(checks), "hard_conflicts": hard_conflicts,
        "ambiguous": ambiguous, "unverifiable": unverifiable,
        "caller_disagreements": disagreements,
        "caller_match_ignored": bool(evidence.get("match")),
        "quote_in_source": quote_in_source,
        "quote_status": quote_match["status"],
        "quote_matched_prefix": quote_match["matched_prefix"],
        "quote_source": "server_stored",
        "same_case": same_case,
        "same_case_reason": same_case_reason,
        "identity_in_quote": identity_in_quote,
        "case_link": case_link,
        "receipt_signal": receipt_signal,
        "receipt_word": quote_signals["word"] if receipt_signal else None,
        "receipt_reason": receipt_reason,
        "receipt_negative": quote_signals["negative"] or stored_signals["negative"],
        "receipt_conditional": quote_signals["conditional"] or stored_signals["conditional"],
        "receipt_weak": quote_signals["weak"],
        "labelled_notice_id": labelled_notices[0] if len(labelled_notices) == 1 else None,
        "labelled_receipt_id": labelled_receipts[0] if len(labelled_receipts) == 1 else None,
        "labelled_notice_ids": labelled_notices,
        "labelled_receipt_ids": labelled_receipts,
    }


def _source_record(doc: dict, source_id: str) -> dict | None:
    for s in doc.get("sources", []):
        if s.get("source_id") == source_id:
            return s
    return None


def _deadline_source_hashes(doc: dict, deadline: dict) -> set:
    out = set()
    for sid in deadline.get("source_ids") or []:
        record = _source_record(doc, sid)
        if record and record.get("content_hash"):
            out.add(record["content_hash"])
    return out


def is_submission_task(task: dict) -> bool:
    """제출·접수 확인에 해당하는 작업인지 판단한다(P0-1).

    이 작업들만 접수 근거(검증된 원문)로 완료 처리할 수 있다. 초안 작성·대조·준비 같은
    다른 작업은 사용자가 직접 끝냈다는 확인이 있어야 한다.
    """
    title = (task.get("title") or "").strip()
    if not title or any(h in title for h in _NON_SUBMISSION_TITLE_HINTS):
        return False
    return any(h in title for h in SUBMISSION_TASK_HINTS)


def open_blocking_tasks(deadline: dict) -> list[dict]:
    """아직 끝나지 않은 **비제출** 작업 — 접수 확인을 가로막는 작업."""
    return [t for t in open_tasks(deadline) if not is_submission_task(t)]


def open_submission_tasks(deadline: dict) -> list[dict]:
    return [t for t in open_tasks(deadline) if is_submission_task(t)]


def audit(doc: dict, event: str, at_ms: int, **fields) -> dict:
    """보안 감사 로그 — `now`(호출자)가 아니라 **서버 실제 시각**으로 남긴다(P0-2)."""
    entries = doc.setdefault("meta", {}).setdefault("audit", [])
    if not isinstance(entries, list):
        entries = doc["meta"]["audit"] = []
    entry = {"at": T.to_iso(at_ms), "event": event}
    entry.update({k: v for k, v in fields.items() if v is not None})
    entries.append(entry)
    del entries[:-200]
    return entry


def normalize_completed_task_ids(ids) -> list[str]:
    """승인 범위에 넣을 완료 확인 작업 ID 목록을 정렬·정규화한다.

    같은 작업을 다른 순서·중복으로 보내도 같은 범위가 되게 하고, 승인 뒤 목록이 바뀌면
    토큰 검증이 실패하게 한다(접수 승인 계약, v0.4.1).
    """
    out: list[str] = []
    for tid in ids or []:
        value = str(tid).strip()
        if value and value not in out:
            out.append(value)
    return sorted(out)


def confirm_scope(deadline_id: str, submitted_at, quote: str, source_id: str = "",
                  completed_task_ids=None) -> dict:
    """접수 확인 승인 범위 — 마감·제출 시각·근거 문장·**완료 처리할 작업 목록**에 묶는다.

    승인 뒤 `completed_task_ids`가 추가·제거되면 같은 토큰이 통하지 않는다(승인 범위 변경).
    """
    parsed = T.parse_iso(submitted_at)
    submitted = T.to_iso(parsed) if parsed is not None else str(submitted_at or "")
    ids = normalize_completed_task_ids(completed_task_ids)
    blob = f"{submitted}|{source_id or ''}|{(quote or '').strip()}|{','.join(ids)}"
    return {"deadline_id": deadline_id or "", "run_id": "", "action": "confirm",
            "artifact_hash": hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]}


def issue_confirm_approval(doc: dict, deadline_id: str, submitted_at, evidence: dict,
                           secret: str, now: int | None = None,
                           ttl_minutes: int = DEFAULT_APPROVAL_TTL_MINUTES,
                           completed_task_ids=None) -> dict:
    """사용자 접수 확인 승인 객체(1회용 토큰). 서버가 범위·만료를 다시 검증한다."""
    evidence = evidence or {}
    ids = (completed_task_ids if completed_task_ids is not None
           else evidence.get("completed_task_ids"))
    scope = confirm_scope(deadline_id, submitted_at, evidence.get("quote") or "",
                          evidence.get("source_id") or "", completed_task_ids=ids)
    token = make_approval_token(secret, scope, now=now, ttl_minutes=ttl_minutes)
    return {"token": token, "scope": scope, "approved_by": "user"}


def is_live_mode(settings: dict | None) -> bool:
    """실운영 모드인지 — 실계정·실저장, 데모 모드 해제, 승인 비밀키 설정 중 하나라도 해당.

    v0.5 — 합성 데이터 데모 테넌트(settings["demo_tenant"])는 승인 비밀키가 있어도 실운영이 아니다.
    """
    if isinstance(settings, dict):
        if settings.get("demo_tenant"):
            return False
        if settings.get("real_mode") is True:
            return True
        if settings.get("demo_mode") is False:
            return True
    return bool(_approval_secret(settings))


def confirm_approval_required(settings: dict | None) -> bool:
    """접수 확인에 사용자 승인이 필요한지 — 명시 설정 > 승인 비밀키 존재 여부."""
    if isinstance(settings, dict) and "require_confirm_approval" in settings:
        return bool(settings.get("require_confirm_approval"))
    return bool(_approval_secret(settings))


def confirm_submission(doc: dict, deadline_id: str, submitted_at, evidence: dict, now: int,
                       approval: dict | None = None, settings: dict | None = None,
                       security_now: int | None = None,
                       completed_task_ids: list[str] | None = None) -> dict:
    """제출 뒤 접수 근거를 **서버가 직접** 검증하고 마감 달성을 기록한다.

    P0-1 보완
      · 실행 중 Agent 작업 + **미완료 비제출 작업**을 모두 검사한다. 제출·접수 확인 작업만
        검증된 근거로 완료되고, 나머지는 `completed_task_ids`(사용자 확인)가 있어야 한다.
      · 수신 시각은 호출자 `evidence.received_at`이 아니라 **서버가 기록한 수신/수집 시각**을 쓴다.
        서버 기록이 없으면 호출자 시각만으로 확정하지 않는다.
      · 접수 실패·미접수·취소·조건부 안내는 성공으로 읽지 않는다.
      · 공고번호·접수번호가 여러 개면 불일치·모호성을 검사해 차단한다.
      · 승인 비밀키가 설정된 환경(=실운영)에서는 **사용자 승인 토큰**을 서버가 강제한다.

    v0.4.1 보완
      · 승인 토큰 범위에 정렬·정규화한 `completed_task_ids`를 포함(승인 뒤 목록 변경 시 거부).
      · 인용은 문장 전체 일치만 인정 — 접두 일치는 `E_NO_EVIDENCE`(검증 불가).
      · 성공 문장은 인용문 안에서만 인정하고, 원문에 성공 문장이 여러 개면 동일 건 식별 정보를 요구.
      · `deadline.submitted_at_ms`가 이미 있으면 다른 시각으로 변경할 수 없다.
      · 실운영에서 제출 시각이 서버 현재 시각(`security_now`)보다 미래면 차단.
    """
    sec = int(security_now if security_now is not None else now)
    deadline = schema.find_deadline(doc, deadline_id)
    if deadline is None:
        raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {deadline_id}")
    if deadline.get("status") == "CONFIRMED":
        raise MagamError(E_CONFLICT, "이미 접수 확인된 마감입니다.", deadline_id=deadline_id)

    sub_ms = T.parse_iso(submitted_at)
    if sub_ms is None:
        raise MagamError(E_NO_SUBMIT_TIME, "실제 제출 일시(submitted_at)가 없습니다. 추정으로 채우지 않습니다.")
    if now < sub_ms:
        raise MagamError(E_INPUT, "판단 시각(now)이 제출 일시보다 빠릅니다. 시각을 확인해 주세요.")

    # ---- 이미 기록된 제출 시각은 호출자가 바꿀 수 없다 (v0.4.1)
    prev_submitted = deadline.get("submitted_at_ms")
    if prev_submitted is not None and int(prev_submitted) != sub_ms:
        raise MagamError(E_CONFLICT,
                         f"이미 기록된 제출 일시({T.fmt_datetime_ko(prev_submitted)})와 다른 시각"
                         f"({T.fmt_datetime_ko(sub_ms)})으로는 접수 확인할 수 없습니다. "
                         "제출 기록은 처음 남은 값으로만 검증합니다.",
                         detail={"recorded_submitted_at": T.to_iso(prev_submitted),
                                 "requested_submitted_at": T.to_iso(sub_ms)})
    # ---- 실운영에서는 미래 제출 시각을 확정하지 않는다 — 기준은 호출자 now가 아니라 서버 실제 시각
    if is_live_mode(settings) and sub_ms > sec + _SUBMISSION_SLACK_MS:
        raise MagamError(E_CONFLICT,
                         f"제출 일시({T.fmt_datetime_ko(sub_ms)})가 서버 현재 시각"
                         f"({T.fmt_datetime_ko(sec)})보다 미래입니다. "
                         "실운영에서는 미래 시각으로 접수 확인하지 않습니다.",
                         detail={"submitted_at": T.to_iso(sub_ms), "security_now": T.to_iso(sec)})

    evidence = evidence or {}
    source_id = (evidence.get("source_id") or "").strip()
    quote = (evidence.get("quote") or "").strip()
    if not source_id or not quote:
        raise MagamError(E_NO_EVIDENCE, "접수 근거(source_id·인용)가 없어 CONFIRMED로 바꿀 수 없습니다.")
    record = _source_record(doc, source_id)
    if record is None:
        raise MagamError(E_NO_EVIDENCE,
                         f"{source_id}는 수집된 접수 근거가 아닙니다. 먼저 collect_sources로 수집해 주세요.")

    # ---- 상태머신 가드: 승인 대기·미완료 Agent 작업을 건너뛰고 CONFIRMED로 갈 수 없다
    run = _find_run(doc, deadline_id) or {}
    if deadline.get("status") == "AWAITING_APPROVAL" or run.get("status") == "awaiting_review":
        raise MagamError(E_STATE,
                         "승인 대기 중인 결과물이 있어 접수 확인으로 건너뛸 수 없습니다. 먼저 승인 또는 반려해 주세요.")
    pending_tasks = [t for t in deadline.get("tasks", [])
                     if t.get("status") in ("running", "awaiting_review")]
    if pending_tasks:
        raise MagamError(E_STATE,
                         f"아직 끝나지 않은 Agent 작업 {len(pending_tasks)}건이 있어 접수 확인으로 건너뛸 수 없습니다.")

    # ---- 사용자 승인 경계(서버 강제): 실운영(승인 비밀키 설정)에서는 토큰 없이 접수 확인 불가
    token_id = None
    completed_ids = normalize_completed_task_ids(completed_task_ids)
    scope = confirm_scope(deadline_id, submitted_at, quote, source_id,
                          completed_task_ids=completed_ids)
    if confirm_approval_required(settings):
        token_id = _require_approval(approval, scope, settings, now=sec, doc=doc)

    # ---- 미완료 작업 검사: 비제출 작업은 '사용자 확인(completed_task_ids)'이 있어야 한다
    attest: list[dict] = []
    seen_ids: set[str] = set()
    for tid in completed_ids:
        tid = str(tid)
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        task = schema.find_task(deadline, tid)
        if task is None:
            raise MagamError(E_NOT_FOUND, f"작업을 찾을 수 없습니다: {tid}")
        if is_submission_task(task):
            raise MagamError(E_INPUT,
                             f"'{task.get('title')}'는 제출·접수 확인 작업입니다. "
                             "접수 근거(원문 검증)로만 완료 처리합니다.")
        if task.get("status") == "done":
            continue
        if task.get("status") in ("running", "awaiting_review"):
            raise MagamError(E_STATE, f"'{task.get('title')}'는 아직 실행 중이라 완료로 바꿀 수 없습니다.")
        attest.append(task)
    remaining = [t for t in open_blocking_tasks(deadline) if t not in attest]
    if remaining:
        titles = ", ".join((t.get("title") or "작업") for t in remaining[:5])
        raise MagamError(E_STATE,
                         f"미완료 작업 {len(remaining)}건이 있어 접수 확인으로 건너뛸 수 없습니다: {titles}. "
                         "직접 끝낸 작업은 completed_task_ids로 완료를 확인해 주세요.",
                         detail={"open_tasks": [t.get("task_id") for t in remaining]})

    verdict = verify_evidence(deadline, record, evidence, now=now)
    if verdict["hard_conflicts"]:
        schema.history_push(doc, deadline_id, now, "conflict",
                            "접수 확인 차단 · " + " / ".join(verdict["hard_conflicts"]))
        reason = verdict["hard_conflicts"][0]
        raise MagamError(E_CONFLICT,
                         f"접수 근거가 마감과 맞지 않아 접수 확인을 차단했습니다. {reason}",
                         detail={"hard_conflicts": verdict["hard_conflicts"]})
    if verdict.get("ambiguous"):
        schema.history_push(doc, deadline_id, now, "conflict",
                            "접수 확인 차단(번호 모호) · " + " / ".join(verdict["ambiguous"]))
        raise MagamError(E_CONFLICT,
                         "접수 근거의 번호가 여러 개라 어느 건인지 확정할 수 없습니다.",
                         detail={"ambiguous": verdict["ambiguous"]})
    # ---- '근거 없음(식별 정보 미기재)' 판정 — 사용자 확인 완료로 처리할 수 있는 경우(v0.5)
    #   어긋난 근거(다른 공고ID·회차)는 사용자 확인으로도 완료할 수 없다. 부정·조건부 문구도 막는다.
    user_confirmable = bool(
        verdict["receipt_signal"] and verdict.get("quote_in_source")
        and not verdict["hard_conflicts"] and not verdict.get("ambiguous")
        and not verdict.get("receipt_negative") and not verdict.get("receipt_conditional"))
    if verdict.get("unverifiable"):
        raise MagamError(E_NO_EVIDENCE, verdict["unverifiable"][0],
                         detail={"unverifiable": verdict["unverifiable"],
                                 "quote_status": verdict.get("quote_status"),
                                 "quote_matched_prefix": verdict.get("quote_matched_prefix"),
                                 "user_confirmable": user_confirmable})
    if verdict["matched_count"] < 2:
        raise MagamError(E_MATCH_FAILED,
                         f"접수 근거가 제출 건과 매칭되지 않습니다"
                         f"(서버 검증 {verdict['matched_count']}/{verdict['applicable']} 일치: "
                         f"{', '.join(verdict['matched']) or '없음'}).",
                         detail={"checks": verdict["checks"],
                                 "user_confirmable": user_confirmable})

    # ---- '단순 공고 안내'가 아닌 실제 접수/제출 확인 신호가 있어야 한다
    if record.get("content_hash") and record["content_hash"] in _deadline_source_hashes(doc, deadline):
        raise MagamError(E_NO_EVIDENCE,
                         "이미 수집한 공고·안내 원문과 같은 내용입니다. 실제 접수 확인 원문이 필요합니다.")
    if not verdict["receipt_signal"]:
        reason = verdict.get("receipt_reason") or "접수·등록·제출 완료 표현이 없습니다"
        raise MagamError(E_NO_EVIDENCE,
                         f"접수 확인 신호가 없습니다({reason}). "
                         "접수 실패·미접수·조건부 안내는 마감 달성으로 보지 않습니다.",
                         detail={"receipt_signal": False, "reason": reason,
                                 "negative": verdict.get("receipt_negative"),
                                 "conditional": verdict.get("receipt_conditional")})

    # ---- 수신 시각: 서버가 기록한 수신/수집 시각이 없으면 호출자 주장만으로 확정하지 않는다
    server_received = (T.parse_iso(record.get("received_at"))
                       or T.parse_iso(record.get("collected_at")))
    caller_received = T.parse_iso(evidence.get("received_at"))
    if server_received is None:
        raise MagamError(E_NO_EVIDENCE,
                         "수집 기록에 서버가 남긴 수신·수집 시각이 없어 접수 시점을 검증할 수 없습니다. "
                         "호출자가 준 시각만으로는 확정하지 않습니다(collect_sources로 다시 수집해 주세요).",
                         detail={"source_id": source_id, "received_at_source": "missing"})
    received = server_received
    received_source = "server"
    caller_ignored = bool(caller_received is not None and caller_received != server_received)
    if received + _SUBMISSION_SLACK_MS < sub_ms:
        raise MagamError(E_CONFLICT,
                         f"접수 원문의 수신 시각({T.fmt_datetime_ko(received)})이 "
                         f"제출 일시({T.fmt_datetime_ko(sub_ms)})보다 빠릅니다. "
                         "제출 전에 받은 안내문을 접수 근거로 쓸 수 없습니다.",
                         detail={"received_at": T.to_iso(received),
                                 "received_at_source": received_source,
                                 "submitted_at": T.to_iso(sub_ms)})

    due = deadline.get("due_ms")
    on_time = bool(due is not None and sub_ms <= due)

    evidence_saved = (f"{source_id} · \"{quote}\" · 서버 매칭 "
                      f"{verdict['matched_count']}/{verdict['applicable']}"
                      f"({', '.join(verdict['matched'])})"
                      + (f" · 접수 신호 '{verdict['receipt_word']}'" if verdict.get("receipt_word") else ""))
    prev_status = deadline.get("status")

    # ---- 사용자 확인 작업 완료(검증된 근거 아님 — 사용자 진술) / 제출 작업은 접수 근거로 완료
    for task in attest:
        task["status"] = "done"
        task["done_at"] = now
        task["evidence"] = f"사용자 확인(직접 수행) · 접수 확인 시점 {T.fmt_datetime_ko(now)}"
        schema.history_push(doc, deadline_id, now, "task_done",
                            f"'{task.get('title')}' 사용자 확인 완료")
    closed_submission = []
    for task in open_submission_tasks(deadline):
        task["status"] = "done"
        task["done_at"] = now
        task["evidence"] = f"검증된 접수 근거로 완료 · {evidence_saved}"
        closed_submission.append(task.get("task_id"))

    if prev_status in ("DISCOVERED", "PLANNED", "IN_PROGRESS", "AWAITING_APPROVAL"):
        deadline["status"] = "SUBMITTED"
        schema.history_push(doc, deadline_id, now, "submitted",
                            f"사용자 제출 확인 · 제출 일시 {T.fmt_datetime_ko(sub_ms)}")

    if not (deadline.get("receipt_id") or "").strip() and verdict.get("labelled_receipt_id"):
        deadline["receipt_id"] = verdict["labelled_receipt_id"]
    deadline["submitted_at_ms"] = sub_ms
    deadline["confirm_evidence"] = evidence_saved
    deadline["on_time"] = on_time
    deadline["status"] = "CONFIRMED"
    deadline["needs_confirm"] = False
    schema.history_push(doc, deadline_id, now, "confirmed" if on_time else "late_confirm",
                        "접수 근거 저장 · 정시 마감 달성" if on_time else
                        "접수 근거 저장 · 마감 이후 제출(정시 달성 아님)")
    _record_approval_use(doc, token_id)
    audit(doc, "confirm_submission", sec, deadline_id=deadline_id,
          submitted_at=T.to_iso(sub_ms), source_id=source_id,
          receipt_word=verdict.get("receipt_word"), matched=verdict["matched_count"],
          on_time=on_time, approved=bool(token_id), caller_received_ignored=caller_ignored)

    return {
        "ok": True,
        "deadline_id": deadline_id,
        "status": "CONFIRMED",
        "status_ko": schema.STATUS["CONFIRMED"],
        "on_time": on_time,
        "submitted_at": T.to_iso(sub_ms),
        "due": T.to_iso(due),
        "match": verdict["checks"],
        "match_basis": verdict["basis"],
        "matched_count": verdict["matched_count"],
        "caller_match_ignored": verdict["caller_match_ignored"],
        "quote_in_source": verdict["quote_in_source"],
        "quote_status": verdict.get("quote_status"),
        "same_case": verdict.get("same_case"),
        "case_link": {"linked": (verdict.get("case_link") or {}).get("linked"),
                      "level": (verdict.get("case_link") or {}).get("level")},
        "receipt_signal": verdict["receipt_signal"],
        "receipt_word": verdict.get("receipt_word"),
        "received_at": T.to_iso(received),
        "received_at_source": received_source,
        "caller_received_at_ignored": caller_ignored,
        "completed_task_ids": [t.get("task_id") for t in attest],
        "closed_submission_tasks": closed_submission,
        "confirmed_by": "user" if token_id else "user_caller",
        "user_approval_verified": bool(token_id),
        "evidence_saved": evidence_saved,
        "verified_by": "server",
        "security_now": T.to_iso(sec),
        "history": doc["meta"]["history"].get(deadline_id, [])[-1:],
    }

# =========================================================================== 사용자 확인 완료(근거 없음)
def confirm_without_evidence(doc: dict, deadline_id: str, submitted_at, now: int,
                             completed_task_ids=None, approval: dict | None = None,
                             settings: dict | None = None, security_now: int | None = None,
                             reason: str = "", source_id: str = "", quote: str = "",
                             submitted_by: str = "user_web") -> dict:
    """접수 근거가 없는 건을 사용자가 '확인 완료(근거 없음)'으로 처리한다(v0.5).

    - 접수 확정(CONFIRMED)과 구분되는 상태(USER_CONFIRMED)로 기록한다.
    - 병목 계산·브리핑에서는 빠지고, 완료 요약은 "증거 기반 접수 N건 / 사용자 확인 M건"으로 나눠 센다.
    - 근거가 **어긋나는** 건은 여기로도 올 수 없다(호출자가 그 판정을 건너뛰면 완료를 만들지 않는다).
    """
    sec = int(security_now if security_now is not None else now)
    deadline = schema.find_deadline(doc, deadline_id)
    if deadline is None:
        raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {deadline_id}")
    if deadline.get("status") in schema.DONE_STATUS:
        raise MagamError(E_CONFLICT, "이미 완료 처리된 마감입니다.", deadline_id=deadline_id)
    sub_ms = T.parse_iso(submitted_at)
    if sub_ms is None:
        raise MagamError(E_NO_SUBMIT_TIME, "실제 제출 일시(submitted_at)가 없습니다. 추정으로 채우지 않습니다.")
    if now < sub_ms:
        raise MagamError(E_INPUT, "판단 시각(now)이 제출 일시보다 빠릅니다. 시각을 확인해 주세요.")
    run = _find_run(doc, deadline_id) or {}
    if deadline.get("status") == "AWAITING_APPROVAL" or run.get("status") == "awaiting_review":
        raise MagamError(E_STATE,
                         "승인 대기 중인 결과물이 있어 완료로 건너뛸 수 없습니다. 먼저 승인 또는 반려해 주세요.")
    completed_ids = normalize_completed_task_ids(completed_task_ids)
    token_id = None
    if confirm_approval_required(settings):
        scope = confirm_scope(deadline_id, submitted_at, quote, source_id,
                              completed_task_ids=completed_ids)
        token_id = _require_approval(approval, scope, settings, now=sec, doc=doc)
    due = deadline.get("due_ms")
    on_time = bool(due is not None and sub_ms <= due)
    note = (reason or "").strip()[:160]
    evidence_saved = "사용자 확인 완료(근거 없음)" + (f" · 사유: {note}" if note else "")
    done_tasks = []
    for task in list(deadline.get("tasks", [])):
        if task.get("status") in ("running", "awaiting_review"):
            raise MagamError(E_STATE, f"'{task.get('title')}'는 아직 실행 중입니다.")
        if task.get("status") == "done":
            continue
        task["status"] = "done"
        task["done_at"] = now
        task["evidence"] = "사용자 확인 완료(근거 없음) · " + T.fmt_datetime_ko(now)
        done_tasks.append(task.get("task_id"))
    prev_status = deadline.get("status")
    deadline["status"] = "USER_CONFIRMED"
    if not (deadline.get("submitted_at_ms") is not None):
        deadline["submitted_at_ms"] = sub_ms
    deadline["on_time"] = on_time
    deadline["confirm_evidence"] = evidence_saved
    deadline["needs_confirm"] = False
    schema.history_push(doc, deadline_id, now, "user_confirmed",
                        f"사용자 확인 완료(근거 없음) · 이전 상태 {schema.STATUS.get(prev_status)} · "
                        f"병목·브리핑에서 제외")
    _record_approval_use(doc, token_id)
    audit(doc, "user_confirm_no_evidence", sec, deadline_id=deadline_id,
          submitted_at=T.to_iso(sub_ms), approved=bool(token_id),
          approved_by=submitted_by, reason=note)
    return {
        "ok": True, "deadline_id": deadline_id, "status": "USER_CONFIRMED",
        "status_ko": schema.STATUS["USER_CONFIRMED"],
        "on_time": on_time, "submitted_at": T.to_iso(sub_ms),
        "completed_task_ids": done_tasks, "evidence_saved": evidence_saved,
        "counted_as": "user_confirmed",
        "message": ("근거 원문이 없어 '사용자 확인 완료(근거 없음)'으로 기록했습니다. "
                     "접수 확정과 구분되며 병목·브리핑에서 제외됩니다."),
        "security_now": T.to_iso(sec),
        "history": doc["meta"]["history"].get(deadline_id, [])[-1:],
    }


# =========================================================================== §4.4 위임 실행
def _find_run(doc: dict, deadline_id: str) -> dict | None:
    return doc["meta"]["runs"].get(deadline_id)


def recover_interrupted_runs(doc: dict, now: int) -> list[dict]:
    """승인 대기인데 결과물 본문이 없는 실행 → 성공 복구 금지, interrupted(§4.6)."""
    recovered = []
    for deadline in doc.get("deadlines", []):
        did = deadline["deadline_id"]
        run = doc["meta"]["runs"].get(did)
        if not run or run.get("status") != "awaiting_review":
            continue
        missing = []
        for tid in run.get("task_ids", []):
            t = schema.find_task(deadline, tid)
            art = (t or {}).get("artifact") or {}
            if not (art.get("body_markdown") or "").strip():
                missing.append(tid)
        if not missing:
            continue
        run["status"] = "interrupted"
        run["finished_at"] = T.to_iso(now)
        run["recovered"] = True
        for tid in run.get("task_ids", []):
            t = schema.find_task(deadline, tid)
            if t is None:
                continue
            t["status"] = "todo"
            t["owner"] = "user"
            t["artifact"] = None
        if deadline.get("status") == "AWAITING_APPROVAL":
            deadline["status"] = "IN_PROGRESS"
        recovered.append({"deadline_id": did, "run_id": run.get("run_id"),
                          "missing": missing, "action": "interrupted"})
        schema.history_push(doc, did, now, "interrupted",
                            f"중단 실행 복구: 결과물 없는 {len(missing)}건 → 작업을 사용자에게 되돌림(성공 처리 안 함)")
    return recovered


def execute_delegated_task(doc: dict, deadline_id: str, action: str, now: int,
                           task_ids: list[str] | None = None, review_minutes: dict | None = None,
                           constraints: dict | None = None, approval: dict | None = None,
                           settings: dict | None = None, builder=None,
                           security_now: int | None = None) -> dict:
    """run(선제 실행) / approve(승인) / reject(반려). 발송·제출은 하지 않는다.

    `builder(task, deadline, source_refs)`를 주면 고정 양식 대신 그 초안 생성기를 쓴다
    (Agent가 수집 자료를 반영한 동적 초안을 만들 때). 기본값 None은 기존 양식 그대로다.
    """
    if action not in ("run", "approve", "reject"):
        raise MagamError(E_PARSE, f"action은 run·approve·reject 중 하나여야 합니다: {action}")
    deadline = schema.find_deadline(doc, deadline_id)
    if deadline is None:
        raise MagamError(E_NOT_FOUND, f"마감을 찾을 수 없습니다: {deadline_id}")

    sec = int(security_now if security_now is not None else now)
    if action == "run":
        result = _run_tasks(doc, deadline, now, task_ids, constraints, builder=builder)
        audit(doc, "run_tasks", sec, deadline_id=deadline_id, run_id=result.get("run_id"),
              tasks=len(result.get("task_ids") or []))
        return result

    run = _find_run(doc, deadline_id)
    if action == "approve":
        if not run or run.get("status") != "awaiting_review":
            raise MagamError(E_RUN_NOT_FOUND, "승인할 실행이 없습니다(중단된 실행은 성공으로 복구하지 않습니다).")
        scope = approval_scope(doc, deadline_id, "approve")
        # 승인 토큰 만료는 **서버 실제 시각**으로 판정한다(호출자 now로 시간을 늘릴 수 없다).
        token_id = _require_approval(approval, scope, settings, now=sec, doc=doc)
        result = _approve_run(doc, deadline, run, now, review_minutes)
        _record_approval_use(doc, token_id)      # 1회용 — 같은 토큰으로 다시 승인할 수 없다
        audit(doc, "approve_run", sec, deadline_id=deadline_id, run_id=run.get("run_id"),
              net_saved_hours=result.get("net_saved_hours"))
        return result
    if not run or run.get("status") != "awaiting_review":
        raise MagamError(E_RUN_NOT_FOUND, "반려할 실행이 없습니다.")
    result = _reject_run(doc, deadline, run, now)
    audit(doc, "reject_run", sec, deadline_id=deadline_id, run_id=run.get("run_id"))
    return result


def _run_tasks(doc: dict, deadline: dict, now: int, task_ids: list[str] | None,
               constraints: dict | None, builder=None) -> dict:
    did = deadline["deadline_id"]
    run = _find_run(doc, did)
    if run and run.get("status") in ("awaiting_review", "running"):
        raise MagamError(E_DUPLICATE, "이미 실행 중이거나 승인 대기 중인 결과물이 있습니다. "
                                      "먼저 승인 또는 반려해 주세요.", run_id=run.get("run_id"))

    if task_ids:
        tasks = []
        for tid in task_ids:
            t = schema.find_task(deadline, tid)
            if t is None:
                raise MagamError(E_NOT_FOUND, f"작업을 찾을 수 없습니다: {tid}")
            if t.get("status") != "todo" or t.get("owner") != "user":
                raise MagamError(E_STATE, f"'{t.get('title')}'는 지금 위임할 수 있는 작업이 아닙니다.")
            tasks.append(t)
    else:
        tasks = [t for t in deadline.get("tasks", [])
                 if t.get("status") == "todo" and t.get("owner") == "user" and t.get("auto_run")]
    if not tasks:
        raise MagamError(E_STATE, "자동 실행 가능한 대기 작업이 없습니다.")
    if len(tasks) > schema.MAX_ARTIFACTS_PER_RUN:
        raise MagamError(E_LIMIT, f"한 번에 실행할 수 있는 작업은 {schema.MAX_ARTIFACTS_PER_RUN}건입니다.")

    blocked = [t["title"] for t in tasks
               if not t.get("auto_run") or any(h in (t.get("title") or "") for h in EXTERNAL_HINTS)]
    if blocked:
        raise MagamError(E_APPROVAL_REQUIRED,
                         f"발송·제출·결제류 작업은 승인 없이 실행할 수 없습니다: {', '.join(blocked)}")

    # ---- 사전 동의(consent): 종류·자동 실행 모두 명시 동의가 있어야 초안을 만든다
    consent = doc["meta"]["settings"].get("consent") or {}
    allowed_kinds = set(consent.get("draft_kinds") or [])
    if not allowed_kinds:
        raise MagamError(E_APPROVAL_REQUIRED,
                         "초안 종류에 대한 사전 동의(draft_kinds)가 없습니다. 먼저 동의를 기록해 주세요.")
    if not task_ids and not consent.get("auto_run"):
        raise MagamError(E_APPROVAL_REQUIRED,
                         "초안 자동 실행에 대한 사전 동의(consent.auto_run)가 없습니다. "
                         "사용자가 동의하기 전에는 클릭 없이 초안을 만들지 않습니다.")
    for t in tasks:
        if t.get("artifact_kind") not in allowed_kinds:
            raise MagamError(E_APPROVAL_REQUIRED,
                             f"최초 동의에 없는 초안 종류({t.get('artifact_kind')})입니다. 재동의가 필요합니다.")

    run_id = "run-" + hashlib.sha256(f"{did}|{now}|{time.time_ns()}".encode()).hexdigest()[:8]
    for t in tasks:
        art = (builder(t, deadline, deadline.get("source_ids"), constraints) if builder
               else A.build_artifact(t, deadline, deadline.get("source_ids"), constraints))
        art["generated_at"] = T.to_iso(now)
        t["artifact"] = art
        t["owner"] = "agent"
        t["status"] = "awaiting_review"
        t["delegated_at"] = now
        t["delegate_selected"] = False
    doc["meta"]["runs"][did] = {
        "run_id": run_id, "task_ids": [t["task_id"] for t in tasks],
        "status": "awaiting_review", "started_at": T.to_iso(now), "finished_at": T.to_iso(now),
        "recovered": False, "expected_hours": r1(sum(float(t["hours"]) for t in tasks)),
    }
    # v0.5 — **초안 내용 버전**: 초안 본문이나 대상 작업이 바뀰 때만 오른다.
    #   같은 내용을 다시 만들면 버전이 그대로라 이미 받은 승인이 유지된다.
    draft_hash = artifact_digest({t["task_id"]: (t.get("artifact") or {}).get("body_markdown") or ""
                                  for t in tasks})
    if draft_hash != (deadline.get("draft_hash") or ""):
        deadline["draft_hash"] = draft_hash
        deadline["draft_version"] = int(deadline.get("draft_version") or 0) + 1
    deadline["status"] = "AWAITING_APPROVAL"
    schema.history_push(doc, did, now, "artifact",
                        f"결과물 {len(tasks)}건 생성 — 사용자 검토·승인 대기(발송·제출 안 함)")

    return {
        "ok": True, "run_id": run_id, "status": "awaiting_review",
        "deadline_id": did, "deadline_status": deadline["status"],
        "plan_version": int(deadline.get("plan_version") or 0),
        "draft_version": int(deadline.get("draft_version") or 0),
        "expected_hours": doc["meta"]["runs"][did]["expected_hours"],
        "review_hours": review_hours(deadline),
        "task_ids": [t["task_id"] for t in tasks],
        "artifacts": [{"task_id": t["task_id"], "kind": t["artifact"]["kind"],
                       "title": t["artifact"]["title"], "body_markdown": t["artifact"]["body_markdown"],
                       "assumptions": t["artifact"]["assumptions"],
                       "verify_points": t["artifact"]["verify_points"],
                       "source_refs": t["artifact"]["source_refs"],
                       # 초안 생성 방식·자료 부족·인용 검증(P1-9) — 승인 판단에 필요하다
                       "generation_mode": t["artifact"].get("generation_mode"),
                       "insufficient_materials": t["artifact"].get("insufficient_materials"),
                       "quote_verified": t["artifact"].get("quote_verified"),
                       "facts_verified": t["artifact"].get("facts_verified"),
                       "unverified_facts": t["artifact"].get("unverified_facts"),
                       "verification": t["artifact"].get("verification"),
                       "material_based": t["artifact"].get("material_based",
                                                            t["artifact"].get("generation_mode") != "template"),
                       "draft_status": t["artifact"].get("draft_status"),
                       "grounded_points": t["artifact"].get("grounded_points"),
                       "materials_used": t["artifact"].get("materials_used")} for t in tasks],
        "message": "초안을 만들어 '승인 대기'로 올렸습니다. 외부로 나간 것은 없습니다.",
    }


def _approve_run(doc: dict, deadline: dict, run: dict, now: int,
                 review_minutes: dict | None) -> dict:
    did = deadline["deadline_id"]
    run_task_ids = [str(tid) for tid in (run.get("task_ids") or [])]
    overrides: dict = {}
    if review_minutes is not None:
        if not isinstance(review_minutes, dict):
            raise MagamError(E_INPUT, "review_minutes는 작업ID→분 객체여야 합니다.")
        for tid, value in review_minutes.items():
            if str(tid) not in run_task_ids:
                raise MagamError(E_PARSE, f"이 실행에 없는 작업의 검토 시간입니다: {tid}")
            minutes = check_review_minutes(value, f"review_minutes[{tid}]")
            if minutes is not None:
                overrides[str(tid)] = minutes
    done_h = review_m = 0.0
    approved = []
    for tid in run.get("task_ids", []):
        t = schema.find_task(deadline, tid)
        if t is None or t.get("status") != "awaiting_review":
            continue
        art = t.get("artifact") or {}
        if not (art.get("body_markdown") or "").strip():
            raise MagamError(E_RUN_NOT_FOUND, "결과물 본문이 없어 승인할 수 없습니다(중단 실행).")
        if overrides and str(tid) in overrides:
            t["review_minutes"] = overrides[str(tid)]
        review_m += float(t.get("review_minutes") or 0)
        t["status"] = "done"
        t["done_at"] = now
        t["evidence"] = f"사용자 검토·승인 · 결과물 \"{art.get('title')}\" 확인"
        done_h += float(t.get("hours") or 0)
        art["approved"] = True
        approved.append(tid)
    if not approved:
        raise MagamError(E_RUN_NOT_FOUND, "승인 대기 중인 작업 결과물이 없습니다.")

    run["status"] = "approved"
    run["finished_at"] = T.to_iso(now)
    net = r2(done_h - review_m / 60.0)
    run["net_saved_hours"] = net
    all_done = all(t.get("status") == "done" for t in deadline.get("tasks", []))
    deadline["status"] = "VERIFIED" if all_done else "IN_PROGRESS"
    schema.history_push(doc, did, now, "approved",
                        f"결과물 승인 · 승인 기준 추정 순절감 {r1(net)}h"
                        f"(소요 {r1(done_h)}h − 검토 {int(review_m)}분) · 상태 {schema.STATUS[deadline['status']]}")
    return {
        "ok": True, "status": "approved", "deadline_id": did,
        "task_status": "done", "approved_task_ids": approved,
        "net_saved_hours": net, "expected_hours": r1(done_h), "review_minutes": int(review_m),
        "deadline_status": deadline["status"],
        "evidence": f"사용자 검토·승인 · 소요 {r1(done_h)}h − 검토 {int(review_m)}분 = {net}h",
        "message": "승인했습니다. 승인 기준 추정 순절감을 기록했습니다.",
    }


def _reject_run(doc: dict, deadline: dict, run: dict, now: int) -> dict:
    did = deadline["deadline_id"]
    for tid in run.get("task_ids", []):
        t = schema.find_task(deadline, tid)
        if t is None or t.get("status") != "awaiting_review":
            continue
        t["status"] = "todo"
        t["owner"] = "user"
        t["artifact"] = None
    run["status"] = "rejected"
    run["finished_at"] = T.to_iso(now)
    run["net_saved_hours"] = 0.0
    if deadline.get("status") == "AWAITING_APPROVAL":
        deadline["status"] = "IN_PROGRESS"
    schema.history_push(doc, did, now, "rejected", "결과물 반려 — 작업을 사용자에게 되돌림(순절감 0h)")
    return {"ok": True, "status": "rejected", "deadline_id": did, "net_saved_hours": 0.0,
            "deadline_status": deadline["status"], "message": "반려했습니다. 작업을 사용자에게 돌려놓았습니다."}


# =========================================================================== 승인 토큰
# 토큰은 `deadline_id + run_id + action + artifact_hash + exp`에 묶고 1회만 통한다.
# (이전 구현은 deadline_id만 묶어서 오래된 토큰을 새 실행에 재사용할 수 있었다.)
APPROVAL_TOKEN_VERSION = "v2"


def artifact_digest(artifacts) -> str:
    """결과물 본문·작업ID의 해시 — 승인 대상이 바뀌면 토큰도 통하지 않는다."""
    if isinstance(artifacts, dict):
        rows = [(str(k), str(v)) for k, v in sorted(artifacts.items())]
    else:
        rows = [(str(a.get("task_id")), (a.get("body_markdown") or a.get("text") or ""))
                for a in (artifacts or []) if isinstance(a, dict)]
    blob = "\n".join(f"{k}={v}" for k, v in rows)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def approval_scope(doc: dict, deadline_id: str, action: str = "approve") -> dict:
    """승인 범위 — 마감·실행·행동·결과물 해시를 하나로 묶는다."""
    run = (doc.get("meta", {}).get("runs") or {}).get(deadline_id) or {}
    deadline = schema.find_deadline(doc, deadline_id) or {}
    bodies = {}
    for tid in run.get("task_ids") or []:
        task = schema.find_task(deadline, tid) or {}
        bodies[str(tid)] = ((task.get("artifact") or {}).get("body_markdown") or "")
    return {"deadline_id": deadline_id, "run_id": run.get("run_id") or "",
            "action": action, "artifact_hash": artifact_digest(bodies)}


def send_approval_scope(channel: str, text: str) -> dict:
    return {"deadline_id": "", "run_id": "", "action": f"send:{channel}",
            "artifact_hash": hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:24]}


def canonical_scope(scope: dict) -> str:
    return "|".join(str(scope.get(key, "")) for key in
                    ("deadline_id", "run_id", "action", "artifact_hash"))


def make_approval_token(secret: str, scope: dict, exp_ms: int | None = None,
                        ttl_minutes: int = DEFAULT_APPROVAL_TTL_MINUTES,
                        now: int | None = None) -> str:
    """승인 토큰 하나를 만든다. `scope`는 dict여야 한다(문자열 범위는 더 이상 쓰지 않는다)."""
    if not isinstance(scope, dict):
        raise MagamError(E_INPUT, "승인 범위(scope)는 dict여야 합니다(deadline_id·run_id·action·artifact_hash).")
    if not secret:
        raise MagamError(E_APPROVAL_REQUIRED, "승인 비밀키(MAGAM_APPROVAL_SECRET)가 없어 토큰을 만들 수 없습니다.")
    if exp_ms is None:
        base = int(now if now is not None else T.now_ms())
        exp_ms = base + max(1, int(ttl_minutes)) * T.MINUTE_MS
    exp_ms = int(exp_ms)
    digest = hashlib.sha256(f"{secret}|{canonical_scope(scope)}|{exp_ms}".encode("utf-8")).hexdigest()[:24]
    return f"{APPROVAL_TOKEN_VERSION}.{exp_ms}.{digest}"


def issue_approval(doc: dict, deadline_id: str, secret: str, action: str = "approve",
                   now: int | None = None, ttl_minutes: int = DEFAULT_APPROVAL_TTL_MINUTES) -> dict:
    """현재 실행·결과물에 묶인 승인 객체를 만든다(사용자 승인 화면·테스트가 쓴다)."""
    scope = approval_scope(doc, deadline_id, action)
    token = make_approval_token(secret, scope, now=now, ttl_minutes=ttl_minutes)
    return {"token": token, "scope": scope, "approved_by": "user"}


def issue_send_approval(secret: str, channel: str, text: str, now: int | None = None,
                        ttl_minutes: int = DEFAULT_APPROVAL_TTL_MINUTES) -> dict:
    scope = send_approval_scope(channel, text)
    return {"token": make_approval_token(secret, scope, now=now, ttl_minutes=ttl_minutes),
            "scope": scope, "approved_by": "user"}


def _approval_secret(settings: dict | None) -> str:
    return ((settings or {}).get("approval_secret")
            or os.environ.get("MAGAM_APPROVAL_SECRET") or "")


def _used_tokens(doc: dict | None) -> list:
    if not isinstance(doc, dict):
        return []
    used = (doc.get("meta") or {}).get("approval_used")
    return used if isinstance(used, list) else []


def _require_approval(approval: dict | None, scope: dict, settings: dict | None,
                      now: int | None = None, doc: dict | None = None) -> str:
    """승인 토큰 검증 — 형식·서명·범위·만료·1회 사용을 모두 본다. 쓴 토큰 id를 돌려준다."""
    secret = _approval_secret(settings)
    approval = approval or {}
    token = (approval.get("token") or "").strip()
    if not secret:
        raise MagamError(E_APPROVAL_REQUIRED,
                         "승인 비밀키(MAGAM_APPROVAL_SECRET)가 없어 승인을 검증할 수 없습니다.")
    if not token:
        raise MagamError(E_APPROVAL_REQUIRED, "사용자 승인 토큰이 없습니다.")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != APPROVAL_TOKEN_VERSION:
        raise MagamError(E_APPROVAL_REQUIRED,
                         "승인 토큰 형식이 올바르지 않습니다(마감·실행·결과물에 묶인 토큰이 필요합니다).")
    try:
        exp_ms = int(parts[1])
    except ValueError as exc:
        raise MagamError(E_APPROVAL_REQUIRED, "승인 토큰의 만료 시각을 읽을 수 없습니다.") from exc
    at = int(now if now is not None else T.now_ms())
    if at > exp_ms:
        raise MagamError(E_APPROVAL_REQUIRED,
                         f"승인 토큰이 만료되었습니다({T.fmt_datetime_ko(exp_ms)}까지 유효).",
                         detail={"expired_at": T.to_iso(exp_ms)})
    expected = make_approval_token(secret, scope, exp_ms=exp_ms)
    if not secrets_compare(token, expected):
        raise MagamError(E_APPROVAL_REQUIRED,
                         "승인 토큰이 지금 실행·결과물·완료 작업 목록과 맞지 않습니다"
                         "(대상·실행·결과물·완료 목록이 바뀌었습니다).")
    token_id = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    if token_id in _used_tokens(doc):
        raise MagamError(E_APPROVAL_REQUIRED, "이미 사용된 승인 토큰입니다(1회용).")
    return token_id


def secrets_compare(a: str, b: str) -> bool:
    """타이밍 공격을 피하는 문자열 비교(표준 라이브러리)."""
    import hmac
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


def _record_approval_use(doc: dict, token_id: str | None) -> None:
    if not token_id or not isinstance(doc, dict):
        return
    used = doc.setdefault("meta", {}).setdefault("approval_used", [])
    if not isinstance(used, list):
        used = doc["meta"]["approval_used"] = []
    if token_id not in used:
        used.append(token_id)
    del used[:-200]          # 기록은 최근 200개만



# =========================================================================== §4.5 브리핑
def _ensure_notify_day(doc: dict, now: int) -> dict:
    notify = doc["meta"]["notify"]
    key = T.day_key(now)
    if notify.get("dayKey") != key:
        notify.update({"dayKey": key, "generalSent": 0, "urgentSent": 0, "sentSigs": []})
    notify.setdefault("sentSigs", [])
    notify.setdefault("bands", {})
    notify.setdefault("reqSigs", {})
    return notify


def req_sig(deadline: dict) -> str:
    parts = []
    for t in deadline.get("tasks", []):
        mark = "x" if t.get("delegable") is False else "o"
        parts.append(f"{mark}{str(t.get('task_id'))[-4:]}:{1 if t.get('status') == 'done' else 0}")
    return ",".join(sorted(parts))


def signature(doc: dict, deadline: dict, now: int, model: TimeModel | None = None) -> str:
    model = model or TimeModel(now, doc["meta"]["settings"].get("daily_hours", 4))
    overdue_flag = 1 if (deadline.get("due_ms") is not None and deadline["due_ms"] <= now) else 0
    return "|".join([str(deadline.get("deadline_id")), str(deadline.get("status")),
                     str(deadline.get("due_ms")), model.score(deadline)["band"],
                     str(overdue_flag), req_sig(deadline)])


def urgent_reason(doc: dict, deadline: dict, now: int, model: TimeModel | None = None,
                  notify: dict | None = None) -> str | None:
    """긴급 예외 5종: ①오늘 ②6시간 ③등급 상승 ④마감 초과 전환 ⑤필수 요건 변경.

    `notify`를 주면 그 날짜 키(보안 시각 기준)를 그대로 쓴다 — 데모 now와 발송 한도 날짜를 섞지 않는다.
    """
    if not is_open(deadline):
        return None
    due = deadline.get("due_ms")
    if due is None:
        return None
    if due <= now:
        return "마감 초과 전환"
    if T.day_diff(due, now) == 0:
        return "오늘 마감"
    model = model or TimeModel(now, doc["meta"]["settings"].get("daily_hours", 4))
    notify = notify if notify is not None else _ensure_notify_day(doc, now)
    score = model.score(deadline)
    prev = notify["bands"].get(deadline["deadline_id"])
    if prev and band_rank(score["band"]) > band_rank(prev):
        ko = {"low": "낮음", "mid": "보통", "high": "높음"}
        return f"위험 등급 상승({ko.get(prev)}→{ko.get(score['band'])})"
    prev_req = notify["reqSigs"].get(deadline["deadline_id"])
    if prev_req and prev_req != req_sig(deadline):
        return "필수 요건 변경"
    if (due - now) <= URGENT_ETA_HOURS * T.HOUR_MS:
        return "6시간 이내 마감"
    return None


def send_briefing_plan(doc: dict, now: int, daily_hours: float | None = None,
                       model: TimeModel | None = None, quota_now: int | None = None,
                       notify: dict | None = None) -> dict:
    """발송 계획 — 일반 3회/일, 긴급은 한도 제외·서명 중복 차단, 마감초과는 분리.

    `now`는 **계산용**(데모·테스트) 시각이고, 발송 한도·중복 서명의 날짜 키는
    `quota_now`(실운영에서는 서버 실제 시각)로 정한다. 주어지지 않으면 `now`를 쓴다.
    """
    daily = daily_hours if daily_hours is not None else doc["meta"]["settings"].get("daily_hours", 4)
    model = model or TimeModel(now, daily)
    model.daily_hours = float(daily or model.daily_hours)
    doc["meta"]["settings"]["daily_hours"] = model.daily_hours
    refresh_overdue(doc, now)          # due <= now 는 자동 마감초과(§3.5) — 계획 전에 맞춘다
    notify = notify if notify is not None else _ensure_notify_day(
        doc, int(quota_now if quota_now is not None else now))
    deadlines = doc.get("deadlines", [])

    active = [d for d in deadlines if d.get("status") in schema.ACTIONABLE]
    action = [d for d in active if model.needs_user(d, deadlines)]
    overdue = [d for d in deadlines if is_overdue(d, now)]
    over_recoverable = [d for d in overdue if d.get("recoverable") != "no"]
    over_dead = [d for d in overdue if d.get("recoverable") == "no"]
    review = [d for d in deadlines
              if (doc["meta"]["runs"].get(d["deadline_id"]) or {}).get("status") == "awaiting_review"]
    action_ids = {id(d) for d in action}
    normal = [d for d in active if d.get("due_ms") is not None and d["due_ms"] > now
              and id(d) not in action_ids]

    sent = set(notify.get("sentSigs") or [])
    fresh = [d for d in action if signature(doc, d, now, model) not in sent]
    fresh_over = [d for d in overdue if signature(doc, d, now, model) not in sent]

    urgent = [d for d in fresh if urgent_reason(doc, d, now, model, notify=notify)]
    general = [d for d in fresh if not urgent_reason(doc, d, now, model, notify=notify)]
    urgent_over = [d for d in fresh_over if d.get("status") == "OVERDUE"]

    used = int(notify.get("generalSent") or 0)
    remaining = max(0, GENERAL_MAX_PER_DAY - used)
    take_general = general if remaining > 0 else []
    blocked = general if remaining == 0 else []

    return {
        "now": T.to_iso(now),
        "action": model.sort_by_score(action),
        "urgent": model.sort_by_score(urgent),
        "general": model.sort_by_score(general),
        "take_general": model.sort_by_score(take_general),
        "blocked_general": model.sort_by_score(blocked),
        "overdue": sort_by_due(overdue),
        "overdue_recoverable": sort_by_due(over_recoverable),
        "overdue_dead": sort_by_due(over_dead),
        "urgent_overdue": sort_by_due(urgent_over),
        "review": model.sort_by_score(review),
        "normal": normal,
        "dedupe_skipped": len(action) - len(fresh),
        "quota": {"used": used, "max": GENERAL_MAX_PER_DAY, "remaining": remaining,
                  "urgent_used": int(notify.get("urgentSent") or 0),
                  "day": notify.get("dayKey")},
        "notify": notify,
    }


def _constraint_line(deadline: dict) -> str | None:
    """하루 제출 횟수 제한·배분 규칙 한 줄 — 없으면 None(기존 마감 문구 그대로)."""
    constraints = [str(c) for c in (deadline.get("constraints") or [])]
    bits = []
    # 제약 문장이 이미 '2회 제한'을 말하면 숫자를 또 붙이지 않는다(같은 말 반복 금지).
    if deadline.get("daily_limit") and not any("회 제한" in c for c in constraints):
        bits.append(f"하루 {int(deadline['daily_limit'])}회 제한")
    bits += constraints
    return ("   · 제약: " + " · ".join(bits)) if bits else None


def _item_line(doc: dict, deadline: dict, now: int, idx: int, model: TimeModel) -> list[str]:
    score = model.score(deadline)
    done = len([t for t in deadline.get("tasks", []) if t.get("status") == "done"])
    total = len(deadline.get("tasks", []))
    lines = [
        f"{idx}. {deadline.get('name')} · {T.fmt_datetime_ko(deadline.get('due_ms'))} "
        f"({T.dday_label(deadline.get('due_ms'), now)}) · {schema.STATUS.get(deadline.get('status'))}",
        f"   · 작업 {done}/{total} 완료 · 남은 사용자 작업 {r1(need_hours(deadline))}h"
        + (f"(검토 {r1(review_hours(deadline))}h 포함)" if review_hours(deadline) else "")
        + f" · 위임 예상 절감 {r1(est_saved_hours(deadline))}h",
        f"   · 우선순위 {score['total']} (임박 {score['urge']} · 손실 {score['loss']} · "
        f"준비 {score['prep']} · 복구 {score['rec']})",
    ]
    constraint = _constraint_line(deadline)
    if constraint:
        lines.append(constraint)
    if deadline.get("needs_confirm") and not deadline.get("conflict"):
        lines.append("   → 확인 필요: 마감일이 확정되지 않았습니다. 알려 주세요.")
    elif deadline.get("conflict"):
        lines.append("   → 확인 필요: 출처 간 날짜가 다릅니다 — 확인해 주세요.")
    elif deadline.get("status") == "AWAITING_APPROVAL":
        lines.append("   → Agent 결과물 검토·승인 대기")
    elif deadline.get("questions"):
        lines.append(f"   → 확인 질문: {deadline['questions'][0]}")
    else:
        start = model.recommended_start(deadline)
        if start is not None and start <= now:
            lines.append("   → 오늘 착수 필요")
    return lines


def compose_briefing(doc: dict, plan: dict, now: int, mode: str = "demo",
                     model: TimeModel | None = None, notify: dict | None = None) -> str:
    model = model or TimeModel(now, doc["meta"]["settings"].get("daily_hours", 4))
    p = T.parts(now)
    head = "[시뮬레이션] " if mode == "demo" else ""
    lines = [f"{head}[마감지킴이] {p.mo}월 {p.da}일({T.DOW_KO[p.dow]}) {p.h:02d}:{p.mi:02d} KST", ""]

    urgent_all = plan["urgent"] + plan["urgent_overdue"]
    urgent_ids = {d["deadline_id"] for d in urgent_all}
    if urgent_all:
        lines.append(f"■ 긴급 (긴급 예외 · 오늘 일반 한도와 무관) {len(urgent_all)}건")
        for i, d in enumerate(urgent_all, start=1):
            why = "마감 초과 전환" if d.get("deadline_id") in {x["deadline_id"] for x in plan["urgent_overdue"]} \
                else (urgent_reason(doc, d, now, model, notify=notify) or "긴급")
            lines.append(f"{i}. {d.get('name')} · {T.fmt_datetime_ko(d.get('due_ms'))} "
                         f"({T.dday_label(d.get('due_ms'), now)}) · 사유: {why}")
            lines.append(f"   · 남은 사용자 작업 {r1(need_hours(d))}h · "
                         f"우선순위 {model.score(d)['total']}점")
            constraint = _constraint_line(d)
            if constraint:
                lines.append(constraint)
        lines.append("")

    general = plan["take_general"]
    lines.append(f"■ 사용자가 개입해야 할 일 {len(general)}건 (위험 항목 전부 포함)")
    if not general:
        if plan["blocked_general"]:
            lines.append(f"  오늘 일반 발송 {GENERAL_MAX_PER_DAY}/{GENERAL_MAX_PER_DAY}회를 모두 써서 "
                         f"{len(plan['blocked_general'])}건은 다음 발송으로 미뤘습니다.")
        else:
            lines.append("  없습니다.")
    for i, d in enumerate(general, start=1):
        lines.extend(_item_line(doc, d, now, i, model))

    if plan["review"]:
        lines += ["", f"■ Agent 결과물 승인 대기 {len(plan['review'])}건"]
        for d in plan["review"]:
            run = doc["meta"]["runs"].get(d["deadline_id"]) or {}
            lines.append(f"- {d.get('name')} · {len(run.get('task_ids') or [])}개 작업 결과물"
                         f" · 검토 예상 {r1(review_hours(d))}h")

    shown_overdue = [d for d in plan["overdue"] if d["deadline_id"] not in urgent_ids]
    if shown_overdue:
        lines.append("")
        rec = [d for d in shown_overdue if d.get("recoverable") != "no"]
        dead = [d for d in shown_overdue if d.get("recoverable") == "no"]
        if rec:
            lines.append(f"■ 마감 초과 — 복구 가능 {len(rec)}건"
                         + (f" (신규 전환 {len(plan['urgent_overdue'])}건은 위 긴급 구역에 포함)"
                            if plan["urgent_overdue"] else ""))
            for d in rec:
                lines.append(f"- {d.get('name')} · 마감 {T.fmt_datetime_ko(d.get('due_ms'))} · 연장·추가접수 문의 가능")
        if dead:
            lines.append(f"■ 마감 초과 — 복구 불가 {len(dead)}건 (종료 처리 제안)")
            for d in dead:
                lines.append(f"- {d.get('name')} · 마감 {T.fmt_datetime_ko(d.get('due_ms'))} · 다음 주기로 재등록")

    lines += [
        "",
        f"※ 완료 요약 — {_receipt_summary(doc.get('deadlines', []))}.",
        f"※ 정상 진행 {len(plan['normal'])}건은 알리지 않았습니다. 오늘 일반 발송 "
        f"{plan['quota']['used']}/{GENERAL_MAX_PER_DAY}회 · 긴급 {plan['quota']['urgent_used']}회.",
        "※ 실제 발송 아님 — 문구 생성까지입니다." if mode == "demo" else "",
    ]
    return "\n".join(lines).strip()


def send_briefing(doc: dict, now: int, channel: str = "none", dry_run: bool = True,
                  mode: str = "demo", approval: dict | None = None,
                  settings: dict | None = None, sender=None, holidays=None,
                  busy_intervals=None, security_now: int | None = None) -> dict:
    """브리핑 생성·발송. dry_run 기본, 발송은 사전 동의 범위 + 실제 어댑터가 있을 때만.

    **실제 발송 어댑터(`sender`)가 없으면 절대 `sent=true`를 돌려주지 않는다** —
    발송 횟수·중복 서명도 저장하지 않고 `E_NOT_CONNECTED`로 실패한다(허위 성공 금지).

    `now`는 계산·데모용이고, **발송 한도 날짜·승인 토큰 만료·감사 로그는 `security_now`**
    (서버 실제 시각)를 쓴다. 주어지지 않으면 `now`를 쓴다(단위 테스트·순수 함수 호출).
    """
    sec = int(security_now if security_now is not None else now)
    model = TimeModel(now, doc["meta"]["settings"].get("daily_hours", 4),
                      holidays=holidays, busy_intervals=busy_intervals)
    plan = send_briefing_plan(doc, now, model=model, quota_now=sec)
    urgent_all = plan["urgent"] + plan["urgent_overdue"]
    take_general = plan["take_general"]

    if not urgent_all and not take_general:
        if plan["blocked_general"]:
            raise MagamError(E_LIMIT,
                             f"오늘 일반 발송 {GENERAL_MAX_PER_DAY}회를 모두 사용했습니다. "
                             f"긴급 예외가 생기면 횟수와 무관하게 발송합니다.")
        return {"ok": True, "sent": False, "dry_run": dry_run, "reason": "nothing_new",
                "message": "새로 알릴 항목이 없습니다(같은 서명으로 이미 발송).",
                "plan_summary": _plan_summary(plan)}

    text = compose_briefing(doc, plan, now, mode=mode, model=model, notify=plan.get("notify"))
    counts = {"general": len(take_general), "urgent": len(urgent_all),
              "urgent_overdue": len(plan["urgent_overdue"]), "overdue_shown": len(plan["overdue"])}

    if dry_run:
        return {"ok": True, "sent": False, "dry_run": True, "channel": channel,
                "text": text, "counts": counts, "plan_summary": _plan_summary(plan),
                "quota": plan["quota"], "message": "미리보기입니다. 발송하지 않았습니다."}

    # ---- 서버 측 강제 ①: 사전 동의된 채널만 (무조건 허용 집합 없음)
    if channel == "none":
        raise MagamError(E_INPUT, "발송하려면 channel을 지정해야 합니다(kakao_self·email).")
    consent = ((doc["meta"]["settings"].get("consent") or {}).get("briefing") or {})
    allowed_channels = consented_channels(consent)
    if channel not in allowed_channels:
        raise MagamError(E_APPROVAL_REQUIRED,
                         f"'{channel}' 채널은 사전 동의 범위가 아닙니다"
                         f"(동의된 채널: {', '.join(sorted(allowed_channels)) or '없음'}). 재동의가 필요합니다.")

    # ---- 서버 측 강제 ②: 실제 발송 어댑터가 없으면 허위 성공을 만들지 않는다
    adapter = sender if sender is not None else (settings or {}).get("sender")
    if adapter is None:
        raise MagamError(
            E_NOT_CONNECTED,
            "실제 발송 어댑터가 연결되어 있지 않아 발송하지 않았습니다(sent=false). "
            "미리보기는 dry_run=true로 받고, 발송 어댑터를 연결한 뒤 다시 호출해 주세요.",
            detail={"sent": False, "dry_run": False, "channel": channel})

    token_id = None
    if (settings or {}).get("require_send_approval") or \
            (doc["meta"]["settings"].get("require_send_approval")):
        token_id = _require_approval(approval, send_approval_scope(channel, text),
                                     settings, now=sec, doc=doc)

    delivery = _deliver(adapter, channel, text, now)      # 실패하면 여기서 멈춘다(집계·서명 저장 없음)

    notify = _ensure_notify_day(doc, sec)                 # 한도·중복은 서버 실제 날짜 기준
    # 일반·긴급을 **분리 집계**한다(혼합 발송에서 긴급 횟수가 누락되지 않게).
    if take_general:
        notify["generalSent"] = int(notify.get("generalSent") or 0) + 1
    if urgent_all:
        notify["urgentSent"] = int(notify.get("urgentSent") or 0) + 1

    notify["lastSentAt"] = T.to_iso(sec)
    targets = urgent_all + take_general + plan["overdue"]
    seen = set()
    sent_sigs: list[str] = []
    for d in targets:
        did = d["deadline_id"]
        if did in seen:
            continue
        seen.add(did)
        sig = signature(doc, d, now, model)
        if sig not in notify["sentSigs"]:
            notify["sentSigs"].append(sig)
        if sig not in sent_sigs:
            sent_sigs.append(sig)
        notify["bands"][did] = model.score(d)["band"]
        notify["reqSigs"][did] = req_sig(d)
        schema.history_push(doc, did, now, "notified",
                            f"브리핑 발송({channel}) · "
                            f"{'긴급' if d in urgent_all else '일반'}"
                            + ("·마감초과" if d in plan["urgent_overdue"] else ""))
    _record_approval_use(doc, token_id)
    audit(doc, "send_briefing", sec, channel=channel, general=len(take_general),
          urgent=len(urgent_all), approved=bool(token_id), message_id=delivery.get("message_id"))

    kind = ("mixed" if (take_general and urgent_all)
            else "urgent" if urgent_all
            else "regular" if plan["quota"]["used"] == 0 else "change")
    return {"ok": True, "sent": True, "dry_run": False, "channel": channel, "text": text,
            "kind": kind, "counts": counts, "delivery": delivery,
            "quota": {"used": notify["generalSent"], "max": GENERAL_MAX_PER_DAY,
                      "urgent_used": notify["urgentSent"], "day": notify.get("dayKey")},
            "sent_signatures": sent_sigs,
            "security_now": T.to_iso(sec),
            "plan_summary": _plan_summary(plan),
            "message": "본인에게 브리핑 1통을 보냈습니다(사전 동의 범위)."}


def consented_channels(consent: dict | None) -> set:
    """사전 동의에 **명시된** 채널만. 비어 있으면 아무 채널도 허용되지 않는다."""
    consent = consent or {}
    out = set()
    for value in [consent.get("channel"), *(consent.get("channels") or [])]:
        if isinstance(value, str) and value in SEND_CHANNELS:
            out.add(value)
    return out


def _deliver(adapter, channel: str, text: str, now: int) -> dict:
    """발송 어댑터 호출 — 성공(sent=true)을 확인해야만 집계·서명을 남긴다."""
    send = getattr(adapter, "send", None)
    if not callable(send):
        raise MagamError(E_NOT_CONNECTED, "발송 어댑터에 send(channel, text)가 없습니다(sent=false).")
    try:
        result = send(channel=channel, text=text, now=now)
    except MagamError:
        raise
    except Exception as exc:                 # 네트워크·형식 등
        raise MagamError(E_NOT_CONNECTED, f"발송 어댑터 호출이 실패했습니다(sent=false): {exc}",
                         detail={"sent": False, "channel": channel}) from exc
    if not isinstance(result, dict) or not (result.get("ok") and result.get("sent")):
        raise MagamError(E_NOT_CONNECTED,
                         "발송 어댑터가 전송 완료를 확인하지 못했습니다(sent=false).",
                         detail={"sent": False, "channel": channel,
                                 "adapter": getattr(adapter, "name", "adapter"),
                                 "adapter_result": {k: v for k, v in (result or {}).items()
                                                    if k in ("ok", "sent", "code", "message")}})
    return {"adapter": getattr(adapter, "name", "adapter"),
            "message_id": result.get("message_id") or result.get("id"),
            "sent_at": T.to_iso(now)}


def _plan_summary(plan: dict) -> dict:
    return {
        "action": len(plan["action"]),
        "urgent": len(plan["urgent"]) + len(plan["urgent_overdue"]),
        "general": len(plan["take_general"]),
        "blocked_general": len(plan["blocked_general"]),
        "overdue": len(plan["overdue"]),
        "review": len(plan["review"]),
        "normal": len(plan["normal"]),
        "dedupe_skipped": plan["dedupe_skipped"],
    }


# =========================================================================== §4.3 위험·일정
def _receipt_summary(deadlines: list[dict]) -> str:
    """완료 요약 — 증거 기반 접수와 사용자 확인을 섞지 않는다(v0.5)."""
    receipt = len([d for d in deadlines if d.get("status") == "CONFIRMED"])
    user = len([d for d in deadlines if d.get("status") == "USER_CONFIRMED"])
    return f"증거 기반 접수 {receipt}건 / 사용자 확인 {user}건"


def compute_risk_and_schedule(doc: dict, now: int, daily_hours: float | None = None,
                              scope: str = "open", deadline_ids: list[str] | None = None,
                              holidays=None, busy_intervals=None) -> dict:
    daily = float(daily_hours if daily_hours is not None else doc["meta"]["settings"].get("daily_hours", 4))
    doc["meta"]["settings"]["daily_hours"] = daily
    model = TimeModel(now, daily, holidays=holidays, busy_intervals=busy_intervals)
    refresh_overdue(doc, now)
    recovered = recover_interrupted_runs(doc, now)

    deadlines = doc.get("deadlines", [])
    cumulative = model.cumulative(deadlines)          # 한 번만 계산해 모든 판단이 공유한다
    delegation = model.delegation_plan(deadlines)     # 누적 부족을 메우는 위임 선택(읽기 전용)
    delegate_tasks = {(s["deadline_id"], s["task_id"]) for s in delegation["selected"]}

    items = []
    warnings: list[str] = []
    for d in deadlines:
        if scope == "open" and d.get("status") not in schema.ACTIONABLE:
            continue
        if deadline_ids and d["deadline_id"] not in deadline_ids:
            continue
        score = model.score(d)
        row = model.row_for(deadlines, d.get("due_ms"))
        items.append({
            "deadline_id": d["deadline_id"],
            "name": d.get("name"),
            "due": T.to_iso(d.get("due_ms")),
            "due_label": T.fmt_datetime_ko(d.get("due_ms")),
            "status": d.get("status"),
            "status_ko": schema.STATUS.get(d.get("status")),
            "score": score["total"],
            "band": score["band"],
            "score_parts": {"urge": score["urge"], "loss": score["loss"],
                            "prep": score["prep"], "rec": score["rec"]},
            "need_hours": need_hours(d),
            "review_hours": review_hours(d),
            "pending_saved_hours": pending_saved_hours(d),
            "est_saved_hours": est_saved_hours(d),
            "actual_saved_hours": actual_saved_hours(d),
            "prep_ratio": score["prep_ratio"],
            "workable": score["workable"],
            "recommended_start": T.to_iso(model.recommended_start(d)),
            "needs_user": model.needs_user(d, deadlines),
            "cumulative_deficit": row["deficit"] if row else 0.0,
            "cumulative_deficit_after": row["deficit_after"] if row else 0.0,
            "delegation_candidates": [t["task_id"] for t in d.get("tasks", [])
                                      if (d["deadline_id"], t.get("task_id")) in delegate_tasks],
            "deficit": row["deficit"] if row else 0.0,
            "deficit_after": row["deficit_after"] if row else 0.0,
            "needs_confirm": bool(d.get("needs_confirm")),
            "conflict": len(d.get("conflict") or []),
            "questions": d.get("questions") or [],
            "due_text": d.get("due_text") or "",
            "daily_limit": d.get("daily_limit"),
            "constraints": list(d.get("constraints") or []),
            "plan_version": int(d.get("plan_version") or 0),
            "draft_version": int(d.get("draft_version") or 0),
            "scored": score["scored"],
        })
        if d.get("needs_confirm"):
            warnings.append(f"{d['name']}: 마감일 확인 필요")
        if d.get("conflict"):
            warnings.append(f"{d['name']}: 출처 충돌 {len(d['conflict'])}건")
        if d.get("due_ms") is None:
            warnings.append(f"{d['name']}: 날짜 없음 — 점수·누적에서 제외")

    items.sort(key=lambda x: (-x["score"], x["due"] or ""))

    plan_summary = send_briefing_plan(doc, now, daily, model=model)
    overdue = [d for d in deadlines if is_overdue(d, now)]
    total_need = sum(i["need_hours"] for i in items if i["status"] in schema.ACTIONABLE)
    return {
        "ok": True,
        "now": T.to_iso(now),
        "daily_hours": daily,
        "items": items,
        "cumulative": {
            "rows": cumulative["rows"],
            "worst": cumulative["worst"],
            "worst_after": cumulative["worst_after"],
            "totals": cumulative["totals"],
            "count": cumulative["count"],
        },
        "briefing": {
            "action": len(plan_summary["action"]),
            "review": len(plan_summary["review"]),
            "overdue_recoverable": len(plan_summary["overdue_recoverable"]),
            "overdue_dead": len(plan_summary["overdue_dead"]),
            "normal_count": len(plan_summary["normal"]),
            "urgent": len(plan_summary["urgent"]) + len(plan_summary["urgent_overdue"]),
            "general": len(plan_summary["take_general"]),
        },
        "quota": plan_summary["quota"],
        "delegation": delegation,
        "totals": {
            "need_hours": r1(total_need),
            "review_hours": r1(sum(i["review_hours"] for i in items)),
            "overdue_count": len(overdue),
            "needs_confirm_count": len([d for d in deadlines if d.get("needs_confirm")]),
            "confirmed_count": len([d for d in deadlines if d.get("status") == "CONFIRMED"]),
            # v0.5 — "증거 기반 접수 N건 / 사용자 확인 M건"으로 나눠 센다.
            "receipt_confirmed_count": len([d for d in deadlines if d.get("status") == "CONFIRMED"]),
            "user_confirmed_count": len([d for d in deadlines if d.get("status") == "USER_CONFIRMED"]),
            "receipt_summary": _receipt_summary(deadlines),
        },
        "recovered_runs": recovered,
        "warnings": warnings,
        "time_model": {
            "holidays": sorted(model.holidays),
            "holiday_count": len(model.holidays),
            "busy_intervals": len(model.busy_intervals),
            "busy_rejected": model.rejected_busy,
            "busy_hours_total": r1(sum((b - a) for a, b in model.busy_intervals) / T.HOUR_MS),
            "note": "holidays·busy_intervals가 주어질 때만 영업일에서 공휴일을 빼고 작업창 안 점유 시간을 감산한다.",
        },
    }


# =========================================================================== KPI
def kpi_summary(doc: dict) -> dict:
    """동결 4대 KPI 중 저장 데이터로 계산 가능한 K1·K3 (n을 함께 돌려준다)."""
    deadlines = doc.get("deadlines", [])
    confirmed = [d for d in deadlines if d.get("status") == "CONFIRMED"]
    on_time = [d for d in confirmed if d.get("on_time") is True]
    denominator = [d for d in deadlines
                   if d.get("status") in ("CONFIRMED", "USER_CONFIRMED", "OVERDUE", "CLOSED", "DROPPED")]
    generated = approved = 0
    for d in deadlines:
        for t in d.get("tasks", []):
            if t.get("artifact"):
                generated += 1
                if (t.get("artifact") or {}).get("approved"):
                    approved += 1
    return {
        "K1_on_time_rate": {"value": (len(on_time) / len(denominator)) if denominator else None,
                            "numerator": len(on_time), "n": len(denominator)},
        "K3_draft_adoption": {"value": (approved / generated) if generated else None,
                              "numerator": approved, "n": generated},
    }
