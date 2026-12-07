# 마감지킴이 — 핵심 로직 · MCP 서버 · LLM 자율 루프 · 데모 승인 웹페이지 (v0.5 데모·승인 구현판)

청사진 `magam_v2/빌더_오픈_즉시구현_청사진_MVP_Freeze.md`의 MVP Freeze를 **플랫폼 비종속**으로 먼저 만들어 둔 것이다.
12/4 카카오 '비 마이 에이전트' 빌더가 열리면 이 서버를 MCP로 연결하거나, `core.py`를 그대로 이식한다.

- 날짜·점수·누적·병합·발송 판정·상태 전이는 **코드**가 한다.
- 모델은 문장에서 근거(Step 1 사실)와 계획(Step 2)만 뽑는다. 키가 없으면 규칙 폴백이 같은 계약으로 대신한다.
- 외부 발송·실제 제출·결제는 승인 없이 절대 일어나지 않는다. **발송 어댑터가 없으면 "보냈다"고 말하지 않는다.**

## v0.5 — 데모 테넌트 · 시작 페이지 승인함 · 승인 페이지 (기획안 v5 12/5~7 구현)

기획안 `magam_v2/마감지킴이_최종기획안_v5.md`의 "12/5~7 구현할 것"과 12/9 통과 기준(진행 조건 ①②)을 옮겼다.
**승인은 LLM 바깥의 웹페이지에서만** 이뤄지고, 도구 10개 중 승인 상태를 만드는 도구는 없다.

- **데모 테넌트** — `GET /demo`(=`/start`)가 로그인 없이 새 테넌트를 만들고,
  `HttpOnly; Secure; SameSite=Lax` 세션 쿠키를 발급하며 화면에 **6자 연결 코드**(0·O·1·l·I 제외)를 보여 준다.
  같은 탭을 새로 고치면 같은 테넌트(같은 코드)를 다시 보여 주고, `?new=1`로 새 데모를 만들 수 있다.
  테넌트마다 저장소·세대·승인 요청이 완전히 분리된다(심사위원 세션 2개 동시 진행).
- **연결 코드** — 모든 도구가 `link_code`를 받는다(또는 `run_agent_cycle.demo={action:"link"}`).
  MCP `Mcp-Session-Id`가 있으면 한 번 묶인 대화는 코드 없이 이어진다. 코드가 없거나 틀리면
  **상태를 바꾸지 않고** `"연결 코드를 다시 붙여 넣어 주세요"`(E_LINK_CODE)만 돌려준다.
  연결 코드는 테넌트를 이어 주기만 하므로 모델 문맥에 있어도 된다.
- **승인 경로 2가지**
  1. 기본 — 데모 시작 페이지의 **승인함**: 쿠키를 발급한 그 탭에서 대기 목록(15초 자동 갱신 + 새로고침 버튼),
     초안 전문·대상 건·행위·내용 해시를 확인하고 POST로 승인. `[데모 초기화]` 버튼도 이 페이지에 있다.
  2. 보조 — `GET /approve/<request_id>`: 쿠키가 있으면 같은 화면에서 승인(POST + CSRF).
     쿠키가 없으면 행위·대상·내용 해시 요약과 `"데모 시작 페이지에서 승인하세요"`만 보여 주고
     **승인 버튼·초안 본문·CSRF 토큰은 보내지 않는다**.
- **승인 POST 검증** — ① 세션 쿠키=테넌트(+브라우저 세션) ② CSRF 토큰 ③ 요청 유효성(만료·1회 사용·세대·초안 내용 버전·행위 종류).
  GET/조회만으로는 상태가 바뀌지 않는다.
- **세대(generation)** — `reset`마다 1 오른다. 이전 세대의 승인 요청은 거부되고,
  초기화 전에 시작해 늦게 끝난 초안 생성은 저장 단계에서 `E_STALE_GENERATION`으로 막혀 새 상태를 바꾸지 못한다.
- **버전 분리** — `plan_version`(작업시간·마감 시각 수정)과 `draft_version`(초안 내용·대상 변경)을 나눈다.
  계획만 고치면 승인된 초안은 유지되고, 초안 내용이 바뀌면 그때만 승인이 무효가 된다.
- **접수 판정** — 근거가 **어긋나면**(다른 공고ID·회차) `E_CONFLICT`로 완료 처리 불가.
  근거가 **없으면**(영수증에 공고ID·회차 없음) 승인함에서 `"사용자 확인 완료(근거 없음)"`(USER_CONFIRMED)로 처리할 수 있고,
  병목·브리핑에서 빠지며 `"증거 기반 접수 N건 / 사용자 확인 M건"`으로 나눠 집계한다.
- **추가 계약 테스트 52개**(`tests/test_v05_demo_approval.py`) — 당시 합계 **341 tests OK**.
  거절 7종(승인 없는 호출·다른 세션·내용 변경·만료·재사용·다른 행위 종류 재사용·같은 URL 다른 브라우저·MCP 자격 증명만),
  정상 경로(시작 페이지 승인함·승인 페이지 POST, GET 불변, 쿠키 없는 화면에 버튼/본문/토큰 없음),
  연결 코드 오류 문구, 도구 응답에 승인 토큰·세션 쿠키·CSRF 없음, 세대·격리·버전 분리를 고정했다.
  12/07에는 **하루 제출 2회 제한 시나리오**(1차 11:30 · 2차 21:00)를 데모 시드에 더하고
  `daily_limit`·`constraints` 계약 테스트 13개(`tests/test_v05_daily_limit_demo.py`)를 붙였다 — 합계 **354 tests OK**.

### 데모 서버 실행

```bash
MAGAM_DEMO_TENANTS=1 MAGAM_PUBLIC_BASE_URL=https://magam.example.com \
MAGAM_DEMO_COOKIE_SECURE=0 \
  python3 -m magam.server --host 127.0.0.1 --port 8787
# 브라우저: http://127.0.0.1:8787/demo   (연결 코드 + 승인함)
```

- `MAGAM_DEMO_COOKIE_SECURE=0`은 **로컬 HTTP 테스트 전용**이다. HTTPS 프록시 뒤에서는 지우면
  `X-Forwarded-Proto: https` 또는 기본값으로 `Secure` 쿠키가 붙는다.
- `MAGAM_PUBLIC_BASE_URL`을 주면 채팅에 돌려주는 승인 링크가 절대 주소가 된다(없으면 요청 Host로 만든다).
- 데모 기준 시각은 기본 2026-12-09 09:00 KST(합성 데이터). `MAGAM_DEMO_BASE_NOW`로 바꿀 수 있다.

#### 데모 시드 시나리오 (합성 데이터)

| 마감 | 시각 | 남은 부담 | 읽는 것 |
|---|---|---|---|
| 코드나무 콘텐츠 공모전 기획안 제출 (2026-3기) | 12/09 10:00 | 1.5h (가용 1h → **0.5h 부족**) | 위험 계산·초안·승인·접수 확인 |
| 한빛물공단 AI 챌린지 **1차 제출** (2026 예선) | 12/09 11:30 | 0.5h | **하루 2회 제한 중 1차** — 점검 후 제출 |
| 오픈테크 서류전형 지원 (2026-하반기) | 12/09 12:00 | 1.0h | 회신 메일 초안 |
| 한빛물공단 AI 챌린지 **2차 제출** (2026 예선) | 12/09 21:00 | 2.0h | **2차가 마지막 제출** — 1차 결과를 반영해 다시 제출 |

- **하루 제출 2회 제한 시나리오** — 같은 공지에서 나온 두 제출 창을 **별도 마감**으로 둔다.
  그래서 가용시간·누적 표가 11:30과 21:00을 따로 계산하고, `daily_limit`(하루 2회)과
  `constraints`(1차 11:30 · 2차 21:00 · 3회째 불가)가 일정 응답·에이전트 요약·브리핑 문구에 함께 나온다.
  제출 작업은 위임 불가(사람만)이고, 1차 결과를 받아야 2차 개선안을 만들 수 있어 시간을 나눠 배분해야 한다.
  합계 부담(약 5h)은 하루 가용(13h) 안이라 기존 시연 줄기(10:00 **0.5h 부족 → 승인 후 0h**)는 그대로다.
- 이 공지는 시드에서 이미 두 창으로 분석된 것으로 두어(`analysis_status=analyzed`, 재수집 제외),
  규칙 폴백이 같은 공지를 '제출 안내'라는 다른 마감으로 중복 생성하지 않게 한다.
- `daily_limit`·`constraints`는 19속성 밖의 판단 재료다(손실·복구·분류와 같은 자리).
  `upsert_deadline`에서 `facts.daily_limit`(1~10 정수)·`facts.constraints`(문장 3개·160자)를 검증해 저장한다.

이전 판(**v0.4.2, 사전 개발 종료판**)은 ChatGPT 4차 검증이 요청한 **최종 4가지 수정**을 반영했다.
- **A. 테스트 환경 독립성** — 실계정·실저장 모드의 필수 보안 설정(`MAGAM_MCP_TOKEN`·`MAGAM_APPROVAL_SECRET`)을
  Google/Notion 어댑터 초기화 **전에** 검사한다. `gog` 설치 여부와 무관하게 같은 설정 오류가 같은 코드로 나온다.
- **B. 단일 시간 모델** — 우선순위 점수의 `workable`을 `capacity_until`로 통합했다. 공휴일·일정 점유가
  준비 위험 점수에도 반영되어, 누적 표(`avail`)와 점수가 같은 가용시간을 쓴다.
- **C. 검토 시간·순절감** — 위임 예정 절감은 `hours − review/60`(순절감)이고, **실행 중(`running`)** 작업의
  검토 예정 시간도 사용자 부담에 포함한다. 위임 전·실행 중·승인 대기·승인 완료·반려 어느 단계에서도 이중 차감이 없다.
- **D. 접수 동일 건** — 성공 문장이 **하나뿐이어도** 대상 마감과 이어지는지 문장·문단·제목으로 확인한다.
  원문 전체에 식별 정보가 있다는 이유만으로 다른 서류의 접수 성공을 인정하지 않는다.
- 추가 회귀 테스트 19개(`tests/test_v042_contracts.py`) — 합계 **289 tests OK**, 데모 Playwright **45/45 PASS**.
도구 수는 그대로 **10개**다(새 제품 기능 없음 — MVP Freeze 유지).

이전 판(v0.4.1)은 ChatGPT 3차 검증이 요청한 **실계정 공개 전 최소 수정**을 반영했다.
- 접수 승인 범위에 완료 처리할 작업 목록(`completed_task_ids`)을 묶어, 승인 뒤 목록이 바뀌면 토큰이 통하지 않는다.
- 실계정·실저장 모드에서는 `MAGAM_APPROVAL_SECRET`과 접수 승인 강제를 **서버가 필수로 요구**한다.
- 인용은 문장 전체 일치만 인정(접두 일치는 '검증 불가'), 서버 수신 시각 없으면 확정 금지, 제출 시각 변경 금지,
  접수 성공 문장과 대상 마감의 동일 건 검사, 실운영 미래 제출 시각 차단.
- 추가 회귀 테스트 22개(`tests/test_v041_contracts.py` 20 + 실모드 회귀 2).

---

## 1. 파일 지도

```
magam_mcp/
├── magam/
│   ├── core.py            핵심 로직 — 가용시간·누적·점수·병합·upsert·상태전이·접수확인·브리핑·위임실행
│   │                      (접수 확인: 미완료 작업·수신시각·부정문·복수번호·사용자 승인 / 보안 감사 로그)
│   ├── collect.py         수집 정규화 — 발췌·PII 마스킹·content_hash·인젝션 판정
│   │                      (검증용 원문 사본 raw_text, collected/analyzed/failed 분석 상태)
│   ├── artifacts.py       저위험 초안 5종(review/budget/mail/checklist/generic) 고정 양식
│   │                      (고정 양식은 generation_mode=template·material_based=false로 명시)
│   ├── llm.py             LLM 계층 — OpenAI/Gemini/Anthropic HTTP, 결정론 폴백, 출력 정규화, 근거 반영 초안
│   │                      (원문에 없는 기관·회차·공고ID·날짜 미확정, 문장 전체 일치 인용 검증, 수치 대조)
│   ├── agent.py           AgentRunner — 수집→추출→계획→저장→위험/일정→근거 수집→동적 초안→승인 대기
│   │                      (holidays/busy 스냅샷을 settings에 남겨 개별 compute와 공유, MCP run용 자료 수집기)
│   ├── schema.py          생명주기 11상태 · 19속성 매핑 · 기본 소요시간 표 · 검토시간 범위 · meta 키
│   ├── timeutil.py        KST 고정 시간 유틸(공휴일 인식 영업일 포함)
│   ├── errors.py          E_* 코드(＋E_LLM·E_NOT_CONNECTED·E_UNSUPPORTED) · MagamError
│   ├── fixtures.py        §10.1 원문 7통 + Step1/Step2 정답 + §5.4 데모 시드 재현
│   ├── senders.py         발송 어댑터 계약 + NullSender(기본: 연결 없음 → 발송 성공 금지)
│   ├── tools.py           MCP 도구 10개 정의 + dispatch + 서버 측 사전 강제(precheck) + 트랜잭션 잠금
│   │                      (v0.5: 테넌트 라우팅·link_code·user_edit·demo 세션 연산·approval_requests)
│   ├── demo.py            데모 테넌트·세션 쿠키·연결 코드·세대·웹 승인 요청·시작/승인 페이지 HTML
│   │                      (승인 권한은 세션 쿠키+CSRF에만 — 승인 요청은 서버 메모리에만 둔다)
│   ├── server.py          표준 라이브러리 HTTP + MCP Streamable HTTP + POST /agent/run
│   │                      (GET /demo · /approve/<id> · POST /demo/approve·/demo/reset, 앱 단위 잠금)
│   └── adapters/
│       ├── base.py        Store 계약 · 문서 검증(구버전 저장소 호환) · transaction() · env 읽기
│       ├── store_json.py  로컬 JSON(원자 저장·트랜잭션 잠금·발송 저널) — 기본 백엔드
│       ├── store_notion.py Notion DB 2개 + 운영 상태 블록 (19속성 매핑)
│       │                   수집 원문·감사 로그는 **로컬 JSON 그림자(shadow)**에 보존
│       └── google_sources.py Gmail·첨부·캘린더·Drive 읽기(픽스처/gog), PDF·DOCX 발췌, 공휴일·점유 구간
│                          (Gmail 신뢰도는 발신자·헤더 기준으로 구분 — 무조건 verified 아님)
├── tests/test_core_e2e.py       §5.4 수치·단일 시간 모델·병합·접수·브리핑·수집·저장·MCP/HTTP (112)
├── tests/test_agent_llm_ext.py  공휴일/점유·PDF/DOCX·LLM·Agent 루프·실제 자료 반영 초안 (39)
├── tests/test_p0_p1_hardening.py P0·P1 결함별 재현·차단 회귀 1차 라운드 (64)
├── tests/test_p0_p1_residual.py  v0.4.0 잔여 결함 재현·차단 회귀 (33)
├── tests/test_v041_contracts.py  v0.4.1 실계정 공개 전 계약 회귀 (20)
├── tests/test_v042_contracts.py  v0.4.2 최종 4대 수정 회귀 — 환경 독립성·단일 시간 모델·순절감·접수 동일 건 (19)
├── tests/test_v05_demo_approval.py v0.5 데모 테넌트·연결 코드·웹 승인·세대·버전 분리·접수 판정 계약 (52)
├── tests/test_v05_daily_limit_demo.py 하루 제출 2회 제한 시나리오(1차 11:30·2차 21:00) 계약 (13)
├── scripts/smoke_http.sh        서버 기동 → /health·/mcp·도구 응답 확인
├── scripts/smoke_e2e_http.py    HTTP 경유 P0 루프 1바퀴(수집→저장→판단→초안→승인→접수확인)
├── scripts/user_approval.py     사용자 승인 UI용 토큰 발급(로컬 전용, MCP 도구 아님)
├── scripts/live_calendar_probe.py        실계정 캘린더 + 공휴일·점유 구간 실측 프로브
├── scripts/live_e2e_dryrun.py            실계정 읽기 전용 E2E 드라이런(요약만 저장)
├── scripts/live_e2e_dryrun.sample.json   위 드라이런의 완전 마스킹 결과
├── .env.example           환경변수(토큰·경로·LLM 키) — 실제 값 하드코딩 금지
└── README.md
```

## 2. 바로 실행

```bash
cd work/monetize/contests/magam_mcp
python3 -m unittest discover -s tests      # 354 tests OK
bash scripts/smoke_http.sh                 # 마지막 줄 SMOKE OK
python3 scripts/smoke_e2e_http.py          # 마지막 줄 E2E OK (HTTP 경유 P0 루프 1바퀴)
python3 scripts/live_calendar_probe.py     # 마지막 줄 LIVE CALENDAR PROBE OK(실계정, --readonly)
python3 scripts/live_e2e_dryrun.py         # 마지막 줄 LIVE E2E DRYRUN OK(실계정, --readonly)

# 서버 (기본: JSON 저장 + 픽스처 소스 = 로컬 테스트 모드)
python3 -m magam.server --host 127.0.0.1 --port 8787
curl -s localhost:8787/health

# 데모 테넌트 + 웹 승인을 켜고 실행 (v0.5)
MAGAM_DEMO_TENANTS=1 MAGAM_DEMO_COOKIE_SECURE=0 python3 -m magam.server --host 127.0.0.1 --port 8787
#  → 브라우저에서 http://127.0.0.1:8787/demo 열기
```

의존성 없음(표준 라이브러리만). PDF·DOCX 본문 추출은 있는 경우에만 `pypdf`/`pymupdf`/`python-docx`를 쓰고,
없으면 경로·해시만 돌려주며 이유를 `text_extract_error`로 알린다(조용히 빈 성공을 만들지 않는다).

### 설정 주의 (v0.4.2)

- **실계정·실저장 모드에는 `MAGAM_MCP_TOKEN`과 `MAGAM_APPROVAL_SECRET`이 모두 필수다.**
  `MAGAM_GOOGLE_SOURCE_MODE=gog` 또는 `MAGAM_STORE_BACKEND=notion`인데 둘 중 하나라도 비어 있으면
  서버가 **시작을 거부**한다(토큰 없음 `E_SOURCE_AUTH`, 승인 비밀키 없음 `E_APPROVAL_REQUIRED`, exit 2).
  이 검사는 **어댑터(gog·Notion) 초기화보다 먼저** 하므로, `gog`가 설치되지 않은 환경에서도
  실패 이유가 설치 오류에 가려지지 않는다(v0.4.2 — 환경 독립성).
- **접수 확인 승인 강제**: 실계정·실저장 모드에서는 `MAGAM_REQUIRE_CONFIRM_APPROVAL=0`을 줘도 서버가 무시하고
  접수 승인을 강제한다. 승인 토큰 범위에는 마감·제출 시각·근거 문장·인용 출처와 함께
  **정렬·정규화한 `completed_task_ids`**가 들어간다 — 승인 뒤 완료 처리할 작업 목록이 바뀌면 토큰 검증이 실패한다.
- **보안 시각**: 호출자가 보낸 `now`는 계산·데모용(`demo_now`)이다. 승인 토큰 만료·발송 한도·감사 로그에 더해
  **미래 제출 시각 판정**도 서버 실제 시각(`security_now`)을 쓴다. 헬스 응답의 `security_now`로 확인한다.
- **Notion 모드**: `MAGAM_NOTION_SHADOW_PATH`(기본 `MAGAM_STORE_PATH` 옆 `notion_shadow.json`)에
  수집 원문·감사 로그를 보존한다. 그림자가 없으면 메모리 보관이라 재시작 시 접수 근거 재검증이 불가하다.
- 구버전 저장소(JSON)를 열면 `consent.auto_run`이 `false`로 채워진다 — **초안 자동 실행을 다시 켜려면
  사용자가 동의를 기록**해야 한다(무단 자동 실행 금지).
- 승인 토큰은 `v2.{exp_ms}.{digest}` 형식이며 `deadline_id + run_id + action + artifact_hash + exp`에 묶인
  **1회용**이다. 접수 확인 토큰은 `deadline_id + 제출일시 + 근거 문장`에 묶인다.

## 3. 12/4 빌더 연결 방법

### 3-1. MCP 서버로 연결 (권장, 빌더가 MCP만 받을 때)

1. 서버를 띄우고 외부에서 닿는 주소를 만든다(리버스 프록시·Tailscale 등). 주소는 `.env`의 `MAGAM_PUBLIC_BASE_URL`에만 둔다.
2. 빌더의 MCP 등록 칸에 `https://<주소>/mcp` 를 넣는다(Streamable HTTP, JSON-RPC 2.0).
3. `MAGAM_MCP_TOKEN`을 설정하고 헤더에 `Authorization: Bearer <token>`을 넣는다(실모드에서는 필수).
4. 연결 확인: `initialize` → `tools/list`(10개) → `tools/call`.
   빌더가 SSE를 요구하면 `GET /mcp`는 405(JSON 전용)이므로, 그때는 3-2의 함수 등록으로 내려간다.

### 3-2. 함수(도구) 등록으로 연결 (빌더가 함수만 받을 때)

`GET /tools`가 돌려주는 `inputSchema`를 그대로 붙여넣고, 각 도구를 `POST /tools/<name>`에 매핑한다.
이름·설명·스키마는 `tools.py`가 단일 출처다(설명 문장을 줄이지 말 것 — 모델이 호출 시점을 판단하는 근거다).

### 3-3. 첫 90분 통주행 순서

```
collect_sources(now, mail_days=14, calendar_days=30)
  → Step 1 사실 JSON(모델 또는 규칙 폴백)
  → upsert_deadline({extraction, plan, source, change}) ×N   # plan = Step 2, change = extend|shorten|none
  → compute_risk_and_schedule(now)
  → execute_delegated_task(deadline_id, action="run")        # 자동 실행 ☑ 작업만, 클릭 불필요
  → (사용자 승인) execute_delegated_task(action="approve", approval=issue_approval(...))
  → confirm_submission(deadline_id, submitted_at, evidence,
                       completed_task_ids=[...], approval=issue_confirm_approval(...))
  → send_briefing(dry_run=false, channel="email")            # 사전 동의 + 발송 어댑터가 있을 때만
```

### 3-4. Agent 한 바퀴 (`AgentRunner` / `POST /agent/run` / MCP `run_agent_cycle`)

위 3-3의 앞부분(수집→추출→계획→저장→판단→초안)을 한 번에 돌린다. **발송·제출은 하지 않는다.**

```bash
curl -s -X POST localhost:8787/agent/run -H 'Content-Type: application/json' \
  -d '{"mail_days":7,"calendar_days":30,"max_items":10,"drafts":2}'
```

```python
from magam.agent import AgentRunner
from magam.adapters import GogGoogleSources, JsonStore
runner = AgentRunner(JsonStore("state/store.json"), GogGoogleSources())
report = runner.run_cycle(mail_days=7, calendar_days=30)     # 읽기·초안·승인 대기까지만
```

| 단계 | 호출 | 경계 |
|---|---|---|
| 1 수집 | `collect_sources` | 본문 대신 인용 1문장·발췌·해시만. 실패는 `failures`로 부분 보고 |
| 2 추출·계획 | `LLMClient.extract_facts` → `plan_tasks` | 실패·키 없음 → 규칙 폴백, `via: fallback_after_error` 기록 |
| 3 저장 | `upsert_deadline(extraction, plan, change)` | 출처·인용은 원문으로 되돌림. CONFIRMED 전환 금지 |
| 4 판단 | `compute_risk_and_schedule` | 공휴일·일정 점유 시간 반영, 누적 부족 → 개입·위임 선택 |
| 5 근거 수집 | `search_drive_files` → `read_drive_file`(PDF/DOCX) · `fetch_mail_attachment` | 읽기 전용, `downloads/` 밖 저장 금지 |
| 6 동적 초안 | `execute_delegated_task(run, builder=...)` | 자료의 핵심 문장이 본문에 들어감. 승인 대기로만 |
| 7 브리핑 | `compose_briefing` 미리보기 | **발송 안 함**(`dry_run:true`, `sent:false`) |

`run_cycle` 반환값: `steps.collect / time_inputs / extract_plan / evidence / drafts / approvals_pending /
briefing / draft_errors / llm`, `schedule`(점수·누적·time_model), `warnings`. `guards`는 항상
`{"sent":0,"submitted":0,"external_actions":0,"readonly":true,"dry_run":true}`다.
`steps.time_inputs.snapshot`(수집 시각·공휴일 수·점유 수)이 이후 개별 `compute_risk_and_schedule`의
`time_model.snapshot`과 같다(같은 holidays/busy 스냅샷 공유).
초안마다 `generation_mode`(llm·fallback·fallback_after_error·template), `insufficient_materials`,
`quote_verified`, `facts_verified`, `unverified_facts`, `verification`, `draft_status`가 함께 기록된다.

### 3-5. 승인 토큰 발급 주체와 사용자 승인 UI 연결 (v0.4.1)

**발급 주체는 사용자 승인 UI이고, 서버(모델·MCP 도구)는 발급하지 않는다.**
서버는 `MAGAM_APPROVAL_SECRET`으로 **검증만** 한다. 비밀키는 서버 환경변수와 사용자 승인 UI 프로세스에만 두고,
LLM 프롬프트·도구 입력/응답·로그·저장소에는 넣지 않는다(테스트 `TestSecretNeverLeavesServer`).

| 단계 | 하는 곳 | 하는 일 |
|---|---|---|
| 1 | MCP 도구 `collect_sources` | 접수 원문 수집(수신/수집 시각을 서버가 기록) |
| 2 | 사용자 승인 UI | `open_blocking_tasks` 목록을 보여 주고, 사용자가 직접 끝낸 작업을 체크 |
| 3 | 사용자 승인 UI | 체크한 목록 **그대로** `completed_task_ids`로 접수 확인 토큰 발급 |
| 4 | MCP 도구 `confirm_submission` | 토큰 범위(마감·제출 시각·근거 문장·출처·완료 목록)와 원문을 서버가 재검증 |

로컬에서 바로 쓰는 승인 UI 도구(저장소만 읽고 토큰을 출력하며, MCP 도구로는 등록되어 있지 않다):

```bash
# 1) 사용자가 직접 끝내야 하는 작업 ID 확인 (비제출 작업만)
python3 scripts/user_approval.py tasks --store state/store.json --deadline-id DL-...

# 2) 사용자가 화면에서 체크한 목록 그대로 접수 확인 토큰 발급
#    (MAGAM_APPROVAL_SECRET은 이 프로세스 환경에만 둔다)
python3 scripts/user_approval.py confirm --store state/store.json --deadline-id DL-... \
  --submitted-at 2026-12-09T17:40:00+09:00 --source-id mail:r1 \
  --quote "보완 서류를 정상 접수했습니다." \
  --completed-task-id 'DL-...-t1' --completed-task-id 'DL-...-t2' \
  > approval.json

# 3) 도구 호출에는 approval 객체만 넣는다(비밀키는 들어가지 않는다)
#    {"deadline_id": "DL-...", "submitted_at": "...", "evidence": {...},
#     "completed_task_ids": ["DL-...-t1", "DL-...-t2"], "approval": <approval.json의 approval>}
```

사용자 승인 UI가 별도 프로세스·대시보드라면 같은 발급 함수만 그 프로세스에서 호출하면 된다.

```python
from magam import core
approval = core.issue_confirm_approval(doc, deadline_id, submitted_at, evidence, secret,
                                      completed_task_ids=user_checked_task_ids)
```

핵심 계약:
- 토큰은 **1회용**이고 `deadline_id + 제출일시 + 인용 + 출처 + 완료 작업 목록`에 묶인다. 같은 목록을 순서만 바꿔 보내도 같은 범위(정렬)이고, 목록이 달라지면 거부된다.
- 비밀키는 도구 응답·매니페스트·감사 로그에 없다. 모델에는 토큰만 전달하고 비밀키는 전달하지 않는다.
- 서버가 토큰을 스스로 발급하는 경로는 없다(`issue_*`는 라이브러리 함수이며 MCP 도구가 아니다).

## 4. 도구 10개

| # | 이름 | 성격 | 비고 |
|---|---|---|---|
| 1 | `collect_sources` | 읽기 | 메일·캘린더·등록 링크. 본문 미저장(인용·마스킹 발췌·해시), 부분 실패 허용 |
| 2 | `fetch_mail_attachment` | 읽기 | 첨부 목록/내려받기. txt·pdf·docx는 발췌(≤4,000자·마스킹)까지 |
| 3 | `search_drive_files` | 읽기 | Drive 검색(메타데이터) |
| 4 | `read_drive_file` | 읽기 | Drive 본문 txt/md/csv/**pdf/docx** 추출 + 발췌·마스킹 |
| 5 | `upsert_deadline` | 저장 | **extraction(사실) + plan(계획) + change(연장·단축)** 병합·갱신. CONFIRMED 전환 금지. v0.5 `user_edit`(작업시간·마감 수정) |
| 6 | `compute_risk_and_schedule` | 읽기 | 점수·누적·구간 부족·위임 선택·브리핑 계획 (단일 시간 모델). v0.5 `approvals`(승인 상태 조회만) |
| 7 | `execute_delegated_task` | 실행 | run(초안)/approve/reject. **데모 테넌트에서 approve는 거부**되고 웹 승인함으로 안내된다 |
| 8 | `send_briefing` | 발송 | 기본 dry_run. 사전 동의 채널 + **실제 발송 어댑터**가 있어야만 `sent:true` |
| 9 | `confirm_submission` | 검증 | 서버가 **저장 원문**으로 재검증. 데모 테넌트에서는 검증 후 `approval_request`/`user_confirm`을 돌려주고 완료는 웹 승인 뒤에만 |
| 10 | `run_agent_cycle` | 실행 | Agent 한 바퀴(수집→…→승인 대기). v0.5 `demo{action:link·status·reset}` 세션 연산 |

청사진 §4의 6개 이름·스키마는 그대로 유지했다. 12/1 합의로 읽기 도구 3개를 더했고(7·8·9번 자리 이동),
v0.3.0에서 Agent 루프를 **10번째 도구로 등록**했다(기존 9개 하위 호환 — 이름·스키마 변경 없음).

### 4-1. v0.4.0·v0.4.1에서 추가된 입력(하위 호환)

| 도구 | 추가 입력 | 의미 |
|---|---|---|
| `confirm_submission` | `completed_task_ids[]` | 사용자가 **직접 끝낸 비제출 작업**의 task_id. 제출·접수 확인 작업은 검증된 근거로만 완료된다. **승인 토큰 범위에도 포함**된다(v0.4.1) |
| `confirm_submission` | `approval{token}` | 승인 비밀키가 설정된 실운영에서 필수인 사용자 승인 토큰 |
| `execute_delegated_task` | `evidence`(기본 false) | run 시 Drive·첨부 발췌까지 자료로 쓸지(읽기 전용, 외부 호출 발생) |
| `execute_delegated_task` | `include_attachments`(기본 true) | `evidence=true`일 때 메일 첨부 1건도 발췌할지 |

### 4-2. v0.5에서 추가된 입력·응답(도구 수 10개 유지)

| 도구 | 입력/응답 | 의미 |
|---|---|---|
| 전 도구 | `link_code` | 6자 연결 코드. 데모 모드에서 이 대화를 테넌트에 이어 준다(승인 권한 없음) |
| `run_agent_cycle` | `demo{action, link_code}` | `link`(연결)·`status`(테넌트·세대·대기 수)·`reset`(세대+1, 이전 승인 무효) |
| `upsert_deadline` | `user_edit{deadline_id, due?, tasks?}` | 사용자 계획 수정 — `plan_version`만 오르고 승인된 초안은 유지 |
| `execute_delegated_task`·`run_agent_cycle` | 응답 `approval_requests[]` | `{request_id, action, url, content_hash, draft_version, expires_at}` — **토큰·쿠키·CSRF 없음** |
| `confirm_submission` | 응답 `approval_request` / `user_confirm` | 근거 일치 → 접수 확정 승인 요청, 근거 없음 → 사용자 확인 완료 승인 요청 |
| `compute_risk_and_schedule` | 응답 `approvals[]`, `totals.receipt_summary` | 승인 상태(조회)와 "증거 기반 접수 N건 / 사용자 확인 M건" |

## 5. 이번 보완 내역

### 5-1. v0.4.0 — 잔여 P0 3건

| # | 결함(리뷰 지적) | 수정 | 확인 테스트 |
|---|---|---|---|
| P0-5 | 접수 확인이 아직 완전히 안전하지 않음 — ①미완료 **사용자** 작업 미검사 ②기존 제출 기록이 없으면 수신/제출 시각 비교 생략, 호출자 `received_at` 우선 ③'접수 관련 문자열' 포함만 검사해 부정문·실패 안내 오판 ④복수 공고·접수번호 모호성 미검사 ⑤사용자 승인 경계 없음 | ① `open_blocking_tasks`(비제출 미완료) 차단 — 제출·접수 확인 작업만 검증된 근거로 완료, 나머지는 `completed_task_ids`(사용자 확인) 필요 ② 수신 시각은 **서버가 기록한** `received_at`/`collected_at` 우선(호출자 값 무시·기록), 제출 기록이 없어도 실제 제출 시각과 비교 ③ 문장 단위 접수 신호 판정 — 완료 서술 + 부정/조건 표현 배제, '접수 확인 안내' 같은 약한 문구는 불인정 ④ 라벨(`공고번호:`·`접수번호:`)·토큰 양쪽에서 복수 번호 탐지 → `E_CONFLICT`(모호) ⑤ 승인 비밀키 설정 시 `confirm_submission`에 1회용 사용자 승인 토큰 필수 | `TestReceiptContractComplete`(12) |
| P0-6 | 호출자 `now`가 승인 만료·발송 한도에 그대로 쓰임 | `ToolContext.demo_now()`(계산·데모) / `security_now()`(서버 실제 시각) 분리. 승인 토큰 만료·발송 한도 날짜·감사 로그는 `security_now`, `meta.audit`에 보안 이벤트 기록(승인 사용·발송·접수 확인·실행) | `TestSecurityTimeSeparation`(3) |
| P0-7 | `ThreadingHTTPServer`에서 load→modify→save 경쟁 조건 | `Store.tx_lock` + `adapters.base.transaction()`으로 모든 도구 호출을 직렬화, 서버는 앱 단위 잠금(`App.tx_lock`)으로 감쌈. 승인 토큰 1회용·발송 중복·마감 덮어쓰기 차단. **발송 성공 뒤 저장 실패**는 `journal_send()`로 별도 파일에 남기고 `saved:false·resend_blocked:true`로 응답, 다음 `load()`가 저널을 반영해 재발송을 막는다(저널도 실패하면 `E_STORE` + `detail.sent=true`) | `TestTransactionSerialization`(4) |

### 5-2. v0.4.0 — 잔여 P1 4건

| # | 결함 | 수정 | 확인 테스트 |
|---|---|---|---|
| P1-10 | Agent와 개별 compute의 holidays/busy 입력 불일치 | `AgentRunner`가 settings를 **복사하지 않고 공유**, 수집한 스냅샷을 `settings["time_snapshot"]`에 남김. 서버도 같은 settings를 넘겨 `/tools/run_agent_cycle` 뒤 `/tools/compute_risk_and_schedule`이 같은 공휴일·점유를 쓴다 | `TestSharedTimeInputs` |
| P1-11 | MCP 개별 초안이 서버 LLM을 못 받고, Drive·첨부 범위 차이, 고정 양식이 자료 기반으로 오인 | `App`이 LLM 인스턴스를 만들어 `ctx.settings["llm"]`으로 공유 → MCP run도 모델 사용. `execute_delegated_task(evidence=true)`면 같은 수집기로 Drive·첨부 발췌 추가. 고정 양식은 `generation_mode=template`·`insufficient_materials=true`·`material_based=false`·본문 머리에 "고정 양식" 안내 | `TestDynamicDraftPath`(3) |
| P1-12 | 앞 16자 일치만으로 `quote_verified` 성공, 원문에 없는 기관·회차·공고ID·날짜 저장, 수치 미검증 | `normalize_extraction`이 원문(제목·발췌·인용)에 없는 기관·회차·공고ID·접수ID를 **버리고** `unverified_facts`로 보고(마감도 원문 표현이 뒷받침되지 않으면 unknown+확인 필요). `quote_verified`는 **문장 전체** 일치 기준, 모델이 쓴 본문을 기준으로 판정(자동 첨부로 채운 문장은 인정하지 않음). `facts_verified`·`unverified_facts`로 금액·날짜·비율을 자료와 대조하고 없으면 본문에 '확인 필요' 추가 | `TestEvidenceGuard`(6) |
| P1-13 | Notion 모드에서 sources 미보존 → `confirm_submission` 실패 | `NotionStore`가 수집 원문·감사 로그·발송 저널을 **로컬 JSON 그림자**(`MAGAM_NOTION_SHADOW_PATH`, 기본 `MAGAM_STORE_PATH` 옆 `notion_shadow.json`)에 보존. 그림자는 정본 보조이며 `capabilities()`가 저장 위치를 알린다. 그림자가 없으면 메모리 보관(재시작 시 소실)임을 명시 | `TestNotionSourcesPreserved`(2) |

### 5-3. v0.4.0~v0.4.2 — 데모 정합성 (`magam_v2/src22` → `magam_demo_v2_2.html`)

| 항목 | 수정 |
|---|---|
| 권장 착수(`recommendedStart`) | 일수 차감 → **가용시간 역산**(평일 09:00–22:00 창 × dailyHours/13h, 마감 시각에서 자름, 과거 시각 금지) — 백엔드 `TimeModel._latest_start_for`와 같은 알고리즘 |
| 혼합 발송 긴급 집계 | `urgentToday`가 `kind==='urgent'`만 세던 것을 `urgent===true`까지 포함(일반+긴급 혼합 발송 누락 방지) |
| 접수 확인 가드 | 실제 제출 일시·접수 성공 신호(부정문·조건부 제외)·승인 대기 아님·비제출 미완료 작업 없음 검사 후에만 CONFIRMED, 제출·접수 확인 작업은 근거와 함께 완료 |
| '누락 0건' 문구 | 검증되지 않은 표현 제거 → "위험 항목 전부 · 누락 여부 미검증" |
| 긴급 정책 문구 | "중복 차단·횟수 제한 제외" → "**횟수 제한 제외 · 같은 항목은 중복 발송 안 함**"(백엔드와 동일) |
| **v0.4.1** `scoreOf` 가용시간 | 남은 일수 × dailyHours → **`capacityUntil`(마감 시각에서 자름)로 통합** — 같은 화면에서 가용시간이 두 가지로 갈리던 문제 제거 |
| **v0.4.1** `needsUser` 누적 부족 | 개별 점수·오늘 마감뿐 아니라 **그 마감 시각까지 누적 부족(`deficitAfter > 0`)**이면 사용자 개입 대상 |
| **v0.4.2** `reviewHours` 실행 중 | 승인 대기뿐 아니라 **실행 중(running)** 작업의 검토 분도 사용자 부담(`needHours`)에 포함 — 백엔드 `core.review_hours`와 같은 계약 |
| **v0.4.1** 검토 시간 | 승인 대기 결과물 검토 분을 `needHours`에 포함, 위임 예정 `pendingSavedHours`에서도 검토 분을 빼 **순절감**으로 계산 |
| **v0.4.1** 규칙 점검 로그 | "(횟수 제한·중복 차단 제외)" → "(횟수 제한 제외 · 같은 항목은 중복 발송 안 함)" |
| **v0.4.1** 시나리오 5단계 | 접수 확인 전 미완료 작업을 **일괄 완료하지 않는다** — 남아 있으면 차단, 제출·접수 확인 작업만 근거로 닫는다 |
| **v0.4.1** 접수 전환 경로 | 상태 변경(`advanceItem`·`setStatus`)이 현재 시각을 제출 일시로 **자동 전달하지 않는다** — 제출 기록이 있을 때만 CONFIRMED |

Playwright 45개 테스트(기존 44 + v0.4.2 신규 1) 전부 통과. HTML은 **시뮬레이션**이며 실제 Agent와 같은 기능을
구현했다고 주장하지 않는다(화면 배너에 명시). 시간 모델은 v0.4.2에서 백엔드와 **같은 계약**으로 맞췄다:
가용시간은 양쪽 모두 `capacityUntil`/`capacity_until`(마감 시각에서 자름, 주말·공휴일 제외)이고,
검토 시간은 실행 중·승인 대기 모두 사용자 부담이며, 위임 예정 절감은 검토분을 뺀 순절감이다.
두 구현은 여전히 **별도 코드**다(백엔드는 공휴일·점유 구간 입력까지 반영, 데모는 주말만 반영).

### 5-4. v0.4.1 — 실계정 공개 전 최소 수정 (백엔드)

| # | 리뷰 지적 | 수정 | 확인 테스트 |
|---|---|---|---|
| C-1 | 승인 뒤 완료 처리할 작업 목록이 바뀌어도 토큰이 통과 | `confirm_scope`에 **정렬·정규화한 `completed_task_ids`**를 포함. `tools.precheck`도 같은 범위로 검증. 목록이 추가·삭제되면 `E_APPROVAL_REQUIRED` | `TestConfirmScopeBindsCompletedTasks`(5) |
| C-2 | 실계정 모드에서 승인 비밀키·접수 승인 강제가 선택 | 실계정·실저장 모드에서 `MAGAM_APPROVAL_SECRET` 없으면 **시작 거부**(`E_APPROVAL_REQUIRED`), `MAGAM_REQUIRE_CONFIRM_APPROVAL=0`도 무시하고 접수 승인 강제(`settings.real_mode`) | `TestRealModeRequiresApprovalSecret`(2), hardening 3 |
| C-3 | 발급 주체·비밀키 노출 경계 불명확 | README §3-5에 **발급 주체=사용자 승인 UI / 서버는 검증만** 명시, `scripts/user_approval.py`(tasks·confirm·approve) 추가. 도구 응답·매니페스트에 비밀키 없음을 테스트로 고정 | `TestSecretNeverLeavesServer`(1) |
| E-1 | `_quote_in_text`가 앞 120/60/30자만 같아도 통과 | 접두 예외 제거. `exact`만 검증됨, `partial`은 **검증 불가**로 분리해 `E_NO_EVIDENCE`(사유·일치 접두 길이 포함) | `TestQuoteMustMatchInFull`(3) |
| E-2 | 서버 수신 시각이 없으면 호출자 시각으로 확정 | 수집 기록에 `collected_at`를 남기고, `received_at`/`collected_at`이 모두 없으면 **확정 금지**(`E_NO_EVIDENCE`). 호출자 `received_at`은 참고·무시 기록만 | `TestServerReceiveTimeRequired`(2) |
| E-3 | 기존 제출 기록이 있어도 호출자가 제출 시각 변경 | `deadline.submitted_at_ms`와 다른 시각이면 `E_CONFLICT` — 처음 남은 제출 기록으로만 검증 | `TestSubmittedAtIsImmutable`(2) |
| E-4 | 원문 어딘가의 성공 문장으로 다른 건 접수 확정 | 성공 신호를 **인용문 안 문장**에서만 인정. 원문에 성공 문장이 여러 개면 인용문이 대상 마감의 식별 정보(기관·행위·대상·공고/접수번호)를 담아야 한다(`same_case`) | `TestSuccessSentenceSameCase`(3) |
| E-5 | 미래 제출 시각으로 정시 달성 조작 가능 | 실운영(`is_live_mode`: real_mode·데모 해제·승인 비밀키)에서 `submitted_at > security_now`면 `E_CONFLICT` | `TestFutureSubmittedAt`(2) |

### 5-5. v0.4.2 — 사전 개발 종료판 (최종 4대 수정)

| # | 지적 | 수정 | 확인 테스트 |
|---|---|---|---|
| A | `test_build_app_refuses_real_mode_without_secret`가 `gog` 미설치 환경에서 `E_SOURCE_AUTH`로 먼저 죽어 테스트가 환경에 의존 | `server.build_app`이 **보안 설정(토큰·승인 비밀키) 검사를 먼저** 하고, 통과한 뒤에만 저장소·수집 어댑터를 만든다. 테스트도 어댑터 생성이 호출되지 않음을 mock으로 고정 | `TestBuildAppChecksSecurityBeforeAdapters`(4) |
| B | 점수의 `workable`이 남은 일수 × daily_hours로 따로 추정 → 공휴일·일정 점유가 우선순위 점수에 미반영(같은 화면에서 가용시간이 두 가지) | `TimeModel.score`의 `workable = max(capacity_until(due), 0.5)`. 준비 위험도(ratio)가 누적 표와 같은 가용시간을 쓴다. **§5.4 시간 수치(17.7/11.0/6.7, 27.7/47.0)는 불변**이고, 점수 회귀(`test_max_score_components`=100점)도 불변이다 — 5시간 뒤 마감은 작업창 밖이라 가용 0 → `workable 0.5`로 예전과 같은 prep 25가 나온다. 달라지는 것은 공휴일·점유가 있는 마감의 prep이며, 그 경우 가용이 줄어 점수가 올라간다 | `TestScoreUsesCapacity`(4) |
| C | `pending_saved_hours`가 검토 시간을 빼지 않아 순절감 과대, `running` 작업의 검토 시간이 사용자 부담에서 빠짐 | `pending_saved_hours = Σ max(0, hours − review/60)`, `review_hours`/`need_hours`가 **running·awaiting_review**(사용자 소유 제외) 검토분을 포함. 위임 전→실행 중→승인 대기→승인 완료→반려 전환에서 이중 차감·과대 절감 없음을 회귀 | `TestReviewAndNetSaving`(6), 데모 `V18` |
| D | 성공 문장이 하나뿐이면 동일 건 검사를 건너뜀 — 원문 전체의 식별 정보 매칭만으로 다른 서류의 접수 성공을 인정 | `_success_case_link`가 성공 문장을 **문장 → 문단 → 제목** 순으로 대상과 연결한다. 문장이 다른 서류(예: 예산서)를 주어로 삼으면 차단, 어느 단계에서도 이어지지 않으면 `E_NO_EVIDENCE`(**확인 필요**) | `TestSingleSuccessSentenceSameCase`(6) |

**회귀 수치 변경(이유 포함):** `test_double_deduction_removed`의 기대값이 `pending 2.0 / after 0.0 / est_saved 3.5`에서
`pending 1.9 / after 0.1 / est_saved 3.37`로 바뀌었다. 위임을 시작해도 사용자는 결과물을 검토해야 하므로
절감은 `소요 − 검토 8분`이 맞고, `after`에 남는 0.1h가 바로 그 검토 시간이다(과대 절감 제거).
§5.4 수치(17.7/11.0/6.7, 27.7/47.0)는 위임 예정·Agent 작업이 없는 시드라 그대로 재현된다.

**데모 테스트 시각 의존 제거:** `V12`(권장 착수)는 하루 중 실행 시각에 따라 '지금부터 마감까지' 가용이
6h보다 작아지면(예: 16시 이후) 실패하던 잠재 flake였다. 기준을 `min(필요, 지금 가용)`으로 바꿔 시각과 무관하게 검증한다.

### 5-6. v0.3.0 — P0 4건 · P1 5건 (요약)

| # | 결함 | 수정 |
|---|---|---|
| P0-1 | 발송 어댑터가 없어도 `sent=true` | 어댑터 성공(`ok and sent`)일 때만 집계·서명. 없으면 `E_NOT_CONNECTED` |
| P0-2 | 동의 채널 무조건 허용, 자동 초안 무동의, 토큰 재사용 | 동의 채널만, `consent.auto_run`·`draft_kinds` 필수, 토큰 1회용·결과물 해시 바인딩, 검토시간 0~240 |
| P0-3 | 호출자 인용·공고ID 하나만 대조 | 서버 저장 `raw_text`로 재검증, 공고ID·접수번호 분리, 제출 전 안내문 재사용 차단 |
| P0-4 | 실모드 무인증 기동, 출처 신뢰도 무조건 신뢰 | gog/notion 모드 토큰 필수, 신뢰도는 수집 기록·override로만, Gmail 발신자별 구분 |
| P1-5 | 권장 착수가 공휴일·점유 무시 | 가용시간 역산, 누적 부족 기반 개입·위임 선택 |
| P1-6 | MCP run이 고정 양식만 | 저장 자료 기반 동적 초안, `run_agent_cycle` 도구 등록 |
| P1-7 | 소스별 상한 무력화, 분석 상태 미분리 | 슬라이스 제거, collected/analyzed/failed + 재처리(최대 3회) |
| P1-8 | 연장·단축이 Agent 경로와 미연결 | `change{kind,reason}` 계약, upsert 전달, 이력 기록 |
| P1-9 | Gemini 초안까지 JSON 모드, 생성 방식 미기록 | JSON/텍스트 모드 분리, `generation_mode`·`insufficient_materials`·`quote_verified`, `no_deadline` 계약 |

## 6. 저장 스키마

- 업무 속성 **19개**만 저장한다(Deadlines 10 + Tasks 9). `schema.DEADLINE_ATTRS`·`TASK_ATTRS`가 단일 출처.
- 점수·가용시간·구간부족·권장착수일은 **저장하지 않는다**(매번 계산).
- 발송 한도·병합키·이력·실행 상태·승인 사용 기록·**감사 로그**·**발송 저널**은 내부 메타(`doc["meta"]`)에만 둔다.
- `loss`·`recoverable`·`category`·`notice_id`·`receipt_id`처럼 19속성에 없는 판단 재료는 `meta.merge`에 보존해
  백엔드를 바꿔도 점수·검증이 같게 나온다.
- 수집 원문(`doc["sources"]`)에는 인용·마스킹 발췌(`raw_text`, ≤1,500자)·해시·신뢰도·수집 시각·분석 상태만 둔다.
  `raw_text`는 **접수 근거 재검증**에만 쓰고 화면·보고에 다시 싣지 않는다.
- `meta.audit`(최근 200건)에는 승인 사용·발송·접수 확인·실행 이벤트를 **서버 실제 시각**으로 남긴다.
- 백엔드: `MAGAM_STORE_BACKEND=json | notion`. Sheets로 가려면 `store_json.export_rows()`(10/9 컬럼)를 그대로 쓰면 된다.
  - `json`: 단일 파일(원자 저장) + `.journal.jsonl`(발송 후 저장 실패 복구).
  - `notion`: 19속성은 Notion DB, 수집 원문·감사 로그·저널은 로컬 shadow JSON(정본 보조).

## 7. 시간·계산 규약

- KST 고정(`+09:00`). 하루 작업 창 09:00–22:00(13h)을 `daily_hours`로 비례 환산.
- `capacity_until`: 마감 **시각**에서 자르고, 마감 이후·주말은 0. `holidays`가 주어지면 공휴일도 0.
- `busy_intervals`가 주어지면 작업창 안에서 겹치는 시간만큼만 뺀다(창 밖 일정·겹친 구간은 병합 후 계산).
- `recommended_start`: 남은 부담을 **공휴일·점유를 뺀 가용시간으로 역산**해 가장 늦은 착수 시각을 구한다.
  가용이 이미 부족하면 `now`(지금 착수)를 돌려주고 과거 시각을 돌려주지 않는다.
- `cumulative_plan`: 개별 마감 시각 단위 누적. `deficit = max(0, 누적need − 누적avail)`,
  `deficit_after = max(0, 누적need − 위임예정 순절감 − 누적avail)`. 캐시 키는 마감ID·시각·부담의 **내용**이다.
- `needs_user`: 오늘 마감·확인필요·충돌·고위험(60점 이상)·착수시각 도래·**누적 부족** 중 하나면 참.
- 점수 100점 = 임박 30 + 손실 30 + 준비 25 + 복구 15. 등급 80/60.
- **준비 위험도도 가용시간이다(v0.4.2)**: `workable = max(capacity_until(due), 0.5)` — 공휴일·점유가 점수에 반영된다.
- 순절감 용어는 **승인 기준 추정 순절감**(Σ소요 − 검토분/60). 위임 **예정**의 절감도 `hours − 검토분/60`이다(v0.4.2).
- 검토 시간은 **실행 중·승인 대기** 작업 모두 사용자 부담이다(v0.4.2). 실행이 시작돼도 사용자의 시간은 줄지 않는다.
- **시각 분리(v0.4.0)**: 계산은 호출자 `now`(데모·테스트), 보안 판정(승인 만료·발송 한도·감사 로그)은
  `security_now`. 발송 계획의 `quota.day`가 실제 날짜 키다.
- 기본값(공휴일·점유 없음)에서 §5.4 수치(17.7/11.0/6.7, 27.7/47.0)는 그대로 재현된다(회귀 테스트).

### 7-1. 접수 확인 계약 (v0.4.2)

- **인용**: 서버 저장 원문과 **문장 전체 일치**만 인정한다. 앞부분만 같은 인용은 `quote_status=partial`로
  돌려주고 `E_NO_EVIDENCE`(검증 불가)로 막는다 — 마스킹·변형·잘림을 성공으로 읽지 않는다.
- **수신 시각**: 수집 때 서버가 `received_at`·`collected_at`를 남긴다. 둘 다 없으면 호출자 시각만으로 확정하지 않는다.
- **제출 시각**: `deadline.submitted_at_ms`는 한 번 쓰이면 불변이다. 다른 시각으로는 접수 확인이 안 된다.
  실운영에서는 그 시각이 서버 현재 시각(`security_now`)보다 미래면 막는다.
- **동일 건(v0.4.2)**: 성공 문장이 **하나뿐이어도** 대상 마감과 이어지는지 문장 → 문단 → 제목 순으로 확인한다.
  문장이 다른 서류를 주어로 삼으면(예: 원문에 '예산서는 …') 원문 전체의 기관·행위 매칭이 맞아도 인정하지 않고,
  어느 단계에서도 이어지지 않으면 `E_NO_EVIDENCE`(**확인 필요**)로 막는다. 원문에 성공 문장이 여러 개면
  인용문이 대상 마감의 식별 정보를 담아야 한다(`same_case:false` → `E_CONFLICT`).
- **승인 범위**: `deadline + submitted_at 제공값 + source_id + quote + 정렬한 completed_task_ids`.
  목록 순서만 바뀌면 같은 범위이고, 추가·삭제가 있으면 토큰이 맞지 않아 거부된다.

## 8. 검증 상태 (12/2 기준, v0.4.2 사전 개발 종료판)

| 구분 | 내용 |
|---|---|
| **연동 완료(실측)** | ① `gog` 실계정 읽기 — Gmail 메시지 검색(본문 포함) 파싱, 첨부 목록 조회. 본문·파일 내용은 저장·출력하지 않음. ② Google Calendar(primary) `--readonly` 조회 → `parse_calendar` → `upsert_deadline` → `compute_risk_and_schedule`(`scripts/live_calendar_probe.py`, **LIVE CALENDAR PROBE OK**). ③ **공휴일 캘린더 실측** — `ko.south_korea#holiday@group.v.calendar.google.com`에서 6개월 공휴일 6건 추출, 기념일 2건 제외. ④ **일정 점유 구간 실측** — primary 일정 start~end를 `busy_intervals`로 추출. ⑤ **실계정 E2E 드라이런**(`scripts/live_e2e_dryrun.py` → **LIVE E2E DRYRUN OK**): 최근 3일 Gmail + Calendar + 공휴일 + Drive 검색 1회로 Agent 한 바퀴. **원문은 읽었으나 마감 문장이 없어 6건을 건너뛰었고**(`skipped_no_quote`), 오늘은 마감 후보 0건 → 초안 0건. 읽기·마스킹·읽기전용·정리(임시 store·다운로드 폴더 삭제)는 실측. ⑥ **발송 게이트 실측**: 어댑터가 없어 `send_briefing(dry_run=false)`가 `E_NOT_CONNECTED`로 막혔고 발송 횟수·서명은 0으로 남았다(오늘 마감 합성 항목을 메모리에만 넣어 게이트를 결정적으로 실측 · `steps.gates.gate_probe`) |
| **구현 완료(로컬 단위·E2E)** | **289 tests OK** — 기존 270(v0.4.1) + 신규 19(v0.4.2: 환경 독립성 4·단일 시간 모델 4·순절감·전환 5·접수 동일 건 6) |
| **HTTP 스모크** | `smoke_http.sh` SMOKE OK · `smoke_e2e_http.py` E2E OK(승인 토큰 경유 접수 확인·`user_approval_verified=true`) |
| **데모** | `magam_v2/src22/test_demo.py` Playwright **45/45 PASS**(v2.2 시뮬레이션 + v0.4.0 4건 + v0.4.1 4건 + v0.4.2 1건) |
| **시뮬레이션** | `mode=demo` 브리핑 문구, 고정 양식 초안 5종(`generation_mode=template`) — 실제 모델 호출·실제 메일 발송 아님 |
| **미검증** | ① 실제 LLM 제공자 호출(API 키 없음 → 폴백만 실측, HTTP 경로·JSON/텍스트 모드 분리는 가짜 transport로 검증) ② Notion 실제 워크스페이스(토큰 없음 → 가짜 클라이언트로 매핑·왕복·그림자만 검증) ③ **실데이터 근거 수집** — 드라이런의 실계정 메일은 마감 문장이 없어 Drive **본문** 내려받기·PDF 발췌까지 가지 못했다(발췌 경로는 생성 PDF·DOCX·가짜 러너로 검증) ④ Gmail 첨부 **본문 추출** 실계정 경로(목록·내려받기는 실측, 텍스트 발췌는 가짜 러너로 검증) ⑤ **실제 발송 어댑터(카카오·메일)** — `E_NOT_CONNECTED` 차단 경로만 실측, 실제 전송은 미검증 ⑥ 스캔 이미지 PDF(텍스트 0) ⑦ 실제 빌더에서의 MCP 등록 ⑧ 사용자 승인 UI(대시보드 버튼)와의 실제 연결 — 로컬 CLI/라이브러리 함수로만 검증 |

## 9. 개인정보·보안

- 메일 본문 전체를 저장·출력하지 않는다. 인용 1문장(≤200자)·해시·마스킹 발췌(≤1,500자)만.
  저장한 발췌(`raw_text`)는 **접수 근거 재검증**에만 쓰고 화면·보고에 다시 싣지 않는다(Notion 모드에서도
  로컬 shadow JSON에만 보관, Notion 19속성에는 넣지 않는다).
- 이메일·전화·계좌는 저장 전에 마스킹한다(`supp***@example.org`, `010-****-5678`).
- 첨부·드라이브 파일은 `MAGAM_DOWNLOAD_DIR`(기본 `downloads/`) 안에만 저장하고, `..`·워크스페이스 밖 경로·실행 파일 확장자를 거부한다.
- Agent 보고·드라이런 요약에는 **마감명·파일명을 마스킹**해 넣는다(`예…(len=19)`). 파일 본문은 길이·추출기·해시만.
- `live_e2e_dryrun.py`는 임시 store와 `downloads/magam_live`를 끝나면 지우고, 그 결과를 `cleanup`에 남긴다.
- 토큰·DB ID·LLM 키는 `.env`만. 코드·테스트·문서·샘플 JSON에 실제 값이 없다.
- `MAGAM_APPROVAL_SECRET`이 없으면 approve·발송은 `E_APPROVAL_REQUIRED`로 거부한다(추정 승인 금지).
  **접수 확인도** 실운영에서는 1회용 사용자 승인 토큰이 필요하고, 승인 범위에 완료 작업 목록이 묶인다.
- **실계정·실저장 모드는 승인 비밀키 없이 뜨지 않는다**(`E_APPROVAL_REQUIRED`). 승인 토큰은 사용자 승인 UI만
  발급하고 서버·모델은 검증만 한다. 비밀키는 도구 응답·매니페스트·감사 로그에 넣지 않는다(테스트로 고정).
- **발송은 어댑터가 연결된 경우에만** 일어난다. 연결되지 않은 서버는 `sent:true`를 만들 수 없다.
- Agent는 `send_briefing(dry_run=false)`·`confirm_submission`을 호출하지 않는다(코드 경로에 없음 + 테스트로 확인).
- 실계정·실저장 모드는 `MAGAM_MCP_TOKEN` 없이 시작하지 않는다. 요청 본문·메일 내용은 로그로 남기지 않는다.
- 보안 판정은 서버 실제 시각(`security_now`)으로만 한다 — 호출자가 `now`를 조작해 만료 토큰·발송 한도를 우회할 수 없다.
- `meta.audit`는 마감ID·도구·결과 코드 수준만 남기고 메일 본문·인용은 남기지 않는다.

## 10. 알려진 한계 (12/4 이후)

- 기본 실행은 모델 없이 **규칙 폴백**이다. 폴백은 제목 문구 차이를 병합하지 못해 같은 마감이 두 건으로 잡힐 수
  있다(예: 메일 "…접수" vs 캘린더 "…제출"). 그래서 폴백에서는 연장·단축 알림이 새 마감으로 잡힐 수 있다 —
  LLM을 붙이면 같은 병합키가 나와 `change`가 기존 마감에 적용된다(테스트 `TestChangeThroughAgent`는 모델 대역으로 검증).
- 외부 메일은 기본 `unverified`다. 기관 공식 도메인을 자동 판별하지 않으므로, 메일로 마감을 *변경*하려면
  `settings.trust_overrides`에 그 출처를 지정하거나 헤더 인증(DKIM/DMARC)이 있어야 한다.
- 웹 수집은 링크 본문을 받아오는 크롤러가 아니라 "등록/붙여넣기 원문"까지만 지원한다(§9.4 D1).
- HWP·구형 DOC·XLSX·PPTX는 본문 추출 미지원(경로·해시만). 스캔 이미지 PDF는 OCR이 없어 텍스트가 비면 `E_NO_EVIDENCE`로 알린다.
- 공휴일은 **대한민국 공휴일 캘린더** 기준이다(`MAGAM_HOLIDAY_CALENDAR`로 교체 가능). 사용자 회사 휴무·임시휴무는 캘린더에 있으면 `busy`/등록 일정으로만 반영된다.
- `parse_calendar`는 일정의 **시작 시각만** 넘긴다(`end`·`location`·`attendees`·`status` 미보관). 점유 시간이 필요하면 `busy_intervals()`를 쓴다.
- MCP 개별 `execute_delegated_task(run)`은 기본적으로 **저장된 발췌만** 자료로 쓴다. Drive·첨부까지 쓰려면
  `evidence=true`(읽기 전용 외부 호출 발생)로 호출해야 한다. 두 경로 모두 서버 LLM 인스턴스를 쓴다.
- 고정 양식(template)과 자료 기반 초안은 `generation_mode`·`material_based`로 구분된다. template에는 자료가 반영되지 않는다.
- 접수 근거 검증은 **저장된 발췌(≤1,500자)** 범위 안에서만 가능하다. 접수 메일 본문이 길어 발췌 밖에 있는 인용은 인정되지 않는다.
- 인용은 **문장 전체 일치**만 인정하므로, 마스킹된 이메일·전화가 인용에 섮여 있으면 원문과 달라져 차단된다(검증 불가).
  그때는 마스킹되지 않는 문장을 인용하거나 `completed_task_ids`·수동 확인으로 처리한다.
- 접수 성공 신호는 **인용문 안의 완료 문장**에서만 인정한다. 성공 문장이 하나뿐이어도 **문장·문단·제목** 중
  어느 단계에서도 대상과 이어지지 않으면(예: 제목에도 본문에도 대상 서류 이름이 없음) '확인 필요'로 막는다(v0.4.2).
  반대로 제목만 대상 서류를 밝히고 본문 성공 문장이 그 서류 이름을 말하지 않는 메일은 '제목 단계'에서 인정된다
  — 본문이 다른 서류를 주어로 삼으면 차단되지만, 주어·제목 어느 쪽에도 이름이 없는 경우까지 가려내려면
  사용자가 `completed_task_ids`·수동 확인으로 끝내는 편이 안전하다.
- 같은 건 판정은 **문장의 주어 명사**를 본다. 대상 서류의 하위 문서(예: 마감 '사업계획서'에 대한 '예산 산출 근거')만
  접수 확인된 메일은 '다른 서류'로 보아 차단될 수 있다. 그때는 상위 서류명이 들어간 문장을 인용하거나
  사용자 확인(`completed_task_ids`)으로 처리한다.
- 접수 성공 신호는 완료 서술(`접수되었습니다`·`정상 접수`·`제출 완료` 등)이 있는 문장만 인정한다. 표현이 다른
  기관 양식은 `receipt_weak`/`receipt_negative` 사유와 함께 차단되므로, 그때는 `completed_task_ids`·수동 확인으로 처리한다.
- Notion 모드는 19속성 + meta 블록만 저장하므로 수집 원문은 **로컬 shadow JSON**이 정본 보조다. shadow가 없는
  구성(메모리 보관)에서는 재시작 후 `confirm_submission`이 `E_NO_EVIDENCE`로 막힌다 — `capabilities()`로 확인한다.
- 트랜잭션 잠금은 **단일 서버 프로세스** 기준이다. 여러 인스턴스를 띄워 같은 저장 파일을 쓰면 프로세스 간 잠금이 없다.
- 발송 후 저장 실패를 막는 **발송 저널은 JSON 백엔드 전용**이다. Notion 백엔드에서 저장이 실패하면 재발송 차단 기록을
  남길 수 없으므로 `E_STORE`(`detail.sent=true`, 재발송 금지 안내)로 명시한다.
- 발송 후 저장 실패는 저널로 막지만, 저널 파일까지 쓸 수 없는 디스크 장애에서는 `E_STORE`(`sent:true`)로 올린다.
- `/agent/run`·`run_agent_cycle`은 요청마다 Agent를 새로 만든다(세션·캐시 없음). 실계정 gog 호출이 느리면 요청이 길어진다.
- 검토 시간 상한은 240분이다. 그보다 긴 검토가 필요하면 작업을 나누는 쪽이 맞다(한 작업이 마감을 독점하지 않게).
