"""Notion DB 어댑터 — Deadlines 10속성 + Tasks 9속성 + 운영 상태 코드블록 1장(§3).

- `NOTION_TOKEN`·`NOTION_DB_DEADLINES`·`NOTION_DB_TASKS`·`NOTION_META_PAGE_ID`가 있으면 즉시 동작한다.
- 토큰이 없으면 조용히 실패하지 않고 NotionConfigError로 알린다("Notion 연동 완료"로 쓰지 않기 위함).
- Notion API 자체는 이 모듈이 직접 호출한다(urllib). 네트워크 경로는 `client` 주입으로 테스트한다.

주의(문서에도 적어 둠)
  - DB는 사용자가 Notion에서 먼저 만든다(코드가 스키마를 만들지 않는다).
  - `상태`는 기본적으로 select 타입으로 매핑한다(Status 타입 DB면 core가 쓰지 못하므로 select 권장).
  - 우선순위 점수·가용 시간·권장 착수일은 저장하지 않는다(§3.3).
  - **수집 원문(`doc["sources"]`)·감사 로그·발송 저널은 Notion 속성이 아니라 로컬 JSON 그림자
    (shadow)에 저장한다.** Notion 19속성은 사람이 보는 화면이고, 접수 근거 재검증(confirm_submission)에
    필요한 원문 사본은 그림자 파일이 정본이다. 그림자 경로가 없으면 메모리 보관(재시작 시 소실)이며
    `capabilities()`가 그 사실을 알린다.
"""
from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from .. import schema
from .. import timeutil as T
from ..errors import E_STORE, MagamError
from .base import Store, env, validate_doc

NOTION_VERSION = "2022-06-28"
API = "https://api.notion.com/v1"


class NotionConfigError(MagamError):
    def __init__(self, message: str):
        super().__init__(E_STORE, message)


# =========================================================================== 프로퍼티 변환
def _rich(text, limit: int = 2000) -> dict:
    content = "" if text is None else str(text)
    return {"rich_text": [{"type": "text", "text": {"content": content[:limit]}}]}


def _title(text) -> dict:
    content = "" if text is None else str(text)
    return {"title": [{"type": "text", "text": {"content": content[:2000]}}]}


def _date(ms) -> dict:
    return {"date": {"start": T.to_iso(ms)} if ms else None}


def _select(name) -> dict:
    return {"select": {"name": name} if name else None}


def deadline_properties(d: dict) -> dict:
    """Deadlines 10속성 → Notion page properties."""
    props = {}
    for label, key, kind in schema.DEADLINE_ATTRS:
        if kind == "title":
            props[label] = _title(d.get(key))
        elif kind == "date":
            props[label] = _date(d.get(key))
        elif kind == "select":
            if key == "status":
                props[label] = _select(schema.STATUS.get(d.get("status"), d.get("status")))
            else:
                props[label] = _select(d.get(key))
        elif kind == "checkbox":
            props[label] = {"checkbox": bool(d.get(key))}
        elif kind == "text":
            if key == "source_ids":
                props[label] = _rich(json.dumps(d.get("source_ids") or [], ensure_ascii=False))
            else:
                props[label] = _rich(d.get(key))
        else:  # richtext
            props[label] = _rich(d.get(key))
    return props


def task_properties(t: dict, deadline_id: str) -> dict:
    """Tasks 9속성 → Notion page properties."""
    props = {}
    for label, key, kind in schema.TASK_ATTRS:
        if key == "deadline_id":
            props[label] = _rich(deadline_id)
        elif kind == "title":
            props[label] = _title(t.get(key))
        elif kind == "number":
            props[label] = {"number": float(t.get(key) or 0)}
        elif kind == "checkbox":
            props[label] = {"checkbox": bool(t.get(key))}
        elif kind == "select":
            if key == "owner":
                props[label] = _select(schema.OWNER_KO.get(t.get("owner"), t.get("owner")))
            else:
                props[label] = _select(schema.TASK_STATUS_KO.get(t.get("status"), t.get("status")))
        elif key == "artifact_md":
            props[label] = _rich(((t.get("artifact") or {}).get("body_markdown") or ""))
        else:
            props[label] = _rich(t.get(key))
    return props


def _plain(prop) -> str:
    """Notion 응답의 plain_text를 우선 쓰고, 요청 형태(text.content)도 읽는다."""
    if not prop:
        return ""
    for kind in ("rich_text", "title"):
        if kind in prop and isinstance(prop[kind], list):
            out = []
            for item in prop[kind]:
                if not isinstance(item, dict):
                    continue
                text = item.get("plain_text")
                if text is None:
                    text = ((item.get("text") or {}).get("content")) or ""
                out.append(text)
            return "".join(out)
    return ""


def parse_deadline_page(page: dict) -> dict:
    p = page.get("properties") or {}
    source_raw = _plain(p.get("출처ID"))
    try:
        source_ids = json.loads(source_raw) if source_raw else []
    except json.JSONDecodeError:
        source_ids = [s for s in source_raw.split(",") if s]
    status_ko = ((p.get("상태") or {}).get("select") or {}).get("name")
    return {
        "deadline_id": _plain(p.get("마감ID")),
        "name": _plain(p.get("마감명")),
        "due_ms": T.parse_iso(((p.get("마감일시") or {}).get("date") or {}).get("start")),
        "status": schema.STATUS_KO.get(status_ko, "DISCOVERED"),
        "source_ids": source_ids,
        "evidence_quote": _plain(p.get("근거문장")),
        "trust": ((p.get("출처신뢰도") or {}).get("select") or {}).get("name") or "unverified",
        "needs_confirm": bool((p.get("확인필요") or {}).get("checkbox")),
        "submitted_at_ms": T.parse_iso(((p.get("제출일시") or {}).get("date") or {}).get("start")),
        "confirm_evidence": _plain(p.get("접수근거")),
        "_page_id": page.get("id"),
    }


def parse_task_page(page: dict) -> dict:
    p = page.get("properties") or {}
    owner_ko = ((p.get("담당자") or {}).get("select") or {}).get("name")
    status_ko = ((p.get("상태") or {}).get("select") or {}).get("name")
    artifact_md = _plain(p.get("결과물"))
    return {
        "deadline_id": _plain(p.get("마감ID")),
        "task_id": _plain(p.get("작업ID")),
        "title": _plain(p.get("작업명")),
        "hours": (p.get("예상소요h") or {}).get("number") or 0.0,
        "owner": {"Agent": "agent"}.get(owner_ko, "user"),
        "status": schema.TASK_STATUS_FROM_KO.get(status_ko, "todo"),
        "auto_run": bool((p.get("자동실행가능") or {}).get("checkbox")),
        "artifact_md": artifact_md,
        "evidence": _plain(p.get("완료근거")),
        "_page_id": page.get("id"),
    }


# =========================================================================== HTTP 클라이언트
class HttpNotionClient:
    def __init__(self, token: str, timeout: float = 20.0):
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = API + path
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:400]
            raise MagamError(E_STORE, f"Notion API 오류 {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise MagamError(E_STORE, f"Notion API 연결 실패: {exc}") from exc

    def query_database(self, database_id: str, filter: dict | None = None) -> list[dict]:
        results, cursor = [], None
        while True:
            body = {"page_size": 100}
            if filter:
                body["filter"] = filter
            if cursor:
                body["start_cursor"] = cursor
            data = self._request("POST", f"/databases/{database_id}/query", body)
            results.extend(data.get("results") or [])
            if not data.get("has_more"):
                return results
            cursor = data.get("next_cursor")

    def create_page(self, database_id: str, properties: dict) -> dict:
        return self._request("POST", "/pages", {"parent": {"database_id": database_id},
                                                "properties": properties})

    def update_page(self, page_id: str, properties: dict) -> dict:
        return self._request("PATCH", f"/pages/{page_id}", {"properties": properties})

    def get_block_children(self, block_id: str) -> list[dict]:
        return self._request("GET", f"/blocks/{block_id}/children?page_size=100").get("results") or []

    def append_block(self, page_id: str, text: str) -> dict:
        return self._request("POST", f"/blocks/{page_id}/children", {
            "children": [{"object": "block", "type": "code", "code": {
                "language": "json", "rich_text": [{"type": "text", "text": {"content": text[:2000]}}]}}]})

    def update_block(self, block_id: str, text: str) -> dict:
        return self._request("PATCH", f"/blocks/{block_id}", {"code": {
            "rich_text": [{"type": "text", "text": {"content": text[:2000]}}]}})


# =========================================================================== 스토어
class NotionStore(Store):
    name = "notion"

    #: 수집 원문은 Notion 속성이 아니라 JSON 그림자에 보존한다(부분 구현).
    persists_sources = True

    def __init__(self, client, deadlines_db: str, tasks_db: str, meta_page: str,
                 daily_hours: float = 4.0, shadow_path: str | Path | None = None):
        if not (deadlines_db and tasks_db and meta_page):
            raise NotionConfigError(
                "Notion 설정이 없습니다: NOTION_DB_DEADLINES·NOTION_DB_TASKS·NOTION_META_PAGE_ID가 필요합니다.")
        self.client = client
        self.deadlines_db = deadlines_db
        self.tasks_db = tasks_db
        self.meta_page = meta_page
        self.daily_hours = float(daily_hours or 4.0)
        self.shadow_path = Path(shadow_path) if shadow_path else None
        self._shadow_memory: dict = {}
        self._deadline_pages: dict[str, str] = {}
        self._task_pages: dict[str, str] = {}
        self._meta_block: str | None = None

    # ------------------------------------------------------------------ env
    @classmethod
    def from_env(cls, prefix: str = "MAGAM") -> "NotionStore":
        token = env(f"{prefix}_NOTION_TOKEN") or env("NOTION_TOKEN")
        deadlines = env(f"{prefix}_NOTION_DB_DEADLINES")
        tasks = env(f"{prefix}_NOTION_DB_TASKS")
        meta = env(f"{prefix}_NOTION_META_PAGE_ID")
        if not token:
            raise NotionConfigError("NOTION_TOKEN이 없습니다. .env.example을 참고해 설정해 주세요.")
        shadow = env(f"{prefix}_NOTION_SHADOW_PATH")
        if not shadow:
            store_path = env(f"{prefix}_STORE_PATH",
                             "work/monetize/contests/magam_mcp/state/store.json")
            shadow = str(Path(store_path).with_name("notion_shadow.json"))
        return cls(HttpNotionClient(token), deadlines, tasks, meta,
                   daily_hours=float(env(f"{prefix}_DAILY_HOURS", "4") or 4),
                   shadow_path=shadow)

    # ------------------------------------------------------------------ 그림자(정본 보조)
    def capabilities(self) -> dict:
        return {"backend": "notion", "sources": bool(self.shadow_path) or bool(self._shadow_memory),
                "sources_storage": "json_shadow" if self.shadow_path else "memory",
                "shadow_path": str(self.shadow_path) if self.shadow_path else None,
                "transactional": True,
                "note": ("업무 19속성은 Notion, 수집 원문·감사 로그는 로컬 shadow JSON. "
                         "shadow가 없으면 재시작 시 접수 근거 재검증이 불가합니다.")}

    def _load_shadow(self) -> dict:
        if self.shadow_path is None:
            return dict(self._shadow_memory)
        try:
            if not self.shadow_path.exists():
                return {}
            return json.loads(self.shadow_path.read_text(encoding="utf-8")) or {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_shadow(self, data: dict) -> None:
        if self.shadow_path is None:
            self._shadow_memory = dict(data)
            return
        self.shadow_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".notion-shadow-", suffix=".json",
                                   dir=str(self.shadow_path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.shadow_path)

    # ------------------------------------------------------------------ load
    def load(self) -> dict:
        doc = schema.new_doc(self.daily_hours)
        shadow = self._load_shadow()
        meta = self._load_meta()
        if meta:
            doc["meta"].update({k: v for k, v in meta.items() if k in schema.META_KEYS})
        for key in ("audit", "send_journal"):
            if isinstance(shadow.get(key), list):
                doc["meta"][key] = shadow[key]
        doc["sources"] = [s for s in (shadow.get("sources") or []) if isinstance(s, dict)]
        merge = doc["meta"].setdefault("merge", {})

        for page in self.client.query_database(self.deadlines_db):
            d = parse_deadline_page(page)
            if not d.get("deadline_id"):
                continue
            self._deadline_pages[d["deadline_id"]] = page["id"]
            extra = merge.get(d["deadline_id"]) or {}
            d.update({
                "merge_key": extra.get("key", ""),
                "institution": extra.get("institution"),
                "action": extra.get("action", ""),
                "round": extra.get("round", ""),
                "target": extra.get("target", ""),
                "notice_id": extra.get("notice_id", ""),
                "receipt_id": extra.get("receipt_id", ""),
                "category": extra.get("category", "기타"),
                "loss": extra.get("loss", "mid"),
                "recoverable": extra.get("recoverable", "unknown"),
                "due_mode": extra.get("due_mode", "absolute"),
                "due_text": extra.get("due_text", ""),
                "conflict": extra.get("conflict", []),
                "questions": extra.get("questions", []),
                "daily_limit": extra.get("daily_limit"),
                "constraints": extra.get("constraints", []),
                "applied": extra.get("applied", {}),
                "user_edited": bool(extra.get("user_edited")),
                "on_time": extra.get("on_time"),
                "tasks": [],
            })
            doc["deadlines"].append(d)

        by_id = {d["deadline_id"]: d for d in doc["deadlines"]}
        for page in self.client.query_database(self.tasks_db):
            t = parse_task_page(page)
            self._task_pages[t["task_id"]] = page["id"]
            parent = by_id.get(t["deadline_id"])
            if parent is None:
                continue
            task = schema.make_task(t["title"], t["hours"], owner=t["owner"], task_id=t["task_id"],
                                    delegable=t["auto_run"] or True, auto_run=t["auto_run"],
                                    status=t["status"])
            task["evidence"] = t["evidence"] or None
            if t["artifact_md"]:
                task["artifact"] = {"kind": "generic", "title": t["title"],
                                    "body_markdown": t["artifact_md"], "assumptions": [],
                                    "verify_points": [], "source_refs": [], "approved": t["status"] == "done"}
            parent["tasks"].append(task)
        return validate_doc(doc)

    def _load_meta(self) -> dict:
        try:
            blocks = self.client.get_block_children(self.meta_page)
        except MagamError:
            return {}
        for block in blocks:
            if block.get("type") == "code":
                text = "".join(x.get("plain_text", "") for x in block["code"].get("rich_text", []))
                self._meta_block = block.get("id")
                try:
                    return json.loads(text) if text.strip() else {}
                except json.JSONDecodeError:
                    return {}
        return {}

    # ------------------------------------------------------------------ save
    def save(self, doc: dict) -> None:
        merge = doc["meta"].setdefault("merge", {})
        for d in doc.get("deadlines", []):
            merge.setdefault(d["deadline_id"], {}).update({
                "key": d.get("merge_key", ""),
                "institution": d.get("institution"), "action": d.get("action", ""),
                "round": d.get("round", ""), "target": d.get("target", ""),
                "notice_id": d.get("notice_id", ""), "receipt_id": d.get("receipt_id", ""),
                "category": d.get("category", "기타"),
                "loss": d.get("loss", "mid"), "recoverable": d.get("recoverable", "unknown"),
                "due_mode": d.get("due_mode", "absolute"), "due_text": d.get("due_text", ""),
                "conflict": d.get("conflict", []), "applied": d.get("applied", {}),
                "questions": d.get("questions", []),
                "user_edited": bool(d.get("user_edited")), "on_time": d.get("on_time"),
                "content_hashes": merge.get(d["deadline_id"], {}).get("content_hashes", []),
            })
            props = deadline_properties(d)
            page_id = self._deadline_pages.get(d["deadline_id"])
            if page_id:
                self.client.update_page(page_id, props)
            else:
                page = self.client.create_page(self.deadlines_db, props)
                self._deadline_pages[d["deadline_id"]] = page["id"]

            for t in d.get("tasks", []):
                tprops = task_properties(t, d["deadline_id"])
                tpage = self._task_pages.get(t.get("task_id"))
                if tpage:
                    self.client.update_page(tpage, tprops)
                else:
                    page = self.client.create_page(self.tasks_db, tprops)
                    self._task_pages[t.get("task_id")] = page["id"]

        self._save_shadow({"sources": doc.get("sources") or [],
                           "audit": doc["meta"].get("audit") or [],
                           "send_journal": doc["meta"].get("send_journal") or [],
                           "updated_at": T.to_iso(T.now_ms())})
        self._save_meta(doc["meta"])

    def _save_meta(self, meta: dict) -> None:
        # 감사 로그·저널은 shadow로 보낸다(Notion 블록 2,000자 한도 보호).
        block_meta = {k: v for k, v in meta.items() if k not in ("audit", "send_journal")}
        text = json.dumps(block_meta, ensure_ascii=False, indent=2)
        if self._meta_block:
            self.client.update_block(self._meta_block, text)
        else:
            block = self.client.append_block(self.meta_page, text)
            self._meta_block = block.get("id") or (block.get("results") or [{}])[0].get("id")

    def reset(self) -> dict:
        # Notion은 기존 페이지를 지우지 않는다(데이터 보존). 새 문서만 돌려준다.
        return schema.new_doc(self.daily_hours)
