"""v0.5 계약 테스트 — 데모 테넌트 · 연결 코드 · 웹 승인 · 버전 분리 · 접수 판정.

기획안 v5의 12/5~7 구현과 12/9 통과 기준(진행 조건 ①②)을 계약으로 고정한다.

  A  연결 코드: 6자·혼동 문자 제외, 누락·불일치 시 상태를 바꾸지 않고 고정 오류
  B  데모 시작 페이지: 테넌트 생성·세션 쿠키(HttpOnly·SameSite=Lax·Secure)·연결 코드·승인함
  C  승인 페이지: 쿠키 소유 브라우저만 초안 전문·버튼·CSRF. 아니면 요약과 안내만
  D  승인 POST: 세션·CSRF·유효성(만료·1회·세대·초안 버전) — 거절 7종
  E  세대: reset 후 이전 승인 요청·늦게 끝난 초안 저장은 새 상태를 바꾸지 못함, 테넌트 격리
  F  버전 분리: 계획 버전은 승인 유지, 초안 내용 버전만 승인 무효
  G  접수: 근거 어긋남 차단 / 근거 없음 → 사용자 확인 완료(근거 없음) 분리 집계
  H  노출 금지: 어떤 도구 응답에도 승인 토큰·세션 쿠키·CSRF가 없다. 승인 도구도 없다
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener
from http.cookiejar import CookieJar

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from magam import core, demo, schema, server, tools          # noqa: E402
from magam import timeutil as T                             # noqa: E402
from magam.adapters import FixtureGoogleSources, JsonStore  # noqa: E402

BASE = T.to_ms(2026, 12, 9, 9, 0)          # 데모 기준 시각(수 09:00)
SUBMIT_A = T.to_ms(2026, 12, 9, 9, 5)      # A 접수 메일 수신 = 제출 시각
QUOTE_A = "코드나무 2026-3기 콘텐츠 공모전 기획안이 정상 접수되었습니다."
QUOTE_A_NOID = "제출하신 서류가 정상 접수되었습니다."
QUOTE_B = "오픈테크 서류전형 지원이 정상 접수되었습니다."
TOKEN_RE = re.compile(r"v2\.\d+\.[0-9a-f]{24}")


# =========================================================================== 하네스
class DemoCase(unittest.TestCase):
    token = ""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._saved_cookie_env = os.environ.get("MAGAM_DEMO_COOKIE_SECURE")
        os.environ["MAGAM_DEMO_COOKIE_SECURE"] = "0"    # 로컬 HTTP 테스트 — Secure 쿠키는 브라우저가 안 보낸다
        self.addCleanup(self._restore_cookie_env)
        self.mgr = demo.DemoManager(root=Path(self.tmp.name) / "tenants", base_now=BASE,
                                    public_base_url="")
        self.app = server.App(JsonStore(Path(self.tmp.name) / "main.json"),
                              FixtureGoogleSources(), token=self.token, tenants=self.mgr)
        self.httpd = server.make_server(self.app, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _restore_cookie_env(self):
        if self._saved_cookie_env is None:
            os.environ.pop("MAGAM_DEMO_COOKIE_SECURE", None)
        else:
            os.environ["MAGAM_DEMO_COOKIE_SECURE"] = self._saved_cookie_env

    def _stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    # ---------------------------------------------------------------- HTTP
    def opener(self):
        jar = CookieJar()
        return build_opener(HTTPCookieProcessor(jar)), jar

    def request(self, opener, path, form=None, headers=None):
        data = urlencode(form).encode() if form is not None else None
        url = path if str(path).startswith("http") else f"http://127.0.0.1:{self.port}{path}"
        req = Request(url, data=data,
                      method="POST" if data is not None else "GET",
                      headers={"Content-Type": "application/x-www-form-urlencoded",
                               **(headers or {})})
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except HTTPError as exc:
            return exc.code, exc.read().decode("utf-8"), dict(exc.headers)

    def rpc(self, opener, payload, headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(f"http://127.0.0.1:{self.port}/mcp", data=data, method="POST",
                      headers={"Content-Type": "application/json", **(headers or {})})
        with opener.open(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)

    def start_page(self, opener):
        status, body, headers = self.request(opener, "/demo")
        self.assertEqual(status, 200)
        return body, headers

    def tenant_of(self, jar):
        values = [c.value for c in jar if c.name == demo.SESSION_COOKIE]
        self.assertTrue(values, "세션 쿠키가 없습니다")
        tenant = self.mgr.by_session(values[0])
        self.assertIsNotNone(tenant)
        return tenant

    # ---------------------------------------------------------------- 도구
    def tool(self, name, args=None, conversation="conv-1", code=None):
        payload = dict(args or {})
        if code:
            payload["link_code"] = code
        return tools.dispatch(self.app.ctx, name, payload, conversation=conversation)

    def schedule(self, conversation="conv-1"):
        res = self.tool("compute_risk_and_schedule", {}, conversation=conversation)
        self.assertTrue(res["ok"], res)
        return res

    def deadline_named(self, schedule, needle):
        for row in schedule["items"]:
            if needle in (row["name"] or ""):
                return row
        raise AssertionError(f"마감 없음: {needle}")

    def link(self, tenant, conversation="conv-1"):
        out = self.tool("run_agent_cycle", {"demo": {"action": "link"}}, conversation=conversation,
                        code=tenant.code)
        self.assertTrue(out["ok"], out)
        return out

    def draft_request(self, tenant, conversation="conv-1"):
        self.link(tenant, conversation)
        schedule = self.schedule(conversation)
        a = self.deadline_named(schedule, "코드나무")
        out = self.tool("execute_delegated_task",
                        {"deadline_id": a["deadline_id"], "action": "run"},
                        conversation=conversation)
        self.assertTrue(out["ok"], out)
        self.assertTrue(out.get("approval_requests"), out)
        return a, out["approval_requests"][0]

    def csrf_in(self, page, request_id=None):
        if request_id:
            block = page.split(request_id, 1)[-1]
            found = re.search(r'name="csrf" value="([^"]+)"', block)
            if found:
                return found.group(1)
        return re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def approve(self, opener, page_path, request_id, action="draft_approval", csrf=None):
        _, page, _ = self.request(opener, page_path)
        token = csrf if csrf is not None else self.csrf_in(page, request_id)
        return self.request(opener, "/demo/approve",
                            {"request_id": request_id, "action": action, "csrf": token})


# =========================================================================== A. 연결 코드
class TestLinkCode(DemoCase):
    def test_code_is_six_chars_without_confusing_letters(self):
        tenant = self.mgr.create()
        self.assertEqual(len(tenant.code), 6)
        self.assertRegex(tenant.code, r"^[2-9A-HJ-NP-Z]{6}$")
        for banned in "0O1lI":
            self.assertNotIn(banned, tenant.code)

    def test_missing_code_keeps_state_and_returns_fixed_error(self):
        tenant = self.mgr.create()
        before = len(tenant.store.load()["deadlines"])
        out = self.tool("compute_risk_and_schedule", {})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "E_LINK_CODE")
        self.assertEqual(out["error"]["message"], demo.LINK_CODE_ERROR)
        self.assertEqual(len(tenant.store.load()["deadlines"]), before)

    def test_wrong_code_returns_same_fixed_error(self):
        tenant = self.mgr.create()
        wrong = "ZZZZZZ" if tenant.code != "ZZZZZZ" else "YYYYYY"
        out = self.tool("execute_delegated_task", {"deadline_id": "x", "action": "run"}, code=wrong)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "E_LINK_CODE")
        self.assertEqual(out["error"]["message"], demo.LINK_CODE_ERROR)

    def test_link_binds_conversation_for_later_calls(self):
        tenant = self.mgr.create()
        linked = self.tool("run_agent_cycle", {"demo": {"action": "link"}}, code=tenant.code)
        self.assertTrue(linked["ok"], linked)
        self.assertEqual(linked["action"], "linked")
        later = self.tool("compute_risk_and_schedule", {})      # 코드 없이도 같은 대화
        self.assertTrue(later["ok"], later)
        # 코드나무·오픈테크 + 하루 2회 제한 시나리오(1차 11:30 · 2차 21:00)
        self.assertEqual(len(later["items"]), 4)

    def test_other_tenant_code_in_bound_conversation_is_rejected(self):
        first = self.mgr.create()
        second = self.mgr.create()
        self.assertTrue(self.tool("run_agent_cycle", {"demo": {"action": "link"}},
                                  code=first.code)["ok"])
        out = self.tool("compute_risk_and_schedule", {}, code=second.code)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["message"], demo.LINK_CODE_ERROR)

    def test_session_status_has_no_secret(self):
        tenant = self.mgr.create()
        out = self.tool("run_agent_cycle", {"demo": {"action": "status"}}, code=tenant.code)
        self.assertTrue(out["ok"], out)
        text = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(tenant.session_token, text)
        self.assertNotIn(tenant.approval_secret, text)
        self.assertNotIn(tenant.code, text)


# =========================================================================== B. 시작 페이지
class TestStartPage(DemoCase):
    def test_first_visit_creates_tenant_and_shows_code(self):
        opener, jar = self.opener()
        page, headers = self.start_page(opener)
        tenant = self.tenant_of(jar)
        self.assertIn(tenant.code, page)
        self.assertIn("승인함", page)
        self.assertIn("합성 데이터", page)
        self.assertIn(demo.SESSION_COOKIE, headers.get("Set-Cookie", ""))

    def test_cookie_attributes(self):
        os.environ.pop("MAGAM_DEMO_COOKIE_SECURE", None)     # 기본값(HTTPS 프록시 가정)
        opener, _jar = self.opener()
        _, headers = self.start_page(opener)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("Path=/", cookie)

    def test_refresh_reuses_same_tenant(self):
        opener, jar = self.opener()
        page1, _ = self.start_page(opener)
        tenant1 = self.tenant_of(jar)
        page2, _ = self.start_page(opener)
        self.assertIs(self.tenant_of(jar), tenant1)
        self.assertIn(tenant1.code, page2)
        self.assertEqual(len([t for t in self.mgr._tenants.values()]), 1)

    def test_start_alias_works(self):
        opener, jar = self.opener()
        status, body, headers = self.request(opener, "/start")
        self.assertEqual(status, 200)
        self.assertIn(self.tenant_of(jar).code, body)

    def test_inbox_lists_pending_draft_with_full_text(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        page, _ = self.start_page(opener)
        self.assertIn(req["request_id"], page)
        self.assertIn(req["content_hash"][:12], page)
        self.assertIn("초안 전문 보기", page)
        self.assertIn("승인 대기 1건", page)

    def test_start_page_has_auto_refresh_and_button(self):
        opener, jar = self.opener()
        page, _ = self.start_page(opener)
        self.assertIn('http-equiv="refresh"', page)
        self.assertIn("새로고침", page)
        self.assertIn("데모 초기화", page)

    def test_state_endpoint_needs_cookie_and_hides_csrf(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        status, body, _ = self.request(opener, "/demo/state")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["count"], 1)
        self.assertNotIn("csrf", json.dumps(data))
        other, _ = self.opener()
        status, _body, _ = self.request(other, "/demo/state")
        self.assertEqual(status, 403)

    def test_get_start_does_not_change_state(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        for _ in range(3):
            self.start_page(opener)
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")
        self.assertEqual(tenant.find_deadline(req["deadline_id"])["status"], "AWAITING_APPROVAL")


# =========================================================================== C. 승인 페이지
class TestApprovePage(DemoCase):
    def test_owner_sees_body_button_and_csrf(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        status, page, _ = self.request(opener, req["url"])
        self.assertEqual(status, 200)
        self.assertIn("승인</button>", page)
        self.assertIn("name=\"csrf\"", page)
        self.assertIn("기획안", page)
        self.assertIn(req["content_hash"][:12], page)

    def test_no_cookie_page_hides_body_button_and_token(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        other, _ = self.opener()
        status, page, _ = self.request(other, req["url"])
        self.assertEqual(status, 200)
        self.assertNotIn("승인</button>", page)
        self.assertNotIn("name=\"csrf\"", page)
        self.assertIn("데모 시작 페이지에서 승인하세요", page)
        self.assertIn(req["content_hash"][:12], page)      # 요약(행위·대상·해시)은 보여 준다
        self.assertNotIn("<pre>", page)                     # 초안 본문은 없다

    def test_other_tenant_cookie_cannot_see_request(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        other, _ = self.opener()
        self.start_page(other)                       # 다른 테넌트의 세션 쿠키
        status, page, _ = self.request(other, req["url"])
        self.assertEqual(status, 404)
        self.assertNotIn(req["content_hash"][:12], page)
        self.assertNotIn("승인</button>", page)

    def test_unknown_request_is_not_found(self):
        opener, _ = self.opener()
        self.start_page(opener)
        status, page, _ = self.request(opener, "/approve/deadbeefdeadbeef")
        self.assertEqual(status, 404)
        self.assertNotIn("승인</button>", page)


# =========================================================================== D. 승인 POST
class TestApprovePost(DemoCase):
    def test_owner_post_approves_draft(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        status, page, _ = self.approve(opener, req["url"], req["request_id"])
        self.assertEqual(status, 200)
        self.assertIn("승인 대기 0건", page)
        deadline = tenant.find_deadline(a["deadline_id"])
        self.assertNotEqual(deadline["status"], "AWAITING_APPROVAL")
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "approved")
        schedule = self.schedule()
        row = self.deadline_named(schedule, "코드나무")
        self.assertAlmostEqual(row["need_hours"], 0.5, places=2)
        self.assertEqual(row["deficit"], 0.0)          # 0.5h 부족 → 0.25h 여유

    def test_post_without_cookie_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        csrf = tenant.approvals[req["request_id"]]["csrf"]
        other, _ = self.opener()
        status, page, _ = self.request(other, "/demo/approve",
                                      {"request_id": req["request_id"],
                                       "action": req["action"], "csrf": csrf})
        self.assertEqual(status, 403)
        self.assertIn("세션 쿠키가 없습니다", page)
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")

    def test_post_with_other_session_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        csrf = tenant.approvals[req["request_id"]]["csrf"]
        other, _ = self.opener()
        self.start_page(other)
        status, page, _ = self.request(other, "/demo/approve",
                                      {"request_id": req["request_id"],
                                       "action": req["action"], "csrf": csrf})
        self.assertEqual(status, 403)
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")

    def test_post_with_wrong_csrf_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        status, page, _ = self.request(opener, "/demo/approve",
                                      {"request_id": req["request_id"],
                                       "action": req["action"], "csrf": "wrong-token"})
        self.assertEqual(status, 403)
        self.assertIn("CSRF", page)
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")

    def test_post_reuse_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        first = self.approve(opener, req["url"], req["request_id"])
        self.assertEqual(first[0], 200)
        csrf = tenant.approvals[req["request_id"]]["csrf"]
        again = self.request(opener, "/demo/approve",
                             {"request_id": req["request_id"], "action": req["action"],
                              "csrf": csrf})
        self.assertEqual(again[0], 403)
        self.assertIn("1회용", again[1])

    def test_expired_request_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        tenant.approvals[req["request_id"]]["expires_at"] = self.mgr.security_now() - 1000
        out = self.approve(opener, req["url"], req["request_id"])
        self.assertEqual(out[0], 403)
        self.assertIn("만료", out[1])
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "expired")

    def test_content_change_invalidates_pending_request(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        doc = tenant.store.load()
        deadline = schema.find_deadline(doc, a["deadline_id"])
        task = schema.find_task(deadline, deadline["tasks"][0]["task_id"])
        task["artifact"]["body_markdown"] = "완전히 다른 초안 본문"
        deadline["draft_version"] = int(deadline["draft_version"]) + 1
        deadline["draft_hash"] = core.artifact_digest(
            {t["task_id"]: (t.get("artifact") or {}).get("body_markdown") or ""
             for t in deadline["tasks"]})
        tenant.store.save(doc)
        out = self.approve(opener, req["url"], req["request_id"])
        self.assertEqual(out[0], 403)
        self.assertIn("초안 내용이 바뀌어", out[1])
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "invalidated")

    def test_wrong_action_reuse_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        csrf = tenant.approvals[req["request_id"]]["csrf"]
        out = self.request(opener, "/demo/approve",
                           {"request_id": req["request_id"],
                            "action": "confirm_submission", "csrf": csrf})
        self.assertEqual(out[0], 403)
        self.assertIn("행위 종류", out[1])
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")

    def test_post_with_mcp_credentials_only_is_rejected(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        _a, req = self.draft_request(tenant)
        csrf = tenant.approvals[req["request_id"]]["csrf"]
        bare, _ = self.opener()                     # 쿠키 없는 클라이언트
        status, page, _ = self.request(bare, "/demo/approve",
                                      {"request_id": req["request_id"],
                                       "action": req["action"], "csrf": csrf},
                                      headers={"Authorization": "Bearer test-token"})
        self.assertEqual(status, 403)
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")
        self.assertNotIn("승인</button>", page)

    def test_get_only_never_approves(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        for _ in range(3):
            self.request(opener, req["url"])
            self.request(opener, "/demo")
        self.assertEqual(tenant.approvals[req["request_id"]]["status"], "pending")
        self.assertEqual(tenant.find_deadline(a["deadline_id"])["status"], "AWAITING_APPROVAL")


# =========================================================================== E. 세대·격리
class TestGenerationAndIsolation(DemoCase):
    def test_reset_bumps_generation_and_invalidates_old_request(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        gen = tenant.generation
        _a, req = self.draft_request(tenant)
        csrf = tenant.approvals[req["request_id"]]["csrf"]
        out = self.request(opener, "/demo/reset", {"csrf": tenant.admin_csrf})
        self.assertEqual(out[0], 200)
        self.assertEqual(tenant.generation, gen + 1)
        self.assertNotIn(req["request_id"], tenant.approvals)
        status, page, _ = self.request(opener, "/demo/approve",
                                      {"request_id": req["request_id"], "action": req["action"],
                                       "csrf": csrf})
        self.assertEqual(status, 403)

    def test_reset_keeps_connection_code(self):
        tenant = self.mgr.create()
        self.assertTrue(self.tool("run_agent_cycle", {"demo": {"action": "link"}},
                                  code=tenant.code)["ok"])
        self.mgr.reset(tenant)
        again = self.tool("compute_risk_and_schedule", {})
        self.assertTrue(again["ok"], again)

    def test_stale_context_cannot_write_new_generation(self):
        tenant = self.mgr.create()
        old_ctx = tenant.context(self.app.ctx)          # 세대 1 스냅샷
        self.mgr.reset(tenant)                          # 세대 2
        before = json.dumps(tenant.store.load(), ensure_ascii=False, sort_keys=True)
        late = tools.dispatch(old_ctx, "execute_delegated_task",
                              {"deadline_id": tenant.deadline_ids()[0], "action": "run"})
        self.assertFalse(late["ok"])
        self.assertEqual(late["error"]["code"], "E_STALE_GENERATION")
        after = json.dumps(tenant.store.load(), ensure_ascii=False, sort_keys=True)
        self.assertEqual(before, after)                 # 새 세대 상태가 바뀌지 않는다

    def test_late_draft_cannot_touch_reset_state(self):
        tenant = self.mgr.create()
        old_ctx = tenant.context(self.app.ctx)
        self.mgr.reset(tenant)
        late = tools.dispatch(old_ctx, "upsert_deadline",
                              {"user_edit": {"deadline_id": tenant.deadline_ids()[0],
                                             "tasks": [{"task_id": tenant.deadline_ids()[0] + "#t1",
                                                        "hours": 3.0}]}})
        self.assertFalse(late["ok"])
        self.assertEqual(late["error"]["code"], "E_STALE_GENERATION")
        doc = tenant.store.load()
        self.assertEqual(doc["meta"]["runs"], {})

    def test_reset_of_one_tenant_keeps_other_tenant_state(self):
        one = self.mgr.create()
        two = self.mgr.create()
        _a, req = self.draft_request(one, conversation="c-one")
        csrf = one.approvals[req["request_id"]]["csrf"]
        self.mgr.apply(one, req["request_id"], csrf, "draft_approval")
        self.mgr.reset(one)
        self.assertEqual(two.generation, 1)
        sched = self.schedule(conversation="c-one")
        self.assertEqual(len(sched["items"]), 4)        # 초기화한 테넌트만 새 시드로 돌아간다
        other = self.mgr.create()
        self.assertEqual(other.generation, 1)

    def test_two_tenants_have_isolated_stores(self):
        one = self.mgr.create()
        two = self.mgr.create()
        self.draft_request(one, conversation="c1")
        self.assertEqual(two.store.load()["meta"]["runs"], {})
        self.assertNotEqual(one.store.path, two.store.path)

    def test_reset_via_tool_action(self):
        tenant = self.mgr.create()
        self.link(tenant)
        _a, req = self.draft_request(tenant)
        out = self.tool("run_agent_cycle", {"demo": {"action": "reset"}})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["generation"], 2)
        self.assertEqual(out["invalidated_requests"], 1)
        self.assertEqual(tenant.approvals, {})

    def test_two_sessions_run_the_same_demo_concurrently(self):
        one = self.mgr.create()
        two = self.mgr.create()
        results: dict[str, dict] = {}

        def run(name, tenant, conv):
            self.link(tenant, conv)
            results[name] = self.tool("execute_delegated_task",
                                      {"deadline_id": self.deadline_named(
                                          self.schedule(conv), "코드나무")["deadline_id"],
                                       "action": "run"}, conversation=conv)

        threads = [threading.Thread(target=run, args=("one", one, "c-a")),
                   threading.Thread(target=run, args=("two", two, "c-b"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertTrue(results["one"]["ok"], results["one"])
        self.assertTrue(results["two"]["ok"], results["two"])
        req_one = results["one"]["approval_requests"][0]["request_id"]
        req_two = results["two"]["approval_requests"][0]["request_id"]
        self.assertNotEqual(req_one, req_two)
        self.assertIn(req_one, one.approvals)
        self.assertIn(req_two, two.approvals)
        self.assertEqual(two.find_deadline(results["two"]["approval_requests"][0]["deadline_id"])["status"],
                         "AWAITING_APPROVAL")
        self.mgr.reset(one)
        self.assertEqual(two.generation, 1)


# =========================================================================== F. 버전 분리
class TestVersionSplit(DemoCase):
    def test_plan_edit_keeps_approved_draft(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        self.assertEqual(self.approve(opener, req["url"], req["request_id"])[0], 200)
        doc = tenant.store.load()
        deadline = schema.find_deadline(doc, a["deadline_id"])
        task = deadline["tasks"][0]
        self.assertEqual(task["status"], "done")        # 승인으로 완료된 초안 작업
        before_plan = deadline["plan_version"]
        before_draft = deadline["draft_version"]
        out = self.tool("upsert_deadline", {"user_edit": {
            "deadline_id": a["deadline_id"],
            "tasks": [{"task_id": task["task_id"], "hours": 1.5}]}})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["plan_version"], before_plan + 1)
        self.assertEqual(out["draft_version"], before_draft)
        after = tenant.find_deadline(a["deadline_id"])
        self.assertEqual(after["tasks"][0]["status"], "done")
        self.assertNotEqual(after["status"], "AWAITING_APPROVAL")
        schedule = self.schedule()
        row = self.deadline_named(schedule, "코드나무")
        self.assertAlmostEqual(row["need_hours"], 0.5, places=2)   # 승인분은 다시 부담이 되지 않는다

    def test_due_edit_bumps_plan_version_only(self):
        tenant = self.mgr.create()
        self.tool("run_agent_cycle", {"demo": {"action": "link"}}, code=tenant.code)
        a = self.deadline_named(self.schedule(), "코드나무")
        out = self.tool("upsert_deadline", {"user_edit": {
            "deadline_id": a["deadline_id"], "due": T.to_iso(T.to_ms(2026, 12, 9, 11, 0))}})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["plan_version"], 1)
        self.assertEqual(out["draft_version"], 0)

    def test_draft_change_bumps_draft_version(self):
        tenant = self.mgr.create()
        self.tool("run_agent_cycle", {"demo": {"action": "link"}}, code=tenant.code)
        a, req = self.draft_request(tenant)
        self.assertEqual(req["draft_version"], 1)
        self.assertEqual(tenant.find_deadline(a["deadline_id"])["draft_version"], 1)

    def test_compute_exposes_both_versions(self):
        tenant = self.mgr.create()
        self.tool("run_agent_cycle", {"demo": {"action": "link"}}, code=tenant.code)
        _a, req = self.draft_request(tenant)
        row = self.deadline_named(self.schedule(), "코드나무")
        self.assertIn("plan_version", row)
        self.assertIn("draft_version", row)
        self.assertEqual(row["draft_version"], req["draft_version"])


# =========================================================================== G. 접수 판정
class TestConfirmPaths(DemoCase):
    def _approved(self):
        opener, jar = self.opener()
        self.start_page(opener)
        tenant = self.tenant_of(jar)
        a, req = self.draft_request(tenant)
        self.assertEqual(self.approve(opener, req["url"], req["request_id"])[0], 200)
        return opener, tenant, a

    def test_mismatched_notice_is_blocked_without_request(self):
        _opener, tenant, _a = self._approved()
        b = self.deadline_named(self.schedule(), "오픈테크")
        open_tasks = [t["task_id"] for t in tenant.find_deadline(b["deadline_id"])["tasks"]
                      if t["status"] != "done"]
        out = self.tool("confirm_submission", {
            "deadline_id": b["deadline_id"], "submitted_at": T.to_iso(SUBMIT_A),
            "completed_task_ids": open_tasks,
            "evidence": {"source_id": "mail:demo-b-receipt", "quote": QUOTE_B}})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "E_CONFLICT")
        self.assertIn("공고번호", out["error"]["message"])
        self.assertNotIn("user_confirm", out)
        self.assertEqual([r for r in tenant.approvals.values()
                          if r["action"] == "confirm_submission"
                          and r["deadline_id"] == b["deadline_id"]], [])

    def test_matching_receipt_requires_web_approval(self):
        _opener, tenant, a = self._approved()
        open_tasks = [t["task_id"] for t in tenant.find_deadline(a["deadline_id"])["tasks"]
                      if t["status"] != "done"]
        out = self.tool("confirm_submission", {
            "deadline_id": a["deadline_id"], "submitted_at": T.to_iso(SUBMIT_A),
            "completed_task_ids": open_tasks,
            "evidence": {"source_id": "mail:demo-a-receipt", "quote": QUOTE_A}})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "E_APPROVAL_REQUIRED")
        self.assertEqual(out["validation"]["matched_count"], 4)
        self.assertEqual(out["approval_request"]["action"], "confirm_submission")
        # 웹 승인 전에는 CONFIRMED/USER_CONFIRMED로 바뀌지 않는다
        self.assertNotIn(tenant.find_deadline(a["deadline_id"])["status"],
                         ("CONFIRMED", "USER_CONFIRMED"))

    def test_web_approval_confirms_submission(self):
        opener, tenant, a = self._approved()
        open_tasks = [t["task_id"] for t in tenant.find_deadline(a["deadline_id"])["tasks"]
                      if t["status"] != "done"]
        out = self.tool("confirm_submission", {
            "deadline_id": a["deadline_id"], "submitted_at": T.to_iso(SUBMIT_A),
            "completed_task_ids": open_tasks,
            "evidence": {"source_id": "mail:demo-a-receipt", "quote": QUOTE_A}})
        req = out["approval_request"]
        status, page, _ = self.approve(opener, req["url"], req["request_id"],
                                       action="confirm_submission")
        self.assertEqual(status, 200)
        deadline = tenant.find_deadline(a["deadline_id"])
        self.assertEqual(deadline["status"], "CONFIRMED")
        self.assertTrue(deadline["on_time"])
        schedule = self.schedule()
        self.assertEqual(schedule["totals"]["receipt_summary"], "증거 기반 접수 1건 / 사용자 확인 0건")
        self.assertEqual([r for r in schedule["items"] if r["deadline_id"] == a["deadline_id"]], [])

    def test_no_identity_offers_user_confirm_and_records_separately(self):
        opener, tenant, a = self._approved()
        open_tasks = [t["task_id"] for t in tenant.find_deadline(a["deadline_id"])["tasks"]
                      if t["status"] != "done"]
        out = self.tool("confirm_submission", {
            "deadline_id": a["deadline_id"], "submitted_at": T.to_iso(T.to_ms(2026, 12, 9, 9, 15)),
            "completed_task_ids": open_tasks,
            "evidence": {"source_id": "mail:demo-a-receipt-noid", "quote": QUOTE_A_NOID}})
        self.assertFalse(out["ok"])
        self.assertTrue(out.get("user_confirm"), out)
        self.assertEqual(out["user_confirm"]["action"], "user_confirm_no_evidence")
        req = out["user_confirm"]
        status, _page, _ = self.approve(opener, req["url"], req["request_id"],
                                        action="user_confirm_no_evidence")
        self.assertEqual(status, 200)
        deadline = tenant.find_deadline(a["deadline_id"])
        self.assertEqual(deadline["status"], "USER_CONFIRMED")
        schedule = self.schedule()
        self.assertEqual(schedule["totals"]["receipt_summary"], "증거 기반 접수 0건 / 사용자 확인 1건")
        self.assertEqual(schedule["totals"]["user_confirmed_count"], 1)
        self.assertEqual([r for r in schedule["items"] if r["deadline_id"] == a["deadline_id"]], [])
        doc = tenant.store.load()
        plan = core.send_briefing_plan(doc, tenant.now_ms())
        ids = {d["deadline_id"] for d in plan["action"] + plan["general"]
               + plan["take_general"] + plan["normal"]}
        self.assertNotIn(a["deadline_id"], ids)

    def test_confirm_without_approval_cannot_change_status(self):
        _opener, tenant, a = self._approved()
        open_tasks = [t["task_id"] for t in tenant.find_deadline(a["deadline_id"])["tasks"]
                      if t["status"] != "done"]
        _ = self.tool("confirm_submission", {
            "deadline_id": a["deadline_id"], "submitted_at": T.to_iso(SUBMIT_A),
            "completed_task_ids": open_tasks,
            "evidence": {"source_id": "mail:demo-a-receipt", "quote": QUOTE_A}})
        self.assertNotEqual(tenant.find_deadline(a["deadline_id"])["status"], "CONFIRMED")


# =========================================================================== H. 노출 금지
class TestNoSecretsInToolResponses(DemoCase):
    def test_no_token_session_or_csrf_in_any_tool_response(self):
        tenant = self.mgr.create()
        self.assertTrue(self.tool("run_agent_cycle", {"demo": {"action": "link"}},
                                  code=tenant.code)["ok"])
        a = self.deadline_named(self.schedule(), "코드나무")
        responses = [
            self.tool("run_agent_cycle", {"demo": {"action": "status"}}),
            self.tool("collect_sources", {}),
            self.tool("compute_risk_and_schedule", {}),
            self.tool("execute_delegated_task", {"deadline_id": a["deadline_id"], "action": "run"}),
            self.tool("execute_delegated_task", {"deadline_id": a["deadline_id"], "action": "approve"}),
            self.tool("send_briefing", {"dry_run": True}),
            self.tool("confirm_submission", {"deadline_id": a["deadline_id"],
                                             "submitted_at": T.to_iso(SUBMIT_A),
                                             "evidence": {"source_id": "mail:demo-a-receipt",
                                                          "quote": QUOTE_A}}),
            self.tool("upsert_deadline", {"user_edit": {
                "deadline_id": a["deadline_id"],
                "tasks": [{"task_id": a["deadline_id"] + "#t1", "hours": 1.2}]}}),
            self.tool("fetch_mail_attachment", {"message_id": "demo-a-receipt"}),
            self.tool("search_drive_files", {"query": "x"}),
            self.tool("read_drive_file", {"file_id": "x"}),
        ]
        blob = json.dumps(responses, ensure_ascii=False)
        secrets_ = [tenant.session_token, tenant.approval_secret, tenant.admin_csrf]
        secrets_ += [r["csrf"] for r in tenant.approvals.values()]
        for value in secrets_:
            self.assertNotIn(value, blob)
        self.assertIsNone(TOKEN_RE.search(blob))
        self.assertNotIn("session_id", blob)

    def test_there_is_no_approval_tool_and_ten_tools_stay(self):
        self.assertEqual(len(tools.TOOL_NAMES), 10)
        self.assertNotIn("approve", [n.lower() for n in tools.TOOL_NAMES])
        self.assertEqual(list(tools.APPROVAL_TOOLS), [])
        for spec in tools.manifest():
            self.assertIn("link_code", spec["inputSchema"]["properties"])

    def test_mcp_approve_tool_call_is_rejected_with_web_pointer(self):
        tenant = self.mgr.create()
        self.tool("run_agent_cycle", {"demo": {"action": "link"}}, code=tenant.code)
        a = self.deadline_named(self.schedule(), "코드나무")
        self.tool("execute_delegated_task", {"deadline_id": a["deadline_id"], "action": "run"})
        out = self.tool("execute_delegated_task", {"deadline_id": a["deadline_id"], "action": "approve"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "E_APPROVAL_REQUIRED")
        self.assertIn("웹페이지", out["error"]["message"])


class TestMcpAndAgent(DemoCase):
    """MCP 경로 — Mcp-Session-Id로 대화를 묶고, 도구로는 승인을 만들 수 없다."""

    def test_mcp_session_binding_and_tool_list(self):
        tenant = self.mgr.create()
        opener, _ = self.opener()
        status, body, headers = self.rpc(opener, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                  "params": {}})
        self.assertEqual(status, 200)
        session = headers.get("Mcp-Session-Id")
        self.assertTrue(session)
        status, body, _ = self.rpc(opener, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in body["result"]["tools"]]
        self.assertEqual(len(names), 10)
        self.assertNotIn("approve", names)
        status, body, _ = self.rpc(opener, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                            "params": {"name": "run_agent_cycle",
                                                       "arguments": {"demo": {"action": "link"},
                                                                     "link_code": tenant.code}}},
                                  headers={"Mcp-Session-Id": session})
        linked = body["result"]["structuredContent"]
        self.assertTrue(linked["ok"], linked)
        status, body, _ = self.rpc(opener, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                            "params": {"name": "compute_risk_and_schedule",
                                                       "arguments": {}}},
                                  headers={"Mcp-Session-Id": session})
        schedule = body["result"]["structuredContent"]
        self.assertTrue(schedule["ok"], schedule)
        self.assertEqual(len(schedule["items"]), 4)

    def test_mcp_tools_call_without_code_is_fixed_error(self):
        opener, _ = self.opener()
        status, body, _ = self.rpc(opener, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "compute_risk_and_schedule",
                                                       "arguments": {}}})
        structured = body["result"]["structuredContent"]
        self.assertFalse(structured["ok"])
        self.assertEqual(structured["error"]["message"], demo.LINK_CODE_ERROR)

    def test_health_reports_demo_mode(self):
        opener, _ = self.opener()
        status, body, _ = self.request(opener, "/health")
        data = json.loads(body)
        self.assertTrue(data["demo_tenants"])
        self.assertEqual(data["demo_start"], "/demo")
        self.assertEqual(data["tools"], 10)

    def test_full_agent_cycle_creates_web_approval_requests(self):
        tenant = self.mgr.create()
        self.link(tenant)
        out = self.tool("run_agent_cycle", {"drafts": 2})
        self.assertTrue(out["ok"], out)
        requests = out.get("approval_requests") or []
        self.assertTrue(requests, out)
        for req in requests:
            self.assertEqual(req["action"], "draft_approval")
            self.assertIn("/approve/", req["url"])
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(tenant.session_token, blob)
        self.assertNotIn(tenant.approval_secret, blob)
        self.assertIsNone(TOKEN_RE.search(blob))
        page, _ = self.start_page(self.opener()[0])
        self.assertIn("승인 대기", page)


if __name__ == "__main__":
    unittest.main()
