"""마감지킴이 — 플랫폼 비종속 핵심 로직 + MCP 서버 (v0.5 데모·승인 구현판).

  core      날짜·점수·누적·병합·상태 전이·접수 판정·발송 한도 (순수 함수)
  collect   수집 정규화(발췌·마스킹·해시·인젝션 판정)
  store     JSON / Notion / (Sheets 확장 지점)
  sources   Gmail·캘린더 수집(픽스처 / gog), PDF·DOCX 발췌, 공휴일·점유 구간
  llm       모델 호출(OpenAI/Gemini/Anthropic) + 규칙 폴백
  agent     수집→추출→계획→저장→판단→근거 수집→동적 초안→승인 대기
  demo      데모 테넌트·세션 쿠키·연결 코드·세대·웹 승인 요청·승인함/승인 페이지
  tools     MCP 10개 도구 정의(9개 + run_agent_cycle) + 테넌트 라우팅
  senders   발송 어댑터 계약(기본 NullSender — 어댑터 없으면 발송 성공을 만들지 않는다)
  server    표준 라이브러리 HTTP + MCP Streamable HTTP + /demo·/approve 웹페이지
"""

# 0.5.1 — 데모 시드에 하루 제출 2회 제한 시나리오(1차 11:30 · 2차 21:00)와
#         daily_limit·constraints 표시 추가(동작·도구 수는 그대로).
__version__ = "0.5.1"
__all__ = ["__version__"]
