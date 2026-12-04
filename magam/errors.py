"""마감지킴이 공통 오류 규약.

청사진 §4.0의 성공/실패 규약을 그대로 옮긴다.

    성공: {"ok": true, ...}
    실패: {"ok": false, "error": {"code": "E_...", "message": "한국어", "retryable": bool}}

코드가 판정하고, 모델은 문장에서 근거만 뽑는다는 경계를 지키기 위해
모든 실패는 예외 하나(MagamError)로 모아 도구 계층에서 JSON으로 바꾼다.
"""
from __future__ import annotations

# 청사진 §4.0 에러 코드 + §4.6에서 쓰는 E_NOT_FOUND
E_SOURCE_AUTH = "E_SOURCE_AUTH"
E_SOURCE_TIMEOUT = "E_SOURCE_TIMEOUT"
E_PARSE = "E_PARSE"
E_NO_EVIDENCE = "E_NO_EVIDENCE"
E_CONFLICT = "E_CONFLICT"
E_DUPLICATE = "E_DUPLICATE"
E_STORE = "E_STORE"
E_LIMIT = "E_LIMIT"
E_APPROVAL_REQUIRED = "E_APPROVAL_REQUIRED"
E_BLOCKED_INJECTION = "E_BLOCKED_INJECTION"
E_NO_SUBMIT_TIME = "E_NO_SUBMIT_TIME"
E_MATCH_FAILED = "E_MATCH_FAILED"
E_RUN_NOT_FOUND = "E_RUN_NOT_FOUND"
E_NOT_FOUND = "E_NOT_FOUND"
E_STATE = "E_STATE"          # 생명주기 전이 가드
E_INPUT = "E_INPUT"          # 입력 형식 오류(스키마 위반)
E_LLM = "E_LLM"              # 모델 호출·응답 형식 실패(폴백 가능)
E_NOT_CONNECTED = "E_NOT_CONNECTED"   # 실제 발송 어댑터 미연결 — 발송했다고 보고하지 않는다
E_UNSUPPORTED = "E_UNSUPPORTED"       # 본문 추출 미지원 형식(라이브러리 없음 포함)
# 데모 테넌트 연결 코드 누락·불일치 — 상태를 바꾸지 않고 고정 문구로만 돌려준다(v0.5).
E_LINK_CODE = "E_LINK_CODE"
# reset으로 세대(generation)가 바뀐 뒤 도착한 저장 — 이전 세대는 새 상태를 바꾸지 못한다(v0.5).
E_STALE_GENERATION = "E_STALE_GENERATION"

ERROR_CODES = (
    E_SOURCE_AUTH, E_SOURCE_TIMEOUT, E_PARSE, E_NO_EVIDENCE, E_CONFLICT,
    E_DUPLICATE, E_STORE, E_LIMIT, E_APPROVAL_REQUIRED, E_BLOCKED_INJECTION,
    E_NO_SUBMIT_TIME, E_MATCH_FAILED, E_RUN_NOT_FOUND, E_NOT_FOUND, E_STATE, E_INPUT, E_LLM,
    E_NOT_CONNECTED, E_UNSUPPORTED, E_LINK_CODE, E_STALE_GENERATION,
)

# 재시도해도 될 만한 오류(일시 장애)만 True. 판단 오류는 재시도하지 않는다.
_RETRYABLE = frozenset({E_SOURCE_TIMEOUT, E_STORE})


class MagamError(Exception):
    """도구 계약의 실패 응답 하나를 표현한다."""

    def __init__(self, code: str, message: str, retryable: bool | None = None, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = (_RETRYABLE and code in _RETRYABLE) if retryable is None else retryable
        self.extra = extra

    def to_dict(self) -> dict:
        body = {"code": self.code, "message": self.message, "retryable": self.retryable}
        if self.extra:
            body["detail"] = self.extra
        return {"ok": False, "error": body}


def as_error(exc: Exception) -> dict:
    """도구 계층에서 임의 예외를 실패 응답으로 바꾼다."""
    if isinstance(exc, MagamError):
        return exc.to_dict()
    return {
        "ok": False,
        "error": {"code": E_STORE, "message": f"예상하지 못한 오류: {exc}", "retryable": False},
    }
