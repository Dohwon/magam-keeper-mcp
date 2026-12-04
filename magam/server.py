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
import hmac
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__, demo, tools
from . import timeutil as T
from .adapters import JsonStore, NotionStore, from_env
from .errors import E_APPROVAL_REQUIRED, E_INPUT, E_LINK_CODE, E_SOURCE_AUTH, MagamError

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
                 sender=None, allow_insecure: bool = False, approval_secret: str | None = None,
                 tenants: "demo.DemoManager | None" = None):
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
            "public_base_url": os.environ.get("MAGAM_PUBLIC_BASE_URL", "").strip().rstrip("/"),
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
        # v0.5 — 데모 테넌트(연결 코드·세션 쿠키·웹 승인). 있으면 모든 상태 도구가 테넌트 단위로 격리된다.
        self.tenants = tenants
        if tenants is not None:
            self.ctx.tenants = tenants
            if tenants.public_base_url:
                self.ctx.settings["public_base_url"] = tenants.public_base_url
            else:
                tenants.public_base_url = self.ctx.settings.get("public_base_url") or ""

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
            "demo_tenants": self.tenants is not None,
            "demo_start": "/demo" if self.tenants is not None else None,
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
    def run_agent(self, args: dict | None = None, ctx: tools.ToolContext | None = None) -> dict:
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
        base = ctx or self.ctx
        runner = AgentRunner(
            base.store, base.sources, llm=self.llm or from_env(),
            settings=base.settings,          # 복사하지 않는다 — 시간 입력 공유(P1-1)
            tenant=base.tenant, generation=base.generation)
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
    tenants = None
    if os.environ.get("MAGAM_DEMO_TENANTS", "").strip().lower() in ("1", "true", "yes", "on"):
        # 데모 테넌트 — 심사위원이 같은 시연을 서로 격리해 처음부터 반복할 수 있게 한다.
        root = os.environ.get("MAGAM_DEMO_DIR", "").strip() or None
        base_now = None
        raw_base = os.environ.get("MAGAM_DEMO_BASE_NOW", "").strip()
        if raw_base:
            parsed = T.parse_iso(raw_base)
            if parsed is None:
                raise MagamError(E_INPUT, f"MAGAM_DEMO_BASE_NOW를 읽을 수 없습니다: {raw_base!r}")
            base_now = parsed
        tenants = demo.DemoManager(root=root, base_now=base_now,
                                   daily_hours=float(os.environ.get("MAGAM_DEMO_DAILY_HOURS")
                                                     or demo.DEFAULT_DAILY_HOURS),
                                   ttl_minutes=int(os.environ.get("MAGAM_DEMO_APPROVAL_TTL_MINUTES")
                                                   or demo.DEFAULT_TTL_MINUTES),
                                   public_base_url=os.environ.get("MAGAM_PUBLIC_BASE_URL", ""))
    return App(store, sources, token=token, approval_secret=approval_secret,
               demo_mode=os.environ.get("MAGAM_DEMO_MODE", "1") not in ("0", "false", "False"),
               tenants=tenants)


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

    # ------------------------------------------------------------------ 데모 웹(HTML)
    def _send_html(self, status: int, text: str, extra_headers: dict | None = None) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                         "frame-ancestors 'none'; base-uri 'none'")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            if key.strip() == name:
                return value.strip()
        return None

    def _cookie_secure(self) -> bool:
        """세션 쿠키 Secure 속성 — HTTPS 프록시면 항상, 로컬 HTTP 테스트는 설정으로만 해제."""
        env = os.environ.get("MAGAM_DEMO_COOKIE_SECURE")
        if env is not None and env.strip() != "":
            return env.strip().lower() not in ("0", "false", "no", "off")
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
        if proto == "http":
            return False
        return True

    def _form(self) -> dict:
        """application/x-www-form-urlencoded — 본문·비밀번호를 로그에 남기지 않는다."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise MagamError(E_INPUT, "요청 본문이 너무 큽니다.")
        raw = self.rfile.read(length).decode("utf-8", "replace")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                data = json.loads(raw or "{}")
            except json.JSONDecodeError as exc:
                raise MagamError(E_INPUT, f"JSON 본문을 읽을 수 없습니다: {exc}") from exc
            return data if isinstance(data, dict) else {}
        parsed = parse_qs(raw, keep_blank_values=True)
        return {k: (v[0] if isinstance(v, list) and v else "") for k, v in parsed.items()}

    def _query(self) -> dict:
        parsed = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        return {k: (v[0] if v else "") for k, v in parsed.items()}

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
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        # ---- 데모 웹페이지는 MCP 자격 증명 없이 열린다(심사위원이 로그인 없이 시연).
        if self.app.tenants is not None and path in ("/demo", "/start"):
            return self._demo_start(new=self._query().get("new") in ("1", "true"))
        if self.app.tenants is not None and path.startswith("/approve/"):
            return self._demo_approve_get(path[len("/approve/"):])
        if self.app.tenants is not None and path == "/demo/state":
            return self._demo_state()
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
        # ---- 데모 승인·초기화 POST는 세션 쿠키 + CSRF로만 인증한다(MCP 토큰으로는 불가).
        if self.app.tenants is not None and (path == "/demo/approve" or path == "/demo/reset"
                                            or path.startswith("/approve/")):
            return self._demo_post(path)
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
                ctx = self._tenant_ctx_from(body, header_name="X-Magam-Link-Code")
                with self.app.tx_lock:            # P0-3: 상태 변경 직렬화
                    result = self.app.run_agent(body, ctx=ctx)
            except MagamError as exc:
                self._send(400, exc.to_dict())
                return
            self._send(200 if result.get("ok") else 400, result)
            return
        if path.startswith("/tools/"):
            name = path[len("/tools/"):]
            base = self._absolute_base()
            if base and not self.app.ctx.settings.get("public_base_url"):
                self.app.ctx.settings["public_base_url"] = base
            with self.app.tx_lock:                # P0-3: 상태 변경 직렬화
                result = tools.dispatch(self.app.ctx, name, body)
            status = 200 if result.get("ok") else 400
            self._send(status, result)
            return
        self._send(404, {"ok": False, "error": {"code": "E_NOT_FOUND",
                                                "message": f"없는 경로입니다: {path}", "retryable": False}})

    # ------------------------------------------------------------------ 데모
    def _require_tenants(self) -> "demo.DemoManager":
        if self.app.tenants is None:
            raise MagamError(E_INPUT, "데모 테넌트가 켜져 있지 않습니다(MAGAM_DEMO_TENANTS=1).")
        return self.app.tenants

    def _tenant_ctx_from(self, body: dict, header_name: str = "X-Magam-Link-Code"):
        """테넌트가 켜져 있으면 연결 코드로 그 테넌트 컨텍스트를 만든다(/agent/run 경로)."""
        if self.app.tenants is None:
            return None
        mgr = self.app.tenants
        code = (body or {}).get("link_code") or self.headers.get(header_name) or ""
        tenant = mgr.by_code(str(code).strip()) if code else None
        if tenant is None:
            raise MagamError(E_LINK_CODE, demo.LINK_CODE_ERROR)
        return tenant.context(self.app.ctx)

    def _demo_start(self, new: bool = False) -> None:
        mgr = self._require_tenants()
        cookie = self._cookie(demo.SESSION_COOKIE)
        tenant = mgr.by_session(cookie)
        created = False
        if tenant is None or new:
            tenant = mgr.create()
            created = True
        note = ""
        query = self._query()
        if query.get("done") == "approve":
            note = "승인 처리가 완료되었습니다. 채팅으로 돌아가 결과를 확인하세요."
        elif query.get("done") == "reset":
            note = "데모를 초기화했습니다. 이전 승인 요청과 늦게 끝난 초안 생성은 새 상태를 바꾸지 못합니다."
        elif query.get("reset"):
            note = ""
        if query.get("invalid"):
            note = query.get("invalid")[:300]
        pending = mgr.pending_for_page(tenant)
        headers = {}
        if created:
            headers["Set-Cookie"] = demo.cookie_header(tenant, secure=self._cookie_secure())
        self._send_html(200, demo.page_start(tenant, pending, generation_note=note), headers)

    def _demo_approve_get(self, request_id: str) -> None:
        mgr = self._require_tenants()
        tenant = mgr.by_session(self._cookie(demo.SESSION_COOKIE))
        request_id = request_id.strip()
        reason = ""
        if self._query().get("invalid"):
            reason = self._query().get("invalid")[:300]
        if tenant is None:
            # 쿠키 없음 — 요약만. 초안 전문·버튼·토큰은 결코 내보내지 않는다.
            req = mgr.find_any(request_id)
            return self._send_html(200, demo.page_approve(req, owned=False))
        req = mgr.detail_for_page(tenant, request_id)
        if req is None:
            # 다른 테넌트의 요청이거나 없는 요청 — 존재 여부도 알리지 않는다.
            return self._send_html(404, demo.page_approve(None, owned=False))
        self._send_html(200, demo.page_approve(req, owned=True, reason=reason))

    def _demo_state(self) -> None:
        """승인함 자동 갱신용 JSON — 쿠키 소유 탭에만 대기 목록을 준다(토큰·CSRF 없음)."""
        mgr = self._require_tenants()
        tenant = mgr.by_session(self._cookie(demo.SESSION_COOKIE))
        if tenant is None:
            self._send(403, {"ok": False, "error": {"code": E_APPROVAL_REQUIRED,
                                                    "message": "데모 시작 페이지에서 승인하세요.",
                                                    "retryable": False}})
            return
        rows = [{k: v for k, v in row.items() if k in
                 ("request_id", "action", "action_ko", "deadline_id", "deadline_name",
                  "content_hash", "draft_version", "expires_at")}
                for row in mgr.pending_for_page(tenant)]
        self._send(200, {"ok": True, "generation": tenant.generation, "pending": rows,
                         "count": len(rows)})

    def _demo_post(self, path: str) -> None:
        mgr = self._require_tenants()
        tenant = mgr.by_session(self._cookie(demo.SESSION_COOKIE))
        try:
            form = self._form()
        except MagamError as exc:
            return self._send_html(400, demo.page_result(False, "요청을 읽을 수 없습니다", exc.message))
        if tenant is None:
            return self._send_html(403, demo.page_result(
                False, "승인할 수 없습니다",
                "이 브라우저에는 데모 세션 쿠키가 없습니다. 데모 시작 페이지에서 승인하세요."))
        if path == "/demo/reset":
            csrf = str(form.get("csrf") or "")
            if not csrf or not hmac.compare_digest(csrf, tenant.admin_csrf):
                return self._send_html(403, demo.page_result(
                    False, "초기화할 수 없습니다", "CSRF 토큰이 맞지 않습니다. 페이지를 새로 열어 주세요."))
            mgr.reset(tenant)
            return self._send_redirect("/demo?done=reset")
        request_id = form.get("request_id") or (path[len("/approve/"):] if path.startswith("/approve/") else "")
        try:
            mgr.apply(tenant, str(request_id), form.get("csrf"), form.get("action"))
        except MagamError as exc:
            return self._send_html(403, demo.page_result(False, "승인할 수 없습니다", exc.message))
        return self._send_redirect("/demo?done=approve")

    def _send_redirect(self, location: str, status: int = 303) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _absolute_base(self) -> str:
        """채팅에 돌려줄 승인 링크의 기본 주소 — 설정이 없으면 요청 헤드를 쓴다."""
        configured = (self.app.ctx.settings.get("public_base_url") or "").strip()
        if configured:
            return configured.rstrip("/")
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return ""
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        scheme = proto if proto in ("http", "https") else "https"
        base = f"{scheme}://{host}"
        if self.app.tenants is not None and not self.app.tenants.public_base_url:
            self.app.tenants.public_base_url = base
        return base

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
            instructions = ("마감지킴이 — 마감을 지킬 수 있게 만드는 개인 PM 도구. "
                            "날짜·점수·누적·발송 판정은 도구가 계산하고, 모델은 문장에서 근거만 뽑는다.")
            if self.app.tenants is not None:
                instructions += (" 데모 모드: 사용자가 준 6자 연결 코드를 모든 도구 호출의 "
                                 "link_code로 보내 이 대화를 데모에 이어라. 승인은 도구로 할 수 없고, "
                                 "승인 요청의 url(데모 시작 페이지 승인함·승인 링크)에서 사용자가 한다.")
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": instructions,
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
            base = self._absolute_base()
            if base and not self.app.ctx.settings.get("public_base_url"):
                self.app.ctx.settings["public_base_url"] = base
            with self.app.tx_lock:                # P0-3: 상태 변경 직렬화
                result = tools.dispatch(self.app.ctx, name, arguments,
                                        conversation=self.headers.get("Mcp-Session-Id"))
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
             "POST /mcp      MCP(JSON-RPC 2.0, Streamable HTTP)",
             "GET  /demo     데모 시작 페이지(연결 코드·승인함) — 로그인 없음",
             "GET  /approve/<request_id>  승인 페이지(세션 쿠키 필요)", "", "도구:"]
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
