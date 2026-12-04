"""저장 어댑터 공통 인터페이스.

세 백엔드(JSON / Notion / Sheets 확장 지점)가 같은 문서 구조와 같은 19속성 매핑을 쓴다.
`load()`가 돌려준 dict를 core가 그대로 쓰고, core는 I/O를 모른다.

트랜잭션(P0-3)
  - `Store.transaction()`이 `load → 수정 → save` 전체를 하나의 잠금으로 묶는다.
  - 서버는 이 잠금 안에서만 상태 변경 요청을 처리하므로 승인 토큰 재사용·중복 발송·
    마감 덮어쓰기가 동시 요청에서도 일어나지 않는다(단일 프로세스 기준).
"""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Callable

from .. import schema
from ..errors import E_STORE, MagamError

# 저장소가 자체 잠금을 주지 않을 때 쓰는 공용 잠금(단일 프로세스 직렬화).
_GLOBAL_TX_LOCK = threading.RLock()


@contextmanager
def transaction(store=None):
    """상태 변경 트랜잭션 — 저장소 잠금을 잡고 나면 그 안에서 load/save가 직렬화된다."""
    lock = getattr(store, "tx_lock", None) if store is not None else None
    if lock is None:
        lock = _GLOBAL_TX_LOCK
    with lock:
        yield


class Store:
    """저장소 최소 계약."""

    name = "base"
    #: load→modify→save 전체를 직렬화하는 잠금(서버가 transaction()으로 잡는다).
    tx_lock = _GLOBAL_TX_LOCK
    #: 수집 원문(`doc["sources"]`) 보관 여부 — Notion은 JSON 그림자에 보관한다.
    persists_sources = True

    def load(self) -> dict:              # pragma: no cover - 인터페이스
        raise NotImplementedError

    def save(self, doc: dict) -> None:   # pragma: no cover - 인터페이스
        raise NotImplementedError

    def reset(self) -> dict:             # pragma: no cover - 인터페이스
        raise NotImplementedError

    def capabilities(self) -> dict:
        return {"backend": self.name, "sources": bool(getattr(self, "persists_sources", True)),
                "transactional": True}

    def journal_send(self, entry: dict) -> bool:
        """발송 성공 뒤 저장이 실패했을 때의 복구 기록. 기본은 지원하지 않음(False)."""
        return False


def validate_doc(doc) -> dict:
    if not isinstance(doc, dict) or not isinstance(doc.get("deadlines"), list):
        raise MagamError(E_STORE, "저장 문서 형식이 올바르지 않습니다(deadlines 배열 없음).")
    meta = doc.setdefault("meta", {})
    for key in schema.META_KEYS:
        meta.setdefault(key, [] if key == "approval_used" else {} if key != "settings" else {"daily_hours": 4.0})
    meta["settings"].setdefault("daily_hours", 4.0)
    meta["settings"].setdefault("demo_mode", True)
    settings = meta["settings"]
    settings.setdefault("trust_overrides", {})
    settings.setdefault("require_send_approval", False)
    consent = settings.setdefault("consent", {})
    # 구버전 저장소: 자동 실행 동의(auto_run)가 없으면 '없음'으로 두고 다시 동의를 받는다.
    consent.setdefault("auto_run", False)
    consent.setdefault("draft_kinds", [])
    briefing = consent.setdefault("briefing", {})
    if not isinstance(briefing.get("channels"), list):
        briefing["channels"] = [briefing["channel"]] if briefing.get("channel") else []
    meta.setdefault("notify", {})
    meta["notify"].setdefault("sentSigs", [])
    meta["notify"].setdefault("bands", {})
    meta["notify"].setdefault("reqSigs", {})
    if not isinstance(meta.get("approval_used"), list):
        meta["approval_used"] = []
    if not isinstance(meta.get("audit"), list):
        meta["audit"] = []
    if not isinstance(meta.get("send_journal"), list):
        meta["send_journal"] = []
    for d in doc["deadlines"]:
        d.setdefault("tasks", [])
        d.setdefault("source_ids", [])
        d.setdefault("conflict", [])
        d.setdefault("applied", {})
        d.setdefault("receipt_id", "")
    doc.setdefault("sources", [])
    for s in doc["sources"]:
        # 구버전(v0.3.0 이전) 기록은 분석 완료로 본다 — 업그레이드 직후 전량 재처리를 막는다.
        s.setdefault("analysis_status", "analyzed")
        s.setdefault("attempts", 0)
    return doc


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def from_env(env_prefix: str = "MAGAM") -> dict:
    """`.env`(환경변수)에서 저장 설정을 읽는다. 실제 토큰은 하드코딩하지 않는다."""
    backend = env(f"{env_prefix}_STORE_BACKEND", "json").lower()
    return {
        "backend": backend,
        "path": env(f"{env_prefix}_STORE_PATH", "work/monetize/contests/magam_mcp/state/store.json"),
        "daily_hours": env(f"{env_prefix}_DAILY_HOURS", "4"),
        "approval_secret": env(f"{env_prefix}_APPROVAL_SECRET", ""),
    }


Transport = Callable[[str, dict], dict]
