"""로컬 JSON 저장소 — 기본 백엔드(§3.6).

- 19속성은 `deadlines[]`(각 항목에 `tasks[]`)에, 나머지는 `meta`에 둔다.
- 저장은 원자적(tmp → os.replace)이라 중간에 죽어도 반쪽 파일이 남지 않는다.
- 손상된 파일을 만나면 조용히 덮어쓰지 않고 E_STORE로 알린다.
- `load → 수정 → save` 전체를 하나의 잠금(`tx_lock`)으로 직렬화한다(P0-3).
- 발송 성공 뒤 저장이 실패하면 `journal_send()`로 별도 파일에 남기고,
  다음 `load()`가 그 기록을 반영해 **같은 브리핑을 다시 보내지 않게** 한다.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from pathlib import Path

from .. import schema
from .. import timeutil as T
from ..errors import E_STORE, MagamError
from .base import Store, validate_doc


class JsonStore(Store):
    name = "json"
    persists_sources = True

    def __init__(self, path: str | Path, daily_hours: float = 4.0):
        self.path = Path(path)
        self.daily_hours = float(daily_hours or 4.0)
        self._lock = threading.RLock()
        self.tx_lock = self._lock
        self.journal_path = self.path.with_name(self.path.name + ".journal.jsonl")

    # ------------------------------------------------------------------ load
    def load(self) -> dict:
        with self._lock:
            if not self.path.exists():
                doc = schema.new_doc(self.daily_hours)
                self.save(doc)
                return doc
            try:
                raw = self.path.read_text(encoding="utf-8")
            except OSError as exc:
                raise MagamError(E_STORE, f"저장 파일을 읽을 수 없습니다: {exc}") from exc
            if not raw.strip():
                return schema.new_doc(self.daily_hours)
            try:
                doc = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise MagamError(
                    E_STORE,
                    f"저장 파일이 손상되었습니다({self.path}). 원본을 보존한 채 복구가 필요합니다: {exc}") from exc
            doc = validate_doc(doc)
            self._apply_journal(doc)
            return doc

    # ------------------------------------------------------------------ save
    def save(self, doc: dict) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(doc, ensure_ascii=False, indent=2)
            fd, tmp = tempfile.mkstemp(prefix=".store-", suffix=".json", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except OSError as exc:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise MagamError(E_STORE, f"저장에 실패했습니다: {exc}") from exc
            self._prune_journal(doc)

    # ------------------------------------------------------------------ 발송 저널(P0-3)
    def journal_send(self, entry: dict) -> bool:
        """발송 성공 사실을 저장소와 분리된 파일에 먼저 남긴다(저장 실패 대비)."""
        with self._lock:
            entry = dict(entry or {})
            blob = json.dumps({k: entry.get(k) for k in ("at", "channel", "sigs", "general", "urgent",
                                                         "message_id")}, ensure_ascii=False, sort_keys=True)
            entry.setdefault("id", hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16])
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.journal_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                return True
            except OSError as exc:
                raise MagamError(E_STORE, f"발송 기록(저널)을 남기지 못했습니다: {exc}") from exc

    def _apply_journal(self, doc: dict) -> None:
        """저장 실패로 남은 발송 기록을 문서에 반영한다 — 같은 브리핑 재발송 방지."""
        if not self.journal_path.exists():
            return
        try:
            lines = self.journal_path.read_text(encoding="utf-8").splitlines()
            entries = [json.loads(line) for line in lines if line.strip()]
        except (OSError, json.JSONDecodeError):
            return
        meta = doc["meta"]
        recorded = {e.get("id") for e in meta.get("send_journal") or [] if isinstance(e, dict)}
        notify = meta["notify"]
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("id") in recorded:
                continue
            day = entry.get("dayKey") or T.day_key(T.parse_iso(entry.get("at")) or T.now_ms())
            if notify.get("dayKey") != day:
                # 저널의 날짜 키(발송 당시 서버 실제 날짜)로 맞춘다 — 날짜가 바뀌면 한도도 새로 센다.
                notify.update({"dayKey": day, "generalSent": 0, "urgentSent": 0, "sentSigs": []})
            if entry.get("general"):
                notify["generalSent"] = int(notify.get("generalSent") or 0) + 1
            if entry.get("urgent"):
                notify["urgentSent"] = int(notify.get("urgentSent") or 0) + 1
            for sig in entry.get("sigs") or []:
                if sig not in notify["sentSigs"]:
                    notify["sentSigs"].append(sig)
            if entry.get("at"):
                notify["lastSentAt"] = entry["at"]
            meta.setdefault("send_journal", []).append(dict(entry, recovered=True))

    def _prune_journal(self, doc: dict) -> None:
        if not self.journal_path.exists():
            return
        recorded = {e.get("id") for e in doc["meta"].get("send_journal") or [] if isinstance(e, dict)}
        try:
            lines = self.journal_path.read_text(encoding="utf-8").splitlines()
            remaining = []
            for line in lines:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("id") not in recorded:
                    remaining.append(line)
            if remaining:
                self.journal_path.write_text("\n".join(remaining) + "\n", encoding="utf-8")
            else:
                self.journal_path.unlink()
        except OSError:
            pass

    def reset(self) -> dict:
        doc = schema.new_doc(self.daily_hours)
        self.save(doc)
        return doc

    # ------------------------------------------------------------------ 보조
    def export_rows(self, doc: dict) -> tuple[list[dict], list[dict]]:
        """Sheets/CSV로 그대로 내보낼 수 있는 19속성 평면 행."""
        return schema.doc_to_rows(doc)

    def export_meta(self, doc: dict) -> str:
        """운영 상태(§3.3) — 업무 속성이 아니라 페이지 1장의 JSON 블록."""
        return json.dumps(doc.get("meta", {}), ensure_ascii=False, indent=2)
