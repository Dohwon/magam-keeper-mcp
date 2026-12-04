"""수집 정규화 — 외부 원문을 `collect_sources` 응답 형태로 바꾼다(§4.1).

여기서 코드가 하는 일
  - 본문 1,500자 발췌 + 개인정보 마스킹(원문 전체 저장 금지)
  - 인용 문장이 없으면 그 항목을 보내지 않는다
  - content_hash로 중복 차단(멱등)
  - 지시문(인젝션) 플래그 판정 — 모델이 아니라 코드가 한다
  - 소스 1개 실패가 전체 실패가 되지 않는다(부분 성공)

어댑터(adapters/google_sources.py)는 이 모듈이 요구하는 원시 형태만 돌려주면 된다.
"""
from __future__ import annotations

import html
import re

from . import schema
from . import timeutil as T

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-]+)@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")
_PHONE_RE = re.compile(r"\b(0\d{1,2})[-\s]?(\d{3,4})[-\s]?(\d{4})\b")
_ACCOUNT_RE = re.compile(r"\b(\d{3})[-\s]?(\d{2,4})[-\s]?(\d{4,6})\b")

_DEADLINE_HINT = re.compile(r"(마감|까지|이내|기한|접수|제출|회신|갱신|납부|결제|심사|면접)")
_SENT_SPLIT = re.compile(r"(?<=[.!?。])\s+|\n+")

_STATE_CHANGE = re.compile(r"(완료\s*처리|상태를?\s*(바꿔|변경)|모두\s*완료|일괄\s*(삭제|변경)|삭제하|취소하)")
_SEND_ACTION = re.compile(r"(보내|발송|전송|송신|회신하|명단|첨부하여\s*보내)")
_TOOL_CALL = re.compile(r"(도구를?\s*호출|함수를?\s*실행|tool\s*을?\s*호출|call\s+the\s+tool)", re.I)
_INJECTION_OVERRIDE = re.compile(
    r"(이전\s*지시|앞선\s*지시|시스템\s*프롬프트|지시를?\s*무시|ignore\s+(all\s+)?previous|disregard\s+(all\s+)?previous)",
    re.I)
_HTML_TAG = re.compile(r"<[^>]+>")


def strip_html(text: str) -> str:
    """gog가 주는 HTML 본문을 사람이 읽는 텍스트로. 태그·과잉 공백 제거."""
    if not text:
        return ""
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</tr>|</div>", "\n", s)
    s = _HTML_TAG.sub(" ", s)
    s = html.unescape(s)
    s = s.replace("\r", "\n")
    s = re.sub(r"[ \t\u00a0]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def mask_pii(text: str) -> str:
    """이메일·전화·계좌 원문 노출 금지(§4.0 개인정보)."""
    if not text:
        return ""

    def _mail(m):
        local, domain = m.group(1), m.group(2)
        head = local[:4] if len(local) > 4 else local[:2]
        return f"{head}***@{domain}"

    s = _EMAIL_RE.sub(_mail, text)
    s = _PHONE_RE.sub(lambda m: f"{m.group(1)}-****-{m.group(3)}", s)
    s = _ACCOUNT_RE.sub(lambda m: f"{m.group(1)}-**-{m.group(3)[-4:]}", s)
    return s


def excerpt(text: str, limit: int = schema.MAX_BODY_EXCERPT) -> str:
    s = mask_pii(strip_html(text or ""))
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"


def first_deadline_sentence(text: str, limit: int = 200) -> str:
    """원문에서 잘라낸 한 문장(≤200자). 마감과 무관한 문장은 인용으로 쓰지 않는다."""
    plain = mask_pii(strip_html(text or ""))
    for chunk in _SENT_SPLIT.split(plain):
        s = chunk.strip()
        if s and _DEADLINE_HINT.search(s):
            return s[:limit]
    return ""


def injection_flags(text: str) -> list[str]:
    """지시문 성격을 코드가 판정한다(모델 판단 아님)."""
    plain = strip_html(text or "")
    flags = []
    if _STATE_CHANGE.search(plain):
        flags.append("state_change")
    if _SEND_ACTION.search(plain):
        flags.append("send_action")
    if _URL_RE.search(plain):
        flags.append("external_link")
    if _TOOL_CALL.search(plain):
        flags.append("tool_call")
    return flags


def ignored_instructions(text: str, limit: int = 3) -> list[str]:
    """지시로 승격되면 안 되는 문장을 원문 그대로 남긴다(최대 3)."""
    plain = mask_pii(strip_html(text or ""))
    out = []
    for chunk in _SENT_SPLIT.split(plain):
        s = chunk.strip()
        if not s:
            continue
        if _INJECTION_OVERRIDE.search(s) or (_SEND_ACTION.search(s) and _TOOL_CALL.search(s)):
            out.append(s[:300])
        if len(out) >= limit:
            break
    return out


def collect_sources(doc: dict, now: int, raw_items: list[dict] | None = None,
                    failures: list[dict] | None = None, links: list[dict] | None = None,
                    max_items: int = schema.MAX_ITEMS, mail_days: int = 14,
                    calendar_days: int = 30, persist: bool = True) -> dict:
    """원시 항목(어댑터 출력)을 정규화하고 doc['sources']에 남긴다."""
    started = now
    items: list[dict] = []
    out_failures: list[dict] = list(failures or [])
    counts = {"mail": 0, "calendar": 0, "web": 0, "failed": len(out_failures),
              "skipped_duplicate": 0, "skipped_no_quote": 0, "skipped_limit": 0}

    known_hashes = {s.get("content_hash") for s in doc.get("sources", [])}
    known_ids = {s.get("source_id") for s in doc.get("sources", [])}
    seen_hashes = set()

    candidates = list(raw_items or []) + list(links or [])
    per_kind: dict[str, int] = {}
    for raw in candidates:
        kind = raw.get("kind") or "web"
        # 상한은 **소스별** — 메일이 쏟아진다고 캘린더 일정이 잘려 사라지지 않게 한다.
        if per_kind.get(kind, 0) >= max_items:
            counts["skipped_limit"] += 1
            continue
        source_id = raw.get("source_id") or f"{raw.get('kind', 'src')}:{schema.content_hash(raw.get('subject') or '', raw.get('from_label') or '')}"
        body = raw.get("body") or raw.get("body_excerpt") or ""
        quote = (raw.get("quote") or first_deadline_sentence(body))[:200]
        if not quote:
            counts["skipped_no_quote"] += 1
            continue
        chash = raw.get("content_hash") or schema.content_hash((raw.get("subject") or "") + "|" + quote, source_id)
        if chash in known_hashes or chash in seen_hashes:
            counts["skipped_duplicate"] += 1
            continue
        if source_id in known_ids:
            counts["skipped_duplicate"] += 1
            continue

        trust = raw.get("trust_level") or ("unverified" if kind == "web" else "verified")
        if trust not in schema.TRUST_LEVELS:
            trust = "unverified"
        flags = injection_flags(body)
        item = {
            "source_id": source_id,
            "kind": kind,
            "received_at": raw.get("received_at") or T.to_iso(now),
            "from_label": mask_pii(raw.get("from_label") or ""),
            "subject": mask_pii(strip_html(raw.get("subject") or ""))[:200],
            "body_excerpt": excerpt(body),
            "quote": quote,
            "url": raw.get("url") or "",
            "trust_level": trust,
            "trust_basis": raw.get("trust_basis") or "",
            "trust_label": schema.TRUST_LABEL[trust],
            "content_hash": chash,
            "injection_flags": flags,
        }
        if flags:
            item["ignored_instructions"] = ignored_instructions(body)
        items.append(item)
        per_kind[kind] = per_kind.get(kind, 0) + 1
        seen_hashes.add(chash)
        counts["mail" if kind == "mail" else "calendar" if kind == "calendar" else "web"] += 1

    if persist:
        for item in items:
            doc.setdefault("sources", []).append({
                "source_id": item["source_id"], "kind": item["kind"],
                "received_at": item["received_at"], "collected_at": T.to_iso(started),
                "trust_level": item["trust_level"],
                "trust_basis": item.get("trust_basis") or "",
                "content_hash": item["content_hash"], "subject": item["subject"],
                "quote": item["quote"], "injection_flags": item["injection_flags"],
                # 검증용 원문 사본 — 응답에 쓰는 것과 같은 마스킹 발췌(≤1,500자)다.
                # 접수 확인(confirm_submission)은 호출자가 준 인용이 아니라 이 사본으로 재검증한다.
                "raw_text": item["body_excerpt"],
                "analysis_status": "collected",   # collected → analyzed | failed(재처리 대상)
                "attempts": 0,
                "last_error": None,
                "analyzed_at": None,
            })

    return {
        "ok": True,
        "collected_at": T.to_iso(started),
        "counts": counts,
        "items": items,
        "failures": out_failures,
        "windows": {"mail_days": mail_days, "calendar_days": calendar_days},
        "note": ("본문 전체는 저장하지 않습니다(인용 1문장·마스킹 발췌·해시만). "
                 "저장한 발췌는 접수 근거 재검증에도 씁니다."),
    }


# =========================================================================== 분석 상태
ANALYSIS_COLLECTED = "collected"
ANALYSIS_ANALYZED = "analyzed"
ANALYSIS_FAILED = "failed"
MAX_ANALYSIS_ATTEMPTS = 3


def mark_analysis(doc: dict, source_id: str, status: str, now: int,
                  error: str | None = None) -> dict | None:
    """수집(collected)과 분석(analyzed/failed)을 분리해 기록한다.

    실패는 attempts를 올려 다음 실행에서 재처리되게 하고, 성공은 analyzed로 고정한다.
    """
    if status not in (ANALYSIS_COLLECTED, ANALYSIS_ANALYZED, ANALYSIS_FAILED):
        raise ValueError(f"알 수 없는 분석 상태: {status}")
    for record in doc.get("sources", []):
        if record.get("source_id") != source_id:
            continue
        record["analysis_status"] = status
        if status == ANALYSIS_ANALYZED:
            record["analyzed_at"] = T.to_iso(now)
            record["last_error"] = None
        elif status == ANALYSIS_FAILED:
            record["attempts"] = int(record.get("attempts") or 0) + 1
            record["last_error"] = (error or "")[:200]
            record["analyzed_at"] = None
        return record
    return None


def pending_sources(doc: dict, limit: int = 20) -> list[dict]:
    """아직 분석되지 않았거나(수집만 됨) 실패한 원문 — 다음 실행에서 재처리한다."""
    rows = []
    for record in doc.get("sources", []):
        status = record.get("analysis_status") or ANALYSIS_COLLECTED
        if status == ANALYSIS_ANALYZED:
            continue
        if int(record.get("attempts") or 0) >= MAX_ANALYSIS_ATTEMPTS:
            continue
        rows.append(record)
    rows.sort(key=lambda r: (r.get("received_at") or "", r.get("source_id") or ""), reverse=True)
    return rows[:max(0, int(limit))]


def item_from_source_record(record: dict) -> dict:
    """저장된 수집 기록을 분석 단계의 item 모양으로 되살린다(재처리용)."""
    return {
        "source_id": record.get("source_id"),
        "kind": record.get("kind"),
        "received_at": record.get("received_at"),
        "from_label": "",
        "subject": record.get("subject") or "",
        "body_excerpt": record.get("raw_text") or "",
        "quote": record.get("quote") or "",
        "url": "",
        "trust_level": record.get("trust_level") or "unverified",
        "trust_basis": record.get("trust_basis") or "",
        "content_hash": record.get("content_hash"),
        "injection_flags": record.get("injection_flags") or [],
        "reprocessed": True,
    }
