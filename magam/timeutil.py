"""KST 고정 시간 유틸.

데모 `src22/app.js`가 쓰는 방식(epoch ms + KST 오프셋 고정)을 그대로 옮겨
같은 입력에 같은 수치가 나오게 한다. 서버의 로컬 타임존·서머타임과 무관하다.

규칙(청사진 §4.0)
  - 외부 표기: ISO 8601 + `+09:00`
  - 내부 계산: epoch ms(int)
  - 저장: ISO 8601 + `+09:00`
"""
from __future__ import annotations

import datetime as _dt
import time
from collections import namedtuple

KST = _dt.timezone(_dt.timedelta(hours=9))
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
MINUTE_MS = 60_000
WORK_WINDOW_HOURS = 13.0          # 하루 작업 창 09:00–22:00
WORK_START_HOUR = 9
WORK_END_HOUR = 22
WORK_WINDOW_MS = int(WORK_WINDOW_HOURS * HOUR_MS)
DOW_KO = ("일", "월", "화", "수", "목", "금", "토")

Parts = namedtuple("Parts", "y mo da h mi s dow")


# --------------------------------------------------------------------------- 기본 변환
def parts(ms: int) -> Parts:
    d = _dt.datetime.fromtimestamp(ms / 1000.0, KST)
    return Parts(d.year, d.month, d.day, d.hour, d.minute, d.second, (d.weekday() + 1) % 7)


def to_ms(y: int, mo: int, da: int, h: int = 0, mi: int = 0, s: int = 0) -> int:
    d = _dt.datetime(int(y), int(mo), int(da), int(h), int(mi), int(s), tzinfo=KST)
    return int(round(d.timestamp() * 1000))


def now_ms() -> int:
    return int(time.time() * 1000)


def start_of_day(ms: int) -> int:
    p = parts(ms)
    return to_ms(p.y, p.mo, p.da)


def end_of_day(ms: int) -> int:
    p = parts(ms)
    return to_ms(p.y, p.mo, p.da, 23, 59)


def day_key(ms: int) -> str:
    p = parts(ms)
    return f"{p.y}-{p.mo:02d}-{p.da:02d}"


def add_days(ms: int, n: int) -> int:
    # KST는 고정 오프셋(서머타임 없음)이라 ms 덧셈이 곧 날짜 덧셈이다.
    return ms + n * DAY_MS


def is_weekend(ms: int) -> bool:
    return parts(ms).dow in (0, 6)


def normalize_holidays(holidays) -> frozenset:
    """`YYYY-MM-DD`(또는 epoch ms) 목록을 날짜 키 집합으로. 없으면 빈 집합."""
    out = set()
    for h in holidays or ():
        if h is None or h == "":
            continue
        if isinstance(h, (int, float)):
            out.add(day_key(int(h)))
            continue
        s = str(h).strip()
        if not s:
            continue
        try:
            out.add(_dt.date.fromisoformat(s[:10]).isoformat() if len(s) >= 10 else s)
        except ValueError:
            continue
    return frozenset(out)


def is_holiday(ms: int, holidays=None) -> bool:
    """공휴일 여부(주말과 별개). 빈 값이면 항상 False — 기존 동작과 같다."""
    if not holidays:
        return False
    hol = holidays if isinstance(holidays, frozenset) else normalize_holidays(holidays)
    return day_key(ms) in hol


def is_business_day(ms: int, holidays=None) -> bool:
    """평일이고 공휴일이 아닌 날."""
    return not is_weekend(ms) and not is_holiday(ms, holidays)


def day_diff(due: int, now: int) -> int:
    """달력 날짜 차이(마감일 - 오늘). 데모 dayDiff()와 같다."""
    return int(round((start_of_day(due) - start_of_day(now)) / DAY_MS))


# --------------------------------------------------------------------------- 영업일
def business_days_after(ms: int, n: int, holidays=None) -> int:
    """수신일 다음 영업일부터 n영업일 뒤 18:00 (데모 businessDaysAfter).

    holidays(`YYYY-MM-DD` 집합)를 주면 주말과 함께 공휴일도 건너뛴다. 기본값 None은 기존과 같다.
    """
    hol = normalize_holidays(holidays)
    cur, count, guard = start_of_day(ms), 0, 0
    n = int(n or 0)
    while count < n and guard < 400:
        cur = add_days(cur, 1)
        if is_business_day(cur, hol):
            count += 1
        guard += 1
    p = parts(cur)
    return to_ms(p.y, p.mo, p.da, 18, 0)


def business_days_before(ms: int, n: int, holidays=None) -> int:
    """n영업일 앞 09:00 (공휴일도 건너뛴다)."""
    hol = normalize_holidays(holidays)
    cur, count, guard = start_of_day(ms), 0, 0
    n = int(n or 0)
    while count < n and guard < 400:
        cur = add_days(cur, -1)
        if is_business_day(cur, hol):
            count += 1
        guard += 1
    p = parts(cur)
    return to_ms(p.y, p.mo, p.da, 9, 0)


def next_week_friday(ms: int, hour: int = 18) -> int:
    """'다음 주 금요일 오후' → 다음 주(월~일)의 금요일 hour:00 (데모와 같은 셈)."""
    p = parts(start_of_day(ms))
    offset = (5 - p.dow + 7) % 7 + 7
    target = add_days(start_of_day(ms), offset)
    tp = parts(target)
    return to_ms(tp.y, tp.mo, tp.da, hour, 0)


# --------------------------------------------------------------------------- 표기
def to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    p = parts(ms)
    return f"{p.y}-{p.mo:02d}-{p.da:02d}T{p.h:02d}:{p.mi:02d}:{p.s:02d}+09:00"


def to_local_min(ms: int | None) -> str | None:
    """오프셋 없는 KST 벽시계 `YYYY-MM-DDTHH:MM` (모델이 만드는 due_local 표기)."""
    if ms is None:
        return None
    p = parts(ms)
    return f"{p.y}-{p.mo:02d}-{p.da:02d}T{p.h:02d}:{p.mi:02d}"


_ISO_RE = None


def parse_iso(value) -> int | None:
    """ISO 8601·`YYYY-MM-DD HH:MM`·`YYYY-MM-DD`를 epoch ms로. 오프셋 없으면 KST로 읽는다."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = _dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=KST)
    return int(round(d.timestamp() * 1000))


def fmt_datetime_ko(ms: int | None) -> str:
    """`12월 4일(금) 18:00`"""
    if ms is None:
        return "날짜 미정"
    p = parts(ms)
    return f"{p.mo}월 {p.da}일({DOW_KO[p.dow]}) {p.h:02d}:{p.mi:02d}"


def fmt_date_ko(ms: int | None) -> str:
    if ms is None:
        return "날짜 미정"
    p = parts(ms)
    return f"{p.mo}월 {p.da}일({DOW_KO[p.dow]})"


def fmt_md_hm(ms: int | None) -> str:
    """`12/04 18:00`"""
    if ms is None:
        return "미정"
    p = parts(ms)
    return f"{p.mo:02d}/{p.da:02d} {p.h:02d}:{p.mi:02d}"


def dday_label(due: int | None, now: int) -> str:
    if due is None:
        return "날짜 확인 필요"
    if due <= now:
        return "마감 초과"
    diff = day_diff(due, now)
    return "D-0" if diff == 0 else f"D-{diff}"
