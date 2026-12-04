"""MCP / HTTP 서버 — 표준 라이브러리만으로 동작한다.

엔드포인트
  GET  /health                 상태 확인(로그인 불필요)
  GET  /                       사람이 읽는 안내 + 도구 목록
  GET  /tools                  도구 6개 스키마
  POST /tools/<name>           도구 직접 호출(curl 검증용, arguments=JSON body)
  POST /mcp                    MCP Streamable HTTP(JSON-RPC 2.0)
                               initialize · notifications/initialized · tools/list · tools/call · ping

실행
  python -m magam.server --host 0.0.0.0 --port 8787
  (MAGAM_MCP_TOKEN을 설정하면 Authorization: Bearer <token> 이 필요하다)

보안 경계
  - 읽기는 소스 어댑터가, 쓰기는 본인 저장소가 담당한다. 외부 발송·제출은 승인 토큰 없이 거부한다.
  - 요청 본문·메일 내용은 로그로 남기지 않는다.
  - 상태 변경 요청은 앱 단위 트랜잭션 잠금(`App.tx_lock`)에서 **직렬화**한다(P0-3).
    ThreadingHTTPServer가 요청을 병렬로 받아도 load→modify→save가 겹치지 않는다.
  - 호출자 `now`는 계산·데모용이고, 승인 만료·발송 한도·감사 로그는 서버 실제 시각을 쓴다(P0-2).
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import __version__, tools
from . import timeutil as T
from .adapters import JsonStore, NotionStore, from_env
from .errors import E_APPROVAL_REQUIRED, E_INPUT, E_SOURCE_AUTH, MagamError

def core_confirm_required(settings: dict) -> bool:
    """접수 확인에 사용자 승인이 필요한지(설정/비밀키 기준)."""
    from . import core as core_mod
    return core_mod.confirm_approval_required(settings)


SERVER_NAME = "magam-deadline-keeper"
PROTOCOL_VERSION = "2024-11-05"
MAX_BODY = 1_000_000
_LOCK = threading.RLock()


# =========================================================================== 앱 상태
class App:
    """서버 상태. 실계정·실저장 모드에서는 토큰 없이 뜨지 않는다(P0-4).

    - `store.name == "json"` + `sources.name == "fixture"` 인 **로컬 테스트 모드만** 토큰 없이 허용한다.
    - gog(실계정)·notion(실저장) 모드에서 `MAGAM_MCP_TOKEN`이 비어 있으면 생성 자체가 거부된다.
    - `sender`를 주지 않으면 브리핑 발송은 `E_NOT_CONNECTED`로 거부된다(허위 성공 금지).
    """

    def __init__(self, store, sources, token: str = "", demo_mode: bool = True, llm=None,
                 sender=None, allow_insecure: bool = False, approval_secret: str | None = None):
        self.store = store
        self.sources = sources
        self.token = (token or "").strip()
        self.demo_mode = demo_mode
        # 서버에 설정된 LLM 인스턴스 하나를 모든 경로(Agent·MCP 개별 초안)가 공유한다(P1-2).
        if llm is None:
            from .llm import from_env as _llm_from_env
            try:
                llm = _llm_from_env()
            except Exception:
                llm = None
        self.llm = llm
        self.sender = sender
        # 상태 변경 직렬화 잠금(P0-3) — 서버 인스턴스마다 하나.
        self.tx_lock = threading.RLock()
        self.store_name = getattr(store, "name", "?")
        self.sources_name = getattr(sources, "name", "?")
        # fixture+json 조합만 '로컬 테스트 모드'로 본다 — 실제 계정·실제 저장이면 토큰이 필수.
        self.real_mode = not (self.store_name == "json" and self.sources_name == "fixture")
        self.require_token = bool(self.real_mode and not allow_insecure)
        if self.require_token and not self.token:
            raise MagamError(
                E_SOURCE_AUTH,
                f"실계정·실저장 모드(store={self.store_name}, sources={self.sources_name})에서는 "
                "MAGAM_MCP_TOKEN 없이 서버를 시작할 수 없습니다. "
                "토큰을 설정하거나 로컬 테스트(fixture+json) 모드를 쓰세요.")
        secret = (approval_secret if approval_secret is not None
                  else os.environ.get("MAGAM_APPROVAL_SECRET", "")).strip()
        # 실계정·실저장 모드에서는 접수 확인 승인 비밀키도 **필수**다(승인 없이 접수 확정 금지, v0.4.1).
        if self.real_mode and not secret:
            raise MagamError(
                E_APPROVAL_REQUIRED,
                f"실계정·실저장 모드(store={self.store_name}, sources={self.sources_name})에서는 "
                "MAGAM_APPROVAL_SECRET(사용자 승인 비밀키)이 필수입니다. "
                "설정하지 않으면 접수 확인·발송 승인을 서버가 강제할 수 없습니다.")
        confirm_flag = os.environ.get("MAGAM_REQUIRE_CONFIRM_APPROVAL", "").strip().lower()
        settings = {
            "approval_secret": secret,
            "sender": sender,
            "require_send_approval": os.environ.get("MAGAM_REQUIRE_SEND_APPROVAL", "0") in ("1", "true", "True"),
            "llm": llm,
            "demo_mode": demo_mode,
        }
        if self.real_mode:
            # 실운영에서는 접수 확인 승인을 끄지 못하게 서버가 강제한다(환경변수 0도 무시).
            settings["require_confirm_approval"] = True
            settings["real_mode"] = True
        elif confirm_flag in ("1", "true", "yes", "on"):
            settings["require_confirm_approval"] = True
        elif confirm_flag in ("0", "false", "no", "off"):
            settings["require_confirm_approval"] = False
        # 이 딕셔너리는 AgentRunner와 공유된다(공휴일·점유 스냅샷 포함, P1-1).
        self.ctx = tools.ToolContext(store, sources, settings=settings)

    def health(self) -> dict:
        return {
            "ok": True,
            "server": SERVER_NAME,
            "version": __version__,
            "store": self.store_name,
            "sources": self.sources_name,
            "tools": len(tools.TOOL_NAMES),
            "agent": "/agent/run",
            "llm": self._llm_name(),
            "auth": "required" if self.require_token else ("enabled" if self.token else "none"),
            "send_adapter": getattr(self.sender, "name", None) if self.sender else None,
            "confirm_approval": bool(core_confirm_required(self.ctx.settings)),
            "store_capabilities": (self.store.capabilities()
                                   if hasattr(self.store, "capabilities") else {"backend": self.store_name}),
            "security_now": T.to_iso(T.now_ms()),
            "kst": T.to_iso(T.now_ms()),
        }

    def _llm_name(self) -> str:
        if self.llm is not None:
            return f"{getattr(self.llm, 'name', '?')}:{getattr(self.llm, 'model', '')}"
        try:
            from .llm import from_env
            client = from_env()
            return f"{getattr(client, 'name', '?')}:{getattr(client, 'model', '')}"
        except Exception:
            return "unavailable"

    # ---------------------------------------------------------------- Agent 한 바퀴
    def run_agent(self, args: dict | None = None) -> dict:
        """`POST /agent/run` — 읽기·초안까지만. 발송·제출 플래그는 받지 않는다."""
        from .agent import AgentRunner
        from .llm import from_env
        args = args or {}
        now = T.now_ms()
        if args.get("now"):
            parsed = T.parse_iso(args.get("now"))
            if parsed is None:
                raise MagamError(E_INPUT, f"now를 읽을 수 없습니다: {args.get('now')!r}")
            now = parsed
        runner = AgentRunner(
            self.store, self.sources, llm=self.llm or from_env(),
            settings=self.ctx.settings)          # 복사하지 않는다 — 시간 입력 공유(P1-1)
        max_items = 10 if args.get("max_items") is None else max(1, min(int(args["max_items"]), 40))
        drafts = 2 if args.get("drafts") is None else max(0, int(args["drafts"]))
        return runner.run_cycle(
            now=now,
            mail_days=int(args.get("mail_days") or 7),
            calendar_days=int(args.get("calendar_days") or 30),
            max_items=max_items,
            evidence=bool(args.get("evidence", True)),
            auto_run=bool(args.get("auto_run", True)),
            include_attachments=bool(args.get("include_attachments", True)),
            drafts=drafts)


def build_app() -> App:
    """환경변수로 앱을 만든다.

    **보안 설정 검사가 어댑터 초기화보다 먼저**다(v0.4.2). 실계정·실저장 모드에서 토큰·승인 비밀키가
    없으면 gog·Notion 어댑터를 **만들지 않고** 바로 거부한다(`E_SOURCE_AUTH`·`E_APPROVAL_REQUIRED`).
    그래야 gog 설치 여부와 무관하게 같은 설정 오류가 같은 코드로 보고된다(환경 의존 실패 방지).
    """
    cfg = from_env()
    backend = cfg["backend"]
    mode = os.environ.get("MAGAM_GOOGLE_SOURCE_MODE", "fixture").lower()
    token = os.environ.get("MAGAM_MCP_TOKEN", "").strip()
    approval_secret = os.environ.get("MAGAM_APPROVAL_SECRET", "").strip()
    real_mode = backend != "json" or mode != "fixture"
    if real_mode and not token:
        raise MagamError(E_SOURCE_AUTH,
                         f"실계정·실저장 모드(store={backend}, sources={mode})에서는 "
                         "MAGAM_MCP_TOKEN이 필수입니다. .env.example을 참고해 토큰을 설정해 주세요.")
    if real_mode and not approval_secret:
        raise MagamError(E_APPROVAL_REQUIRED,
                         f"실계정·실저장 모드(store={backend}, sources={mode})에서는 "
                         "MAGAM_APPROVAL_SECRET(접수 확인 승인 비밀키)이 필수입니다. "
                         ".env.example을 참고해 설정해 주세요.")

    # ---- 필수 보안 설정을 확인한 뒤에만 어댑터(저장소·수집기)를 초기화한다
    if backend == "notion":
        store = NotionStore.from_env()
    else:
        store = JsonStore(cfg["path"], daily_hours=float(cfg["daily_hours"] or 4))
    if mode == "fixture":
        from .adapters.google_sources import FixtureGoogleSources
        sources = FixtureGoogleSources()
    else:
        from .adapters.google_sources import from_env as google_from_env
        sources = google_from_env()
    return App(store, sources, token=token, approval_secret=approval_secret,
               demo_mode=os.environ.get("MAGAM_DEMO_MODE", "1") not in ("0", "false", "False"))


# =========================================================================== HTTP 핸들러
class Handler(BaseHTTPRequestHandler):
    server_version = SERVER_NAME
    protocol_version = "HTTP/1.1"
    app: App = None       # type: ignore[assignment]

    # ------------------------------------------------------------------ 유틸
    def log_message(self, fmt, *args):     # 본문·경로를 남기지 않는다
        pass

    def _send(self, status: int, payload, extra_headers: dict | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Mcp-Session-Id, Accept")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_text(self, status: int, text: str, ctype: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = (self.app.token or "").strip()
        if not token:
            # 실계정·실저장 모드에서 토큰 없이 뜬 서버는 요청도 거부한다(방어).
            return not getattr(self.app, "require_token", False)
        header = self.headers.get("Authorization") or ""
        return header.strip() == f"Bearer {token}"

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise MagamError(E_INPUT, "요청 본문이 너무 큽니다.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MagamError(E_INPUT, f"JSON 본문을 읽을 수 없습니다: {exc}") from exc
        if not isinstance(data, dict):
            raise MagamError(E_INPUT, "JSON 객체를 보내 주세요.")
        return data

    # ------------------------------------------------------------------ 라우팅
    def do_OPTIONS(self):        # noqa: N802
        self._send(204, None)

    def do_GET(self):            # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send(200, self.app.health())
            return
        if not self._authorized():
            self._send(401, {"ok": False, "error": {"code": "E_SOURCE_AUTH",
                                                    "message": "토큰이 필요합니다.", "retryable": False}})
            return
        if path == "/":
            self._send_text(200, _index_text())
            return
        if path == "/tools":
            self._send(200, {"ok": True, "tools": tools.manifest(),
                             "store": getattr(self.app.store, "name", "?")})
            return
        if path == "/mcp":
            self._send(405, {"ok": False, "error": {"code": E_INPUT,
                                                    "message": "MCP는 POST로 호출합니다(Streamable HTTP).",
                                                    "retryable": False}},
                       {"Allow": "POST"})
            return
        self._send(404, {"ok": False, "error": {"code": "E_NOT_FOUND",
                                                "message": f"없는 경로입니다: {path}", "retryable": False}})

    def do_POST(self):           # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._authorized():
            self._send(401, {"ok": False, "error": {"code": "E_SOURCE_AUTH",
                                                    "message": "토큰이 필요합니다.", "retryable": False}})
            return
        try:
            body = self._body()
        except MagamError as exc:
            self._send(400, exc.to_dict())
            return

        if path == "/mcp":
            self._handle_mcp(body)
            return
        if path == "/agent/run":
            try:
                with self.app.tx_lock:            # P0-3: 상태 변경 직렬화
                    result = self.app.run_agent(body)
            except MagamError as exc:
                self._send(400, exc.to_dict())
                return
            self._send(200 if result.get("ok") else 400, result)
            return
        if path.startswith("/tools/"):
            name = path[len("/tools/"):]
            with self.app.tx_lock:                # P0-3: 상태 변경 직렬화
                result = tools.dispatch(self.app.ctx, name, body)
            status = 200 if result.get("ok") else 400
            self._send(status, result)
            return
        self._send(404, {"ok": False, "error": {"code": "E_NOT_FOUND",
                                                "message": f"없는 경로입니다: {path}", "retryable": False}})

    # ------------------------------------------------------------------ MCP
    def _handle_mcp(self, body) -> None:
        if isinstance(body, list):        # JSON-RPC batch
            replies = [r for r in (self._rpc_one(m) for m in body) if r is not None]
            self._send(200, replies)
            return
        reply = self._rpc_one(body)
        if reply is None:
            self._send(202, None)          # notification
            return
        headers = {}
        if body.get("method") == "initialize":
            headers["Mcp-Session-Id"] = uuid.uuid4().hex
        self._send(200, reply, headers)

    def _rpc_one(self, message: dict) -> dict | None:
        if not isinstance(message, dict):
            return _rpc_error(None, -32600, "Invalid Request")
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}
        is_notification = "id" not in message

        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": ("마감지킴이 — 마감을 지킬 수 있게 만드는 개인 PM 도구. "
                                 "날짜·점수·누적·발송 판정은 도구가 계산하고, 모델은 문장에서 근거만 뽑는다."),
            }
            return None if is_notification else {"jsonrpc": "2.0", "id": msg_id, "result": result}

        if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
            return None

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id,
                    "result": {"tools": [{"name": t["name"], "description": t["description"],
                                          "inputSchema": t["inputSchema"]} for t in tools.manifest()]}}

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            with self.app.tx_lock:                # P0-3: 상태 변경 직렬화
                result = tools.dispatch(self.app.ctx, name, arguments)
            text = json.dumps(result, ensure_ascii=False)
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text", "text": text}],
                "structuredContent": result,
                "isError": not result.get("ok", False),
            }}

        if method in ("resources/list", "prompts/list"):     # 미지원 기능은 빈 목록으로 응답
            key = "resources" if method.startswith("resources") else "prompts"
            return {"jsonrpc": "2.0", "id": msg_id, "result": {key: []}}

        return None if is_notification else _rpc_error(msg_id, -32601, f"Method not found: {method}")


def _rpc_error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _index_text() -> str:
    lines = [f"{SERVER_NAME} v{__version__} — 마감지킴이 MCP 서버", "",
             "GET  /health   상태", "GET  /tools    도구 스키마", "POST /tools/<name>  도구 호출",
             "POST /agent/run  LLM 자율 루프 1바퀴(읽기·초안·승인대기까지만)",
             "POST /mcp      MCP(JSON-RPC 2.0, Streamable HTTP)", "", "도구:"]
    for t in tools.manifest():
        lines.append(f"- {t['name']}: {t['description'].splitlines()[0]}")
    return "\n".join(lines) + "\n"


def make_server(app: App, host: str = "0.0.0.0", port: int = 8787) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="마감지킴이 MCP 서버")
    parser.add_argument("--host", default=os.environ.get("MAGAM_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MAGAM_PORT", "8787")))
    args = parser.parse_args(argv)

    try:
        app = build_app()
    except MagamError as exc:          # 설정 미비(토큰·Notion 키 등)는 조용히 뜨지 않는다
        print(f"[{SERVER_NAME}] 시작 거부: {exc.code} — {exc.message}", flush=True)
        return 2
    httpd = make_server(app, args.host, args.port)
    print(f"[{SERVER_NAME}] http://{args.host}:{args.port}  store={app.store_name} "
          f"sources={app.sources_name} auth={'required' if app.require_token else 'none'}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
