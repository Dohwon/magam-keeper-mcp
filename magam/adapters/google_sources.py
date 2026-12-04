"""Google 수집·읽기 어댑터 — Gmail · Gmail 첨부 · Google Calendar · Google Drive.

세 가지를 같은 방식으로 돌려준다.
  - fixture: 청사진 §10.1 원문(테스트·리허설). 계정 권한 필요 없음. 첨부·드라이브는 미지원.
  - gog:     이 워크스페이스의 `gog` CLI를 **읽기 전용**(`--readonly`)으로 호출한다.

읽기 도구는 개인정보를 최소화한다.
  - 본문은 발췌(1,500자)·마스킹해서만 돌려준다(원문 전체 저장 금지).
  - 첨부·드라이브 파일은 워크스페이스 `downloads/` 아래에만 저장하고, 실행 파일 확장자를 거부한다.
  - 경로 탈출(`..`)과 워크스페이스 밖 경로를 거부한다.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .. import fixtures
from .. import timeutil as T
from ..errors import E_INPUT, E_SOURCE_AUTH, E_SOURCE_TIMEOUT, MagamError
from .base import env

DEFAULT_MAX = 20
_GOG_TIMEOUT = 60
_MAX_FILE_BYTES = 25 * 1024 * 1024
_TEXT_EXCERPT = 4000
_MAX_PDF_PAGES = 80
HOLIDAY_CALENDAR = "ko.south_korea#holiday@group.v.calendar.google.com"
_SAFE_EXT = {".pdf", ".hwp", ".hwpx", ".docx", ".doc", ".txt", ".md", ".csv", ".xlsx", ".pptx",
             ".png", ".jpg", ".jpeg", ".zip", ".json"}
_TEXT_EXT = (".txt", ".md", ".csv", ".json")
_READ_FORMATS = ("txt", "md", "csv", "pdf", "docx")
_PUBLIC_HOLIDAY_WORDS = ("공휴일", "설날", "추석", "크리스마스", "성탄", "어린이날", "현충일",
                          "광복절", "개천절", "한글날", "삼일절", "대체휴일", "대체공휴일",
                          "신정", "부처님", "석가탄신일", "노동절", "근로자의날", "임시공휴일")


def _strip_html(text: str) -> str:
    from ..collect import strip_html
    return strip_html(text)


# =========================================================================== 픽스처 모드
class FixtureGoogleSources:
    """픽스처 모드 — §10.1 원문 7통 + 캘린더 1건 + 웹 1건, W2는 실패."""

    name = "fixture"

    def __init__(self, base: int | None = None):
        self.base = base

    def collect(self, now: int | None = None, mail_days: int = 14, calendar_days: int = 30,
                max_items: int = DEFAULT_MAX) -> dict:
        items = fixtures.sources(self.base)
        _, failures = fixtures.web_links(self.base)
        return {
            "items": items[:max_items],
            "failures": failures,
            "counts": {"mail": len([i for i in items if i["kind"] == "mail"]),
                       "calendar": len([i for i in items if i["kind"] == "calendar"]),
                       "web": len([i for i in items if i["kind"] == "web"])},
            "mode": "fixture",
            "windows": {"mail_days": mail_days, "calendar_days": calendar_days},
        }

    def list_attachments(self, message_id: str) -> dict:
        raise MagamError(E_SOURCE_AUTH,
                         "첨부 조회는 gog(실계정) 모드에서만 동작합니다. "
                         "MAGAM_GOOGLE_SOURCE_MODE=gog로 설정해 주세요.")

    def fetch_attachment(self, message_id: str, attachment_id: str, name: str | None = None,
                         download: bool = True) -> dict:
        raise MagamError(E_SOURCE_AUTH, "첨부 내려받기는 gog(실계정) 모드에서만 동작합니다.")

    def search_drive(self, query: str, max_results: int = 10,
                     include_folders: bool = False) -> dict:
        raise MagamError(E_SOURCE_AUTH, "Drive 검색은 gog(실계정) 모드에서만 동작합니다.")

    def read_drive_file(self, file_id: str, fmt: str = "txt") -> dict:
        raise MagamError(E_SOURCE_AUTH, "Drive 본문 추출은 gog(실계정) 모드에서만 동작합니다.")

    # 픽스처 모드도 같은 모양을 돌려준다(공휴일·점유 구간 없음). Agent가 분기하지 않도록.
    def holiday_dates(self, now: int | None = None, months: int = 6, calendar_id: str | None = None,
                      payload: dict | None = None) -> dict:
        return {"ok": True, "mode": "fixture", "calendar_id": None, "count": 0,
                "dates": [], "filtered_anniversaries": 0,
                "note": "픽스처 모드 — 공휴일 캘린더를 읽지 않습니다."}

    def busy_intervals(self, now: int | None = None, days: int = 14, calendar_id: str | None = None,
                       payload: dict | None = None) -> dict:
        return {"ok": True, "mode": "fixture", "calendar_id": "primary", "count": 0,
                "intervals": [], "skipped_all_day": 0, "skipped_free": 0,
                "note": "픽스처 모드 — 일정 점유 시간을 읽지 않습니다."}


# =========================================================================== 실계정 모드
class GogGoogleSources:
    """`gog` CLI 읽기 전용 호출. runner를 주입하면 네트워크 없이 테스트할 수 있다."""

    name = "gog"

    def __init__(self, gog_bin: str | None = None, account: str | None = None,
                 runner=None, timeout: int = _GOG_TIMEOUT, download_dir: str | None = None,
                 holiday_calendar: str | None = None):
        self.gog_bin = gog_bin or env("MAGAM_GOG_BIN", "gog")
        self.account = account or env("MAGAM_GOG_ACCOUNT", "")
        self.runner = runner or self._run
        self.timeout = timeout
        self.download_dir = Path(download_dir or env("MAGAM_DOWNLOAD_DIR", "downloads"))
        self.holiday_calendar = (holiday_calendar or env("MAGAM_HOLIDAY_CALENDAR", "")
                                 or HOLIDAY_CALENDAR)

    # ------------------------------------------------------------------ 실행
    def _argv(self, *args: str) -> list[str]:
        argv = [self.gog_bin, "--readonly"]
        if self.account:
            argv += ["--account", self.account]
        argv += list(args)
        return argv

    def _run(self, argv: list[str]) -> dict:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout)
        except FileNotFoundError as exc:
            raise MagamError(E_SOURCE_AUTH, f"gog 실행 파일을 찾을 수 없습니다: {self.gog_bin}") from exc
        except subprocess.TimeoutExpired as exc:
            raise MagamError(E_SOURCE_TIMEOUT, f"gog 응답 시간 초과({self.timeout}s)") from exc
        out = (proc.stdout or "").strip()
        if not out:
            raise MagamError(E_SOURCE_AUTH, f"gog 응답이 비었습니다(exit {proc.returncode})")
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as exc:
            raise MagamError(E_SOURCE_AUTH, f"gog JSON을 읽을 수 없습니다: {out[:200]}") from exc
        if isinstance(payload, dict) and payload.get("ok") is False:
            err = payload.get("error") or {}
            raw_code = err.get("code") or payload.get("code") or E_SOURCE_AUTH
            message = (err.get("message") or payload.get("message")
                       or "gog 호출이 실패했습니다.")
            from ..errors import ERROR_CODES
            code = raw_code if raw_code in ERROR_CODES else (
                E_SOURCE_TIMEOUT if raw_code == "rate_limited" else E_SOURCE_AUTH)
            raise MagamError(code, message)
        return payload

    # ------------------------------------------------------------------ 수집
    def collect(self, now: int | None = None, mail_days: int = 14, calendar_days: int = 30,
                max_items: int = DEFAULT_MAX) -> dict:
        now = now or T.now_ms()
        items: list[dict] = []
        failures: list[dict] = []

        try:
            mail_payload = self.runner(self._argv(
                "gmail", "messages", "search", f"newer_than:{int(mail_days)}d",
                "--max", str(max_items), "--include-body"))
            items.extend(parse_gmail(mail_payload, max_items, account=self.account))
        except MagamError as exc:
            failures.append({"source_id": "gmail", "kind": "mail", "code": exc.code,
                             "message": exc.message})

        try:
            frm = T.to_iso(T.add_days(T.start_of_day(now), -1))[:10]
            to = T.to_iso(T.add_days(T.start_of_day(now), int(calendar_days)))[:10]
            cal_payload = self.runner(self._argv(
                "calendar", "events", "primary", "--from", frm, "--to", to, "--all-pages"))
            items.extend(parse_calendar(cal_payload, max_items))
        except MagamError as exc:
            failures.append({"source_id": "calendar", "kind": "calendar", "code": exc.code,
                             "message": exc.message})

        return {
            "items": items,
            "failures": failures,
            "counts": {"mail": len([i for i in items if i["kind"] == "mail"]),
                       "calendar": len([i for i in items if i["kind"] == "calendar"]),
                       "web": 0},
            "mode": "gog",
            "windows": {"mail_days": mail_days, "calendar_days": calendar_days},
            "limits": {"max_items_per_source": max_items,
                       "note": "max_items는 소스별 상한이다 — 메일이 많다고 캘린더 항목이 잘려 나가지 않는다."},
        }

    # ------------------------------------------------------------------ Gmail 첨부
    def list_attachments(self, message_id: str) -> dict:
        message_id = (message_id or "").strip()
        if not message_id:
            raise MagamError(E_INPUT, "message_id가 필요합니다.")
        payload = self.runner(self._argv(
            "gmail", "get", message_id, "--select",
            "message.id,message.threadId,message.attachments"))
        attachments = parse_attachments(payload)
        thread_id = parse_thread_id(payload)
        if not attachments and thread_id:
            # 공식 참고: 첨부 목록은 thread attachments로 확인한다(metadata 뷰에는 안 나올 수 있음)
            try:
                alt = self.runner(self._argv("gmail", "thread", "attachments", thread_id))
                attachments = parse_attachments(alt)
            except MagamError:
                pass
        return {
            "ok": True, "message_id": message_id, "thread_id": thread_id,
            "count": len(attachments), "attachments": attachments,
            "note": "첨부는 내려받기 전까지 열지 않습니다. 파일명만 확인합니다.",
        }

    def fetch_attachment(self, message_id: str, attachment_id: str, name: str | None = None,
                         download: bool = True) -> dict:
        message_id = (message_id or "").strip()
        attachment_id = (attachment_id or "").strip()
        if not message_id or not attachment_id:
            raise MagamError(E_INPUT, "message_id와 attachment_id가 필요합니다.")
        if not download:
            return {"ok": True, "downloaded": False, "message_id": message_id,
                    "attachment_id": attachment_id,
                    "note": "download=false — 확인만 했고 파일을 저장하지 않았습니다."}

        safe_name = _safe_filename(name or "attachment")
        out_path = self._safe_out_path(safe_name)
        payload = self.runner(self._argv("gmail", "attachment", message_id, attachment_id,
                                         "--name", safe_name, "--out", str(out_path)))
        saved = _first_saved_path(payload) or str(out_path)
        return _file_report(saved, kind="attachment", source_id=f"mail:{message_id}",
                            extra={"message_id": message_id, "attachment_id": attachment_id})

    # ------------------------------------------------------------------ Drive
    def search_drive(self, query: str, max_results: int = 10, include_folders: bool = False) -> dict:
        query = (query or "").strip()
        if not query:
            raise MagamError(E_INPUT, "검색어(query)가 필요합니다.")
        max_results = max(1, min(int(max_results or 10), 30))
        payload = self.runner(self._argv("drive", "search", query, "--max", str(max_results)))
        files = parse_drive_files(payload)
        if not include_folders:
            files = [f for f in files if f.get("mime_type") != "application/vnd.google-apps.folder"]
        return {"ok": True, "query": query, "count": len(files), "files": files,
                "note": "메타데이터만 읽었습니다. 본문은 read_drive_file로 추출합니다."}

    def read_drive_file(self, file_id: str, fmt: str = "txt") -> dict:
        """텍스트(txt/md/csv)와 문서(pdf/docx) 본문을 발췌해 돌려준다(읽기 전용).

        Google 문서는 `--format`으로 내보내고, 업로드된 바이너리(pdf/docx)는 원본을 받아
        로컬 파서(pypdf/pymupdf/python-docx)로 텍스트를 뽑는다. 파서가 없거나 본문이 없으면
        경로·해시만 돌려주고 text_extracted=false 로 알린다.
        """
        file_id = (file_id or "").strip()
        if not file_id:
            raise MagamError(E_INPUT, "file_id가 필요합니다.")
        fmt = (fmt or "txt").lower()
        if fmt not in _READ_FORMATS:
            raise MagamError(E_INPUT, "본문 추출 형식은 txt·md·csv·pdf·docx입니다.")
        meta = self.runner(self._argv("drive", "get", file_id))
        name = parse_drive_file_name(meta) or f"{file_id}.{fmt}"
        mime = parse_drive_file_mime(meta) or ""
        native = mime.startswith("application/vnd.google-apps.")
        base = _safe_filename(name)
        if native:
            out_name = f"{Path(base).stem}.{fmt}"
        else:
            out_name = base if Path(base).suffix else f"{base}.{fmt}"
        out_path = self._safe_out_path(out_name)
        if native:
            payload = self.runner(self._argv("drive", "download", file_id, "--format", fmt,
                                             "--out", str(out_path)))
        else:
            payload = self.runner(self._argv("drive", "download", file_id, "--out", str(out_path)))
        saved = _first_saved_path(payload) or str(out_path)
        report = _file_report(saved, kind="drive", source_id=f"drive:{file_id}",
                              extra={"file_id": file_id, "format": fmt})
        report["file_name"] = name
        report["native_export"] = bool(native)
        report["mime_type"] = mime
        return report

    # ------------------------------------------------------------------ 공휴일·점유 구간
    def holiday_dates(self, now: int | None = None, months: int = 6, calendar_id: str | None = None,
                      payload: dict | None = None) -> dict:
        """대한민국 공휴일 캘린더의 날짜(`YYYY-MM-DD`)만 뽑는다.

        같은 캘린더에 섞인 기념일(크리스마스 이브 등)은 description이 `기념일`이므로 뺑다 —
        영업일 계산에 기념일을 공휴일로 넣으면 실제보다 가용일이 줄어든다.
        실패는 예외로 올리지 않고 ok=false 로 돌려준다(수집의 부분 실패와 같은 태도).
        """
        now = now or T.now_ms()
        cal = calendar_id or self.holiday_calendar
        try:
            if payload is None:
                frm = T.day_key(T.start_of_day(now))
                to = T.day_key(T.add_days(T.start_of_day(now), int(months) * 31))
                payload = self.runner(self._argv("calendar", "events", cal, "--from", frm,
                                                 "--to", to, "--all-pages"))
        except MagamError as exc:
            return {"ok": False, "mode": "gog", "calendar_id": cal, "days": [], "dates": [],
                    "error": {"code": exc.code, "message": exc.message}}
        return holiday_dates_from_payload(payload, calendar_id=cal)

    def busy_intervals(self, now: int | None = None, days: int = 14, calendar_id: str | None = None,
                       payload: dict | None = None) -> dict:
        """기본 캘린더의 일정 start~end를 점유 구간(epoch ms)으로 돌려준다.

        종일 일정(date)은 시각이 없어 제외하고, `transparency: transparent`("한가함")와
        취소된 일정도 점유가 아니므로 제외한다.
        """
        now = now or T.now_ms()
        cal = calendar_id or "primary"
        try:
            if payload is None:
                frm = T.day_key(T.start_of_day(now))
                to = T.day_key(T.add_days(T.start_of_day(now), int(days)))
                payload = self.runner(self._argv("calendar", "events", cal, "--from", frm,
                                                 "--to", to, "--all-pages"))
        except MagamError as exc:
            return {"ok": False, "mode": "gog", "calendar_id": cal, "intervals": [],
                    "skipped_all_day": 0, "skipped_free": 0,
                    "error": {"code": exc.code, "message": exc.message}}
        return busy_intervals_from_payload(payload, calendar_id=cal)

    # ------------------------------------------------------------------ 경로 안전
    def _safe_out_path(self, filename: str) -> Path:
        base = self.download_dir.resolve()
        base.mkdir(parents=True, exist_ok=True)
        candidate = (base / filename).resolve()
        if base not in candidate.parents and candidate != base:
            raise MagamError(E_INPUT, f"다운로드 경로가 허용 범위를 벗어납니다: {filename}")
        return candidate


# =========================================================================== 파싱(순수 함수)
def _data(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def _rows(payload: dict, *keys: str) -> list[dict]:
    """gog JSON의 배열 위치: `data.<key>` → `data.result` → `data.result.<key>`."""
    data = _data(payload)

    def pick(container) -> list[dict] | None:
        if not isinstance(container, dict):
            return None
        for key in keys:
            value = container.get(key)
            if isinstance(value, list):
                return [v for v in value if isinstance(v, dict)]
        return None

    found = pick(data)
    if found is not None:
        return found
    result = data.get("result")
    if isinstance(result, list):
        return [r for r in result if isinstance(r, dict)]
    return pick(result) or []


def parse_gmail(payload: dict, max_items: int = DEFAULT_MAX, account: str = "") -> list[dict]:
    """Gmail 행 → 수집 항목. 신뢰도는 **보낸 사람과 헤더**로 구분한다(P0-4).

    - 내 계정이 보낸 메일(=`account`와 발신 주소 일치): verified(self)
    - DKIM/DMARC/SPF 통과가 헤더에 보이면: verified(header_auth)
    - 그 외 외부 발신: unverified — '수신했다'는 사실만 있고 **기관의 공식 공지라는 보장은 아니다**.
    """
    rows = _rows(payload, "messages", "threads")
    out = []
    for row in rows[:max_items]:
        msg_id = row.get("id") or row.get("messageId")
        if not msg_id:
            continue
        received = row.get("internalDateIso") or row.get("date") or ""
        received_ms = T.parse_iso(str(received).replace(" ", "T")) if received else None
        trust, basis = classify_mail_trust(row, account=account)
        out.append({
            "source_id": f"mail:{msg_id}",
            "kind": "mail",
            "received_at": T.to_iso(received_ms or T.now_ms()),
            "from_label": row.get("from") or "",
            "subject": row.get("subject") or "",
            "body": _strip_html(row.get("body") or row.get("snippet") or ""),
            "trust_level": trust,
            "trust_basis": basis,
        })
    return out


_PUBLIC_MAIL_DOMAINS = {"gmail.com", "naver.com", "daum.net", "hanmail.net", "nate.com",
                        "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
                        "me.com", "kakao.com", "protonmail.com", "gmx.com", "qq.com"}
_MAIL_ADDR_RE = re.compile(r"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})")
_AUTH_PASS = ("dkim=pass", "dkim= pass", "dmarc=pass", "dmarc= pass",
              "spf=pass", "spf= pass")


def mail_address(value: str) -> str:
    m = _MAIL_ADDR_RE.search(value or "")
    return m.group(1).lower() if m else ""


def _header_auth_passed(row: dict) -> bool:
    """Authentication-Results/DKIM 등 헤더 신호가 행에 있으면 통과로 본다."""
    chunks = []
    for key in ("authenticationResults", "authentication_results", "authResults",
                "headers", "dkim", "spf"):
        value = row.get(key)
        if isinstance(value, str):
            chunks.append(value)
        elif isinstance(value, dict):
            chunks.append(" ".join(str(v) for v in value.values()))
        elif isinstance(value, list):
            chunks.append(" ".join(str(v) for v in value))
    low = " ".join(chunks).lower()
    return any(token in low for token in _AUTH_PASS)


def classify_mail_trust(row: dict, account: str = "") -> tuple[str, str]:
    """(trust_level, basis) — 수신 사실과 발신자 신뢰도를 구분한다.

    외부 메일을 무조건 `verified`로 찍으면 '공식 공지'와 '아무 발신'이 구분되지 않는다.
    기관 도메인 여부는 주소만으로 알 수 없으므로, 사용자가 설정에서 지정하거나
    (`settings.trust_overrides`) 헤더 인증이 있을 때만 승격된다.
    """
    sender = row.get("from") or row.get("fromLabel") or ""
    addr = mail_address(sender)
    account_addr = mail_address(account)
    if addr and account_addr and addr == account_addr:
        return "verified", "self"
    if _header_auth_passed(row):
        return "verified", "header_auth"
    if addr and addr.split("@")[-1] in _PUBLIC_MAIL_DOMAINS:
        return "unverified", "public_mailbox"
    if addr:
        return "unverified", "external_sender"
    return "unverified", "unknown_sender"


def parse_attachments(payload: dict) -> list[dict]:
    """`data.attachments` · `data.message.attachments` · `data["message.attachments"]` 모두 읽는다."""
    data = _data(payload)
    rows = data.get("attachments")
    if rows is None:
        rows = data.get("message.attachments")
    if rows is None:
        message = data.get("message")
        if isinstance(message, dict):
            rows = message.get("attachments")
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        out.append({
            "attachment_id": row.get("attachmentId") or row.get("id") or row.get("index"),
            "filename": row.get("filename") or row.get("name") or "",
            "mime_type": row.get("mimeType") or "",
            "size": row.get("size") or row.get("sizeBytes"),
        })
    return out


def parse_thread_id(payload: dict) -> str | None:
    data = _data(payload)
    if isinstance(data.get("threadId"), str):
        return data["threadId"]
    if isinstance(data.get("message.threadId"), str):
        return data["message.threadId"]
    message = data.get("message")
    if isinstance(message, dict) and isinstance(message.get("threadId"), str):
        return message["threadId"]
    return None


def parse_calendar(payload: dict, max_items: int = DEFAULT_MAX) -> list[dict]:
    rows = _rows(payload, "events", "result", "items")
    out = []
    for row in rows[:max_items]:
        event_id = row.get("id")
        if not event_id:
            continue
        start = row.get("start") or {}
        start_raw = (start.get("dateTime") or start.get("date")) if isinstance(start, dict) else None
        start_ms = T.parse_iso(start_raw) if start_raw else None
        desc = _strip_html(row.get("description") or "")
        parts = [desc] if desc else []
        if start_ms:
            parts.append(f"시간: {T.fmt_datetime_ko(start_ms)}")
        if not parts:
            parts.append(row.get("summary") or "")
        out.append({
            "source_id": f"cal:{event_id}",
            "kind": "calendar",
            "received_at": T.to_iso(start_ms or T.now_ms()),
            "from_label": "내 캘린더",
            "subject": row.get("summary") or "",
            "body": " / ".join(p for p in parts if p),
            "url": row.get("htmlLink") or "",
            "trust_level": "verified",
        })
    return out


def parse_drive_files(payload: dict) -> list[dict]:
    rows = _rows(payload, "files", "items")
    out = []
    for row in rows:
        file_id = row.get("id")
        if not file_id:
            continue
        out.append({
            "file_id": file_id,
            "name": row.get("name") or "",
            "mime_type": row.get("mimeType") or row.get("mime_type") or "",
            "modified_time": row.get("modifiedTime") or row.get("modified_time") or "",
            "size": row.get("size"),
            "web_view_link": row.get("webViewLink") or "",
            "owners": row.get("owners") or [],
        })
    return out


def parse_drive_file_name(payload: dict) -> str | None:
    data = _data(payload)
    file_obj = data.get("file") if isinstance(data.get("file"), dict) else data
    if isinstance(file_obj, dict):
        return file_obj.get("name")
    return None


def parse_drive_file_mime(payload: dict) -> str | None:
    data = _data(payload)
    file_obj = data.get("file") if isinstance(data.get("file"), dict) else data
    if isinstance(file_obj, dict):
        return file_obj.get("mimeType") or file_obj.get("mime_type")
    return None


def _clean_text(text: str) -> str:
    """추출문 정리 — 제어문자·과잉 공백. 내용은 바꾸지 않는다."""
    text = (text or "").replace("\x00", "")
    text = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f]", " ", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _pdf_text_pypdf(path: Path, limit: int) -> dict | None:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:                 # 라이브러리 없음/손상
        return None
    try:
        reader = PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                return {"ok": False, "error": {"code": "E_PARSE",
                                                "message": "암호가 걸린 PDF는 본문을 열 수 없습니다."}}
        parts, pages = [], 0
        for page in reader.pages:
            if pages >= _MAX_PDF_PAGES:
                break
            pages += 1
            try:
                parts.append(page.extract_text() or "")
            except Exception:
                parts.append("")
            if sum(len(p) for p in parts) >= limit:
                break
        return {"ok": True, "text": "\n".join(parts), "pages": pages, "extractor": "pypdf"}
    except Exception as exc:
        return {"ok": False, "error": {"code": "E_PARSE", "message": f"PDF를 읽지 못했습니다: {exc}"}}


def _pdf_text_pymupdf(path: Path, limit: int) -> dict | None:
    try:
        try:
            import pymupdf  # type: ignore
        except ImportError:  # 구 API 이름
            import fitz as pymupdf  # type: ignore
    except Exception:
        return None
    try:
        doc = pymupdf.open(str(path))
        parts, pages = [], 0
        try:
            for page in doc:
                if pages >= _MAX_PDF_PAGES:
                    break
                pages += 1
                try:
                    parts.append(page.get_text("text") or "")
                except Exception:
                    parts.append("")
                if sum(len(p) for p in parts) >= limit:
                    break
        finally:
            try:
                doc.close()
            except Exception:
                pass
        return {"ok": True, "text": "\n".join(parts), "pages": pages, "extractor": "pymupdf"}
    except Exception as exc:
        return {"ok": False, "error": {"code": "E_PARSE", "message": f"PDF를 읽지 못했습니다: {exc}"}}


def _docx_text(path: Path, limit: int) -> dict | None:
    try:
        import docx  # type: ignore  (python-docx)
    except Exception:
        return None
    try:
        document = docx.Document(str(path))
        chunks = [p.text for p in document.paragraphs if (p.text or "").strip()]
        for table in document.tables:
            for row in table.rows:
                cells = [(c.text or "").strip() for c in row.cells]
                if any(cells):
                    chunks.append(" | ".join(cells))
            if sum(len(c) for c in chunks) >= limit:
                break
        return {"ok": True, "text": "\n".join(chunks), "pages": None, "extractor": "python-docx"}
    except Exception as exc:
        return {"ok": False, "error": {"code": "E_PARSE", "message": f"DOCX를 읽지 못했습니다: {exc}"}}


def extract_document_text(path: str | Path, limit: int = _TEXT_EXCERPT) -> dict:
    """파일 하나에서 텍스트를 뽑는다 — txt/md/csv/json · pdf · docx.

    반환
      {"ok": True, "text", "extractor", "pages", "truncated"}
      {"ok": False, "error": {"code", "message"}}   (미지원 형식·파서 없음·파싱 실패)

    PDF는 pypdf → pymupdf 순으로 시도하고, 둘 다 없으면 읽지 않고 이유를 돌려준다
    (조용히 빈 본문을 성공으로 올리지 않는다).
    """
    p = Path(path)
    ext = p.suffix.lower()
    limit = max(200, int(limit or _TEXT_EXCERPT))
    if ext in _TEXT_EXT:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "error": {"code": "E_STORE", "message": f"본문을 읽지 못했습니다: {exc}"}}
        return {"ok": True, "text": text, "extractor": "text", "pages": None,
                "truncated": len(text) > limit}

    result = None
    if ext == ".pdf":
        for extractor in (_pdf_text_pypdf, _pdf_text_pymupdf):
            result = extractor(p, limit)
            if result is not None:
                break
        if result is None:
            return {"ok": False, "error": {
                "code": "E_UNSUPPORTED",
                "message": "PDF 파서(pypdf 또는 pymupdf)가 설치되어 있지 않아 본문을 추출하지 못했습니다."}}
    elif ext == ".docx":
        result = _docx_text(p, limit)
        if result is None:
            return {"ok": False, "error": {
                "code": "E_UNSUPPORTED",
                "message": "python-docx가 설치되어 있지 않아 DOCX 본문을 추출하지 못했습니다."}}
    elif ext in (".hwp", ".hwpx", ".doc", ".xlsx", ".pptx"):
        return {"ok": False, "error": {
            "code": "E_UNSUPPORTED",
            "message": f"{ext} 본문 추출은 지원하지 않습니다(경로·해시만 보관)."}}
    else:
        return {"ok": False, "error": {
            "code": "E_UNSUPPORTED",
            "message": f"{ext or '알 수 없는'} 형식은 본문 추출 대상이 아닙니다(경로·해시만 보관)."}}

    if not result.get("ok"):
        return result
    text = _clean_text(result.get("text") or "")
    if not text.strip():
        return {"ok": False, "error": {
            "code": "E_NO_EVIDENCE",
            "message": "본문 텍스트가 없습니다(스캔 이미지 PDF·빈 문서일 수 있습니다)."},
            "extractor": result.get("extractor")}
    return {"ok": True, "text": text, "extractor": result.get("extractor"),
            "pages": result.get("pages"), "truncated": len(text) > limit,
            "chars_total": len(text)}


# =========================================================================== 공휴일·점유 구간
_HOLIDAY_DESC_HOLIDAY = "공휴일"
_HOLIDAY_DESC_ANNIVERSARY = "기념일"


def _is_public_holiday(row: dict) -> bool:
    """대한민국의 휴일 캘린더에서 '공휴일'만 고른다(기념일 제외).

    설명이 없으면 이름에 공휴일 낱말이 있는지로 판단하고, 그것도 없으면
    사용자 정의 캘린더로 보고 포함한다.
    """
    from ..collect import strip_html
    desc = strip_html(row.get("description") or "")
    summary = row.get("summary") or ""
    if _HOLIDAY_DESC_HOLIDAY in desc:
        return True
    if _HOLIDAY_DESC_ANNIVERSARY in desc and _HOLIDAY_DESC_HOLIDAY not in desc:
        return False
    return any(w in summary for w in _PUBLIC_HOLIDAY_WORDS)


def holiday_dates_from_payload(payload: dict, calendar_id: str | None = None) -> dict:
    rows = _rows(payload, "events", "result", "items")
    dates, skipped = set(), 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("status") == "cancelled":
            continue
        start = row.get("start") or {}
        raw = start.get("date") if isinstance(start, dict) else None
        if not raw:
            skipped += 1                       # 시간 일정은 공휴일 캘린더에 없어야 하지만 방어
            continue
        if not _is_public_holiday(row):
            skipped += 1                       # 기념일
            continue
        dates.add(str(raw)[:10])
    return {"ok": True, "mode": "gog", "calendar_id": calendar_id, "count": len(dates),
            "dates": sorted(dates), "filtered_anniversaries": skipped,
            "note": "공휴일 날짜만 — 기념일·전일 행사는 뺐습니다."}


def busy_intervals_from_payload(payload: dict, calendar_id: str | None = None) -> dict:
    rows = _rows(payload, "events", "result", "items")
    intervals, all_day, free, bad = [], 0, 0, 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("status") == "cancelled":
            continue
        start = row.get("start") or {}
        end = row.get("end") or {}
        s_raw = start.get("dateTime") if isinstance(start, dict) else None
        e_raw = end.get("dateTime") if isinstance(end, dict) else None
        if not s_raw or not e_raw:
            if isinstance(start, dict) and start.get("date"):
                all_day += 1
            continue
        if str(row.get("transparency") or "").lower() == "transparent":
            free += 1
            continue
        s_ms, e_ms = T.parse_iso(s_raw), T.parse_iso(e_raw)
        if s_ms is None or e_ms is None or e_ms <= s_ms:
            bad += 1
            continue
        intervals.append({"start_ms": s_ms, "end_ms": e_ms,
                          "source_id": f"cal:{row.get('id') or ''}",
                          "all_day": False})
    intervals.sort(key=lambda x: (x["start_ms"], x["end_ms"]))
    return {"ok": True, "mode": "gog", "calendar_id": calendar_id, "count": len(intervals),
            "intervals": intervals, "skipped_all_day": all_day, "skipped_free": free,
            "bad_interval": bad,
            "note": "일정 start~end 중 종일·한가함(transparent)·취소 일정은 점유가 아니므로 뺐습니다."}


def _first_saved_path(payload: dict) -> str | None:
    data = _data(payload)
    paths = data.get("saved_paths") or data.get("savedPaths") or []
    if isinstance(paths, list) and paths:
        first = paths[0]
        if isinstance(first, str):
            return first
        if isinstance(first, dict):
            return first.get("path")
    for key in ("saved_path", "path", "file_path"):
        if isinstance(data.get(key), str):
            return data[key]
    file_obj = data.get("file")
    if isinstance(file_obj, dict) and isinstance(file_obj.get("path"), str):
        return file_obj["path"]
    return None


def _safe_filename(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip() or "attachment"
    base = re.sub(r"[^\w.\-가-힣()\[\] ]+", "_", base)
    base = base.lstrip(".") or "attachment"
    ext = Path(base).suffix.lower()
    if ext and ext not in _SAFE_EXT:
        raise MagamError(E_INPUT, f"허용되지 않는 파일 형식입니다: {ext}")
    return base[:120]


def _file_report(path: str, kind: str, source_id: str, extra: dict | None = None) -> dict:
    p = Path(path)
    report = {"ok": True, "downloaded": True, "kind": kind, "source_id": source_id,
              "saved_path": str(path), "exists": p.exists()}
    if not p.exists():
        report.update({"ok": False, "error": {"code": "E_STORE",
                                              "message": "파일이 저장되지 않았습니다(경로 확인 필요).",
                                              "retryable": False}})
        return report
    size = p.stat().st_size
    report["size"] = size
    report["sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    if size > _MAX_FILE_BYTES:
        report["warning"] = "25MB를 넘는 파일입니다. 본문 추출·전송 전에 사용자 확인이 필요합니다."
    info = extract_document_text(p, _TEXT_EXCERPT)
    if info.get("ok"):
        from ..collect import mask_pii
        text = info.get("text") or ""
        report["text_excerpt"] = mask_pii(text[:_TEXT_EXCERPT])
        report["text_extracted"] = True
        report["truncated"] = bool(info.get("truncated"))
        report["extractor"] = info.get("extractor")
        if info.get("pages"):
            report["pages"] = info["pages"]
        report["text_chars_total"] = info.get("chars_total", len(text))
    else:
        err = info.get("error") or {}
        report["text_extracted"] = False
        report["extractor"] = info.get("extractor")
        report["text_extract_error"] = {"code": err.get("code"), "message": err.get("message")}
        ext = p.suffix.lower()
        report["note"] = (f"{ext or '알 수 없는 형식'} 본문을 추출하지 못했습니다: "
                          f"{err.get('message') or '이유 미상'} — 경로·해시만 보관합니다.")
    if extra:
        report.update(extra)
    return report


def from_env(now: int | None = None) -> FixtureGoogleSources | GogGoogleSources:
    mode = env("MAGAM_GOOGLE_SOURCE_MODE", "fixture").lower()
    if mode in ("gog", "live", "google"):
        if shutil.which(env("MAGAM_GOG_BIN", "gog")) is None:
            raise MagamError(E_SOURCE_AUTH,
                             "gog 실행 파일이 없어 실계정 모드를 쓸 수 없습니다. "
                             "MAGAM_GOOGLE_SOURCE_MODE=fixture로 두거나 gog를 설치해 주세요.")
        return GogGoogleSources()
    return FixtureGoogleSources()
