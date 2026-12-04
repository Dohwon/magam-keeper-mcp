"""발송 어댑터 계약 — 브리핑을 **실제로** 보내는 유일한 지점.

이 저장소는 발송 어댑터를 기본으로 연결하지 않는다. 어댑터가 없으면 `core.send_briefing`은
`sent=true`를 만들지 않고 `E_NOT_CONNECTED`로 실패한다(허위 성공 금지).

어댑터 계약
    class MySender:
        name = "kakao"                        # 보고에 쓰는 이름
        def send(self, *, channel: str, text: str, now: int) -> dict:
            # 실제 전송을 마친 뒤에만 sent=True를 돌려준다.
            return {"ok": True, "sent": True, "message_id": "<provider id>"}
        # 실패는 {"ok": False, "sent": False, "code": "...", "message": "..."} 또는 예외.

`core._deliver`는 `ok and sent`가 모두 참일 때만 발송 횟수·중복 서명을 기록한다.
따라서 어댑터가 "보낸 척"하지 않으면 집계도 남지 않는다.
"""
from __future__ import annotations

from .errors import E_NOT_CONNECTED, MagamError


class NullSender:
    """기본값 — 아무것도 보내지 않고, 보냈다고도 하지 않는다."""

    name = "null"

    def send(self, *, channel: str, text: str, now: int) -> dict:
        raise MagamError(
            E_NOT_CONNECTED,
            "발송 어댑터가 연결되지 않았습니다(sent=false). "
            "카카오·메일 발송 어댑터를 연결한 뒤 호출해 주세요.",
            detail={"sent": False, "dry_run": False, "channel": channel})

    def __repr__(self) -> str:      # pragma: no cover - 표시용
        return "<NullSender: 연결되지 않음>"
