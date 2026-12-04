"""MCP 도구 정의와 디스패치 (청사진 §4 + 12/1 합의 수정).

도구 10개
  읽기       collect_sources · fetch_mail_attachment · search_drive_files · read_drive_file
             compute_risk_and_schedule
  저장/판단  upsert_deadline(extraction + plan)
  실행/검증  execute_delegated_task · send_briefing · confirm_submission
  Agent      run_agent_cycle (수집→추출→계획→초안→승인 대기 한 바퀴; 발송·제출 없음)

권한 경계(서버 코드에서 강제)
  - 읽기 도구는 외부 상태를 바꾸지 않는다. 첨부·드라이브 파일은 `downloads/`에만 저장한다.
  - upsert_deadline은 출처가 official·verified가 아닌 연장·단축을 반영하지 않는다(코드 1차 차단).
    출처 신뢰도는 호출자 주장이 아니라 서버가 수집한 기록으로 정한다.
  - execute_delegated_task(approve)·send_briefing(dry_run=false)은 마감·실행·결과물에 묶인
    1회용 승인 토큰과 사전 동의 없이 거부한다. 발송 어댑터가 없으면 E_NOT_CONNECTED다.
  - confirm_submission은 호출자가 준 인용·match를 쓰지 않고 서버 저장 원문으로 재검증한다.
  - 보안 시각 분리(P0-2): 호출자 `now`는 계산·데모용(`demo_now`)이고, 승인 토큰 만료·발송 한도·
    감사 로그는 `security_now`(서버 실제 시각)를 쓴다.
  - 상태 변경 트랜잭션(P0-3): 모든 도구 호출은 `ctx.tx()`(저장소 잠금) 안에서 load→modify→save한다.
"""
from __future__ import annotations

from . import collect as collect_mod
from . import core, schema
from . import timeutil as T
from .adapters.base import transaction
from .errors import (E_APPROVAL_REQUIRED, E_INPUT, E_LINK_CODE, E_NOT_CONNECTED, E_STALE_GENERATION,
                     E_STORE, MagamError, as_error)

# 연결 코드가 없거나 틀릴 때 돌려주는 **고정** 문구 — 상태를 바꾸지 않는다(v0.5).
LINK_CODE_ERROR = "연결 코드를 다시 붙여 넣어 주세요"

TOOL_SPECS = [
    {
        "name": "collect_sources",
        "description": (
            "마감 후보를 찾기 위해 메일·캘린더·등록 링크에서 최근 원문을 수집한다(읽기 전용). "
            "본문 전체를 저장하지 않고 인용 1문장(≤200자)과 content_hash만 남긴다. "
            "지시문(인젝션) 판정은 코드가 하며, 실패한 소스는 failures로만 보고하고 나머지는 유지한다."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "now": {"type": "string", "description": "판단 시각(ISO 8601 +09:00). 생략하면 서버 시각"},
                "mail_days": {"type": "integer", "default": 14, "minimum": 1, "maximum": 90},
                "calendar_days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 180},
                "max_items": {"type": "integer", "default": 40, "minimum": 1, "maximum": 40},
                "links": {
                    "type": "array", "maxItems": 10,
                    "description": "사용자가 등록한 링크/붙여넣기 원문(본문 또는 인용 포함)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "subject": {"type": "string"},
                            "body": {"type": "string"},
                            "quote": {"type": "string"},
                            "trust_level": {"type": "string", "enum": ["official", "verified", "unverified"]},
                        },
                        "required": ["url"],
                    },
                },
            },
        },
    },
    {
        "name": "fetch_mail_attachment",
        "description": (
            "메일 한 통의 첨부 목록을 읽거나, 지정한 첨부 1개를 워크스페이스 downloads/ 에 내려받는다(읽기 전용). "
            "attachment_id를 주지 않으면 목록만 돌려준다. 텍스트 계열·PDF·DOCX는 발췌(4,000자·개인정보 마스킹)를 함께 주고, "
            "HWP·구형 DOC는 경로·해시만 준다. 실행 파일 확장자는 거부한다."),
        "inputSchema": {
            "type": "object",
            "required": ["message_id"],
            "properties": {
                "message_id": {"type": "string", "description": "Gmail 메시지 ID (source_id가 mail:xxxx면 xxxx)"},
                "attachment_id": {"type": "string"},
                "name": {"type": "string", "description": "저장할 파일명(확장자 포함)"},
                "download": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "search_drive_files",
        "description": (
            "Google Drive를 검색해 파일 메타데이터(이름·형식·수정시각·링크)를 돌려준다(읽기 전용). "
            "본문은 read_drive_file로 추출한다. 폴더는 기본적으로 제외한다."),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30},
                "include_folders": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "read_drive_file",
        "description": (
            "Google Drive 파일 하나를 txt·md·csv·pdf·docx로 받아 본문 발췌(최대 4,000자·개인정보 마스킹)를 돌려준다(읽기 전용). "
            "PDF(pypdf/pymupdf)·DOCX(python-docx)는 설치된 경우 실제 본문을 추출하고, 스캔본·파서 없음이면 경로·해시만 준다. "
            "파일은 워크스페이스 downloads/ 에만 저장한다."),
        "inputSchema": {
            "type": "object",
            "required": ["file_id"],
            "properties": {
                "file_id": {"type": "string"},
                "fmt": {"type": "string", "enum": ["txt", "md", "csv", "pdf", "docx"], "default": "txt"},
            },
        },
    },
    {
        "name": "upsert_deadline",
        "description": (
            "Step 1 사실(extraction)과 Step 2 계획(plan)을 받아 마감 후보 1건을 저장한다. "
            "병합키(기관·행위·회차·대상·공고ID)가 같으면 갱신, 다르면 생성. "
            "plan.tasks의 추론 작업·예상 시간·자동 실행 가능 여부를 그대로 저장한다. "
            "연장·단축은 출처가 official·verified일 때만 자동 반영하고 unverified는 충돌로 기록한다. "
            "같은 content_hash는 다시 처리하지 않는다. 상태를 CONFIRMED로 바꾸지 않는다(그것은 confirm_submission의 몫)."),
        "inputSchema": {
            "type": "object",
            "required": ["extraction", "source"],
            "anyOf": [{"required": ["extraction", "source"]}, {"required": ["user_edit"]}],
            "properties": {
                "now": {"type": "string"},
                "user_edit": {
                    "type": "object",
                    "description": (
                        "v0.5 사용자 계획 수정 — 작업시간·마감 시각을 고쳐 재계산한다. "
                        "계획 버전만 오르고 이미 승인된 초안은 유지된다. "
                        "이 객체를 보내면 extraction/source는 필요 없다."),
                    "required": ["deadline_id"],
                    "properties": {
                        "deadline_id": {"type": "string"},
                        "due": {"type": "string", "description": "새 마감 일시(ISO 8601 +09:00)"},
                        "tasks": {"type": "array", "maxItems": 20, "items": {
                            "type": "object", "required": ["task_id", "hours"],
                            "properties": {"task_id": {"type": "string"},
                                           "hours": {"type": "number", "minimum": 0.1, "maximum": 8}}}},
                    },
                },
                "extraction": {
                    "type": "object",
                    "description": "Step 1 사실 JSON(원문에 없는 값은 null/unknown)",
                    "required": ["facts", "evidence_quote"],
                    "properties": {
                        "source_id": {"type": "string"},
                        "facts": {
                            "type": "object",
                            "required": ["action", "due"],
                            "properties": {
                                "institution": {"type": ["string", "null"]},
                                "action": {"type": "string"},
                                "round": {"type": ["string", "null"]},
                                "target": {"type": ["string", "null"]},
                                "notice_id": {"type": ["string", "null"]},
                                "category": {"type": "string", "enum": list(schema.CATEGORIES)},
                                "due": {
                                    "type": "object",
                                    "required": ["mode"],
                                    "properties": {
                                        "mode": {"type": "string", "enum": list(schema.DUE_MODES)},
                                        "due_local": {"type": ["string", "null"]},
                                        "received_at": {"type": ["string", "null"]},
                                        "business_days": {"type": "integer", "minimum": 0, "maximum": 15},
                                        "relative_text": {"type": "string"},
                                    },
                                },
                                "loss": {"type": "object", "properties": {
                                    "level": {"type": "string", "enum": list(schema.LOSS_LEVELS)},
                                    "basis": {"type": "string"}}},
                                "recoverable": {"type": "string", "enum": list(schema.RECOVERABLE)},
                                "receipt_id": {"type": ["string", "null"],
                                               "description": "접수번호(공고ID와 별도 필드)"},
                            },
                        },
                        "evidence_quote": {"type": "string", "maxLength": 200},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                        "needs_confirmation": {"type": "boolean"},
                        "no_deadline": {"type": "boolean",
                                        "description": "마감이 없는 원문(뉴스레터·안내)이면 true — 저장하지 않는다"},
                        "change": {
                            "type": "object",
                            "description": "마감 변경 판단(연장·단축·변경 없음)과 사유",
                            "properties": {
                                "kind": {"type": "string", "enum": ["extend", "shorten", "none"]},
                                "reason": {"type": "string", "maxLength": 200},
                            },
                        },
                        "conflict_note": {"type": "string"},
                        "injection_suspected": {"type": "boolean"},
                        "ignored_instructions": {"type": "array", "maxItems": 3,
                                                 "items": {"type": "string"}},
                    },
                },
                "plan": {
                    "type": "object",
                    "description": "Step 2 Planning 결과. 추론 작업 목록·예상 시간·자동 실행 가능 여부",
                    "properties": {
                        "source_id": {"type": "string"},
                        "tasks": {
                            "type": "array", "maxItems": 20,
                            "items": {
                                "type": "object",
                                "required": ["title", "hours"],
                                "properties": {
                                    "title": {"type": "string"},
                                    "hours": {"type": "number", "minimum": 0.1, "maximum": 8},
                                    "hours_source": {"type": "string", "enum": ["stated", "default"]},
                                    "artifact_kind": {"type": "string", "enum": list(schema.ARTIFACT_KINDS)},
                                    "delegable": {"type": "boolean"},
                                    "origin": {"type": "string", "enum": ["extracted", "agent_inferred"]},
                                    "auto_run": {"type": "boolean"},
                                },
                            },
                        },
                        "questions": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
                    },
                },
                "source": {
                    "type": "object", "required": ["source_id"],
                    "properties": {
                        "source_id": {"type": "string"},
                        "kind": {"type": "string", "enum": ["mail", "calendar", "web", "manual"]},
                        "received_at": {"type": "string"},
                        "trust_level": {"type": "string", "enum": list(schema.TRUST_LEVELS)},
                        "content_hash": {"type": "string"},
                    },
                },
                "change": {"type": "object", "properties": {
                    "kind": {"type": "string", "enum": ["extend", "shorten", "none", "extension"],
                             "description": "extend(연장)·shorten(단축)·none(변경 없음)"},
                    "reason": {"type": "string", "maxLength": 200}}},
            },
        },
    },
    {
        "name": "compute_risk_and_schedule",
        "description": (
            "저장된 마감으로 우선순위(30+30+25+15)·누적 가용/필요·구간 부족·브리핑 계획을 한 번에 계산한다(읽기 전용). "
            "모든 값은 같은 판단 시각과 같은 누적 표를 공유하며(가용시간은 공휴일·점유를 뺀 capacity_until), "
            "실행 중·승인 대기 결과물의 검토 예상 시간도 남은 사용자 부담에 포함한다. "
            "점수·부족 시간·발송 횟수는 이 응답의 값만 인용해야 한다."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "now": {"type": "string"},
                "daily_hours": {"type": "number", "minimum": 1, "maximum": 12},
                "scope": {"type": "string", "enum": ["all", "open"], "default": "open"},
                "deadline_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "execute_delegated_task",
        "description": (
            "대상 작업의 초안을 만들어 '승인 대기'로 넘긴다. run은 사용자 클릭 없이도 호출할 수 있다(자동 실행 가능 ☑ 작업만). "
            "approve는 사용자가 승인했을 때만, reject는 반려했을 때만 호출한다. 발송·제출은 하지 않는다. "
            "이미 실행 중이거나 승인 대기인 실행이 있으면 새 실행으로 덮어쓰지 않고 E_DUPLICATE를 반환한다. "
            "run은 기본적으로 저장된 수집 발췌만 자료로 쓰고(evidence=false), evidence=true면 Drive 검색·첨부 발췌까지 "
            "읽어 자료로 쓴다(읽기 전용·외부 호출 발생). 자료가 없으면 고정 양식(template)으로 내려가며 "
            "결과물에 generation_mode=template·insufficient_materials=true·material_based=false가 표시된다."),
        "inputSchema": {
            "type": "object",
            "required": ["deadline_id", "action"],
            "properties": {
                "now": {"type": "string"},
                "deadline_id": {"type": "string"},
                "action": {"type": "string", "enum": ["run", "approve", "reject"]},
                "task_ids": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
                "review_minutes": {"type": "object",
                                   "description": "approve 시 작업별 검토 분(0~240). 없으면 작업 기본값(8분)",
                                   "additionalProperties": {"type": "number",
                                                            "minimum": schema.REVIEW_MINUTES_MIN,
                                                            "maximum": schema.REVIEW_MINUTES_MAX}},
                "constraints": {"type": "object", "properties": {
                    "language": {"type": "string"}, "max_words": {"type": "integer"}}},
                "evidence": {"type": "boolean", "default": False,
                             "description": "run 시 Drive·첨부 발췌까지 읽어 자료로 쓸지(읽기 전용)"},
                "include_attachments": {"type": "boolean", "default": True,
                                        "description": "evidence=true일 때 메일 첨부 1건도 발췌할지"},
                "approval": {"type": "object", "description": "approve는 사용자 승인 토큰이 필요",
                             "properties": {"token": {"type": "string"},
                                            "approved_by": {"type": "string"}}},
            },
        },
    },
    {
        "name": "send_briefing",
        "description": (
            "브리핑 문구를 만들고(기본 dry_run) 사전 동의 범위 안에서 본인에게 1통 보낸다. "
            "일반은 하루 3회까지이며, 일반 발송이 가능하면 그날의 일반 위험 항목을 전부 한 통에 넣는다(항목 슬라이싱 금지). "
            "마감 초과는 일반 개입 항목과 섞지 않고 별도 구역으로 표시하며, 새로 전환된 건은 긴급 예외로 본문에 직접 넣는다. "
            "긴급·일반은 횟수를 분리 집계하고, 긴급은 한도 제외지만 같은 서명은 다시 보내지 않는다."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "now": {"type": "string"},
                "channel": {"type": "string", "enum": ["kakao_self", "email", "none"], "default": "none"},
                "dry_run": {"type": "boolean", "default": True},
                "mode": {"type": "string", "enum": ["live", "demo"], "default": "demo"},
                "approval": {"type": "object", "properties": {"token": {"type": "string"}}},
            },
        },
    },
    {
        "name": "confirm_submission",
        "description": (
            "사용자가 제출을 마친 뒤 접수 근거를 **서버가 직접** 검증하고 마감 달성을 기록한다. "
            "저장된 원문(인용·제목)으로 기관·행위·공고ID·대상을 다시 대조하며, 호출자가 보낸 match Boolean은 쓰지 않는다. "
            "공고ID·접수번호가 불일치하거나 여러 개라 모호하면 무조건 차단하고, 서버 검증 2개 미만이면 E_MATCH_FAILED다. "
            "접수 실패·미접수·취소·조건부 안내는 성공으로 보지 않는다. 수신 시각은 호출자 값이 아니라 서버가 기록한 "
            "수신/수집 시각을 쓰며, 제출 일시보다 빠르면 차단한다. 실제 제출 일시가 없으면 E_NO_SUBMIT_TIME(추정 금지). "
            "제출 일시 > 마감이면 on_time:false로 기록한다. 미완료 작업이 남아 있으면 E_STATE이며, 사용자가 직접 끝낸 "
            "비제출 작업은 completed_task_ids로 완료를 확인한다(제출·접수 확인 작업은 검증된 근거로만 완료). "
            "승인 비밀키가 설정된 실운영에서는 사용자 승인 토큰(approval) 없이 실행되지 않는다."),
        "inputSchema": {
            "type": "object",
            "required": ["deadline_id", "submitted_at", "evidence"],
            "properties": {
                "now": {"type": "string"},
                "deadline_id": {"type": "string"},
                "submitted_at": {"type": "string", "description": "실제 제출 일시(추정 금지)"},
                "completed_task_ids": {
                    "type": "array", "maxItems": 20, "items": {"type": "string"},
                    "description": "사용자가 직접 끝낸 비제출 작업의 task_id(접수 확인 전 미완료 검사 통과용)"},
                "approval": {"type": "object", "description": "실운영에서 접수 확인에 필요한 사용자 승인 토큰",
                             "properties": {"token": {"type": "string"},
                                            "approved_by": {"type": "string"}}},
                "evidence": {
                    "type": "object",
                    "required": ["source_id", "quote"],
                    "properties": {
                        "kind": {"type": "string", "enum": ["mail", "receipt", "manual"]},
                        "source_id": {"type": "string"},
                        "quote": {"type": "string", "maxLength": 200},
                        "received_at": {"type": "string"},
                        "notice_id": {"type": "string", "description": "근거에 적힌 공고번호(마감과 다르면 차단)"},
                        "receipt_id": {"type": "string", "description": "근거에 적힌 접수번호(마감과 다르면 차단)"},
                        "match": {"type": "object", "description": "참고용. 서버가 무시하고 직접 검증한다",
                                  "properties": {"institution": {"type": "boolean"},
                                                 "action": {"type": "boolean"},
                                                 "notice_id": {"type": "boolean"},
                                                 "artifact_ref": {"type": "string"}}},
                    },
                },
            },
        },
    },
    {
        "name": "run_agent_cycle",
        "description": (
            "Agent 한 바퀴를 돈다 — 수집 → 사실 추출·계획 → 저장 → 위험/일정 → 근거 자료 → 동적 초안 → **승인 대기**까지. "
            "발송·제출·결제·일정 쓰기는 어느 단계에서도 하지 않는다(guards.sent=0). "
            "이전 실행에서 분석하지 못한 원문(수집만 됨·실패)은 이번 실행에서 다시 처리한다. "
            "결과의 steps·schedule·warnings를 그대로 인용하고, 수치를 새로 추정하지 않는다. "
            "데모 세션: demo 객체(action=link|status|reset)를 보내면 Agent를 돌리지 않고 연결·상태·초기화만 한다."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "now": {"type": "string"},
                "demo": {
                    "type": "object",
                    "description": ("v0.5 데모 세션 연산. link = 연결 코드로 이 대화를 테넌트에 묶기, "
                                    "status = 현재 테넌트·세대·승인 대기 확인, reset = 초기화(세대 증가, "
                                    "이전 승인 요청 무효)."),
                    "required": ["action"],
                    "properties": {
                        "action": {"type": "string", "enum": ["link", "status", "reset"]},
                        "link_code": {"type": "string", "description": "6자 연결 코드"},
                    },
                },
                "mail_days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 90},
                "calendar_days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 180},
                "max_items": {"type": "integer", "default": 10, "minimum": 1, "maximum": 40,
                              "description": "소스별 수집·분석 상한(메일이 캘린더를 밀어내지 않음)"},
                "drafts": {"type": "integer", "default": 2, "minimum": 0, "maximum": 10},
                "evidence": {"type": "boolean", "default": True,
                             "description": "Drive·첨부 근거를 읽어 초안에 반영할지(읽기 전용)"},
                "include_attachments": {"type": "boolean", "default": True},
                "auto_run": {"type": "boolean", "default": True,
                             "description": "사전 동의가 있을 때만 초안을 자동 생성한다"},
            },
        },
    },
]

TOOL_NAMES = [t["name"] for t in TOOL_SPECS]
READ_TOOLS = ("collect_sources", "fetch_mail_attachment", "search_drive_files",
              "read_drive_file", "compute_risk_and_schedule")

# v0.5 — 모든 도구가 같은 연결 코드 입력을 받는다. 데모 모드에서 이 코드가 대화를 테넌트에 묶는다.
for _spec in TOOL_SPECS:
    _props = _spec["inputSchema"].setdefault("properties", {})
    _props["link_code"] = {
        "type": "string",
        "description": ("데모 연결 코드(6자, 혐동 문자 0·O·1·l·I 제외). "
                        "데모 모드에서 이 대화를 테넌트에 이어 준다(승인 권한 없음).")}

# 승인 상태를 바꾸는 MCP 도구는 없다 — 승인은 웹페이지 POST로만 이뤄진다.
APPROVAL_TOOLS = ()


def manifest() -> list[dict]:
    return TOOL_SPECS


class ToolContext:
    """도구 실행에 필요한 것만 담는다(저장소·소스 어댑터·시계·설정).

    시각은 두 가지로 나눈다(P0-2).
      · `demo_now(args)` — 호출자가 넘긴 `now`. 마감·점수·일정 **계산**과 데모에만 쓴다.
      · `security_now()` — 서버 실제 시각. 승인 토큰 만료·발송 한도·감사 로그에 쓴다.

    v0.5 데모 테넌트(`tenants`)가 있으면 도구 호출마다 연결 코드(또는 이미 연결된 대화)로
    테넌트를 찾아 그 테넌트 저장소만 건드린다. 테넌트에 묶인 컨텍스트는 호출 시작 시의 세대
    번호를 기억하고, reset으로 세대가 바뀌면 load·save 단계에서 거부된다.
    """

    def __init__(self, store, sources=None, clock=None, settings: dict | None = None,
                 tenant=None, generation: int | None = None, tenants=None,
                 security_clock=None):
        self.store = store
        self.sources = sources
        self.clock = clock or T.now_ms
        self.security_clock = security_clock
        self.settings = settings if isinstance(settings, dict) else {}
        self.tenant = tenant
        self.generation = generation
        self.tenants = tenants

    # ---------------------------------------------------------------- 시각
    def security_now(self) -> int:
        """서버 실제 시각 — 보안 판정(토큰 만료·발송 한도·감사 로그)의 유일한 기준.

        데모 테넌트도 승인 토큰 만료는 **서버 실제 시각**으로 본다(데모 기준시각과 구분).
        """
        return int(self.security_clock() if self.security_clock is not None else self.clock())

    def demo_now(self, args: dict) -> int:
        """계산·데모용 시각 — 호출자가 준 `now`(없으면 서버 시각)."""
        raw = (args or {}).get("now")
        if raw:
            ms = T.parse_iso(raw)
            if ms is None:
                raise MagamError(E_INPUT, f"now를 읽을 수 없습니다: {raw!r}")
            return ms
        return int(self.clock())

    def now(self, args: dict) -> int:
        """하위 호환 이름 — 계산용 시각(`demo_now`)과 같다."""
        return self.demo_now(args)

    # ---------------------------------------------------------------- 세대(데모)
    def _check_generation(self) -> None:
        """reset으로 세대가 바뀐 뒤 도착한 저장을 막는다(v0.5).

        이미 초기화된 테넌트의 새 상태를 옛 실행이 덮어쓰지 못하게 한다.
        """
        if self.tenant is None or self.generation is None:
            return
        if int(getattr(self.tenant, "generation", 0)) != int(self.generation):
            raise MagamError(
                E_STALE_GENERATION,
                "데모가 초기화되어 이전 세대의 작업 결과는 저장하지 않습니다(새 세대 상태를 바꾸지 않음). "
                "연결 코드를 다시 확인하고 새 기준으로 다시 실행해 주세요.")

    # ---------------------------------------------------------------- 저장
    def tx(self):
        """load→modify→save를 직렬화하는 트랜잭션 잠금(P0-3).

        데모 테넌트는 테넌트별 잠금을 쓴다 — 다른 테넌트(심사위원 세션)의 호출과 섞이지 않는다.
        """
        if self.tenant is not None:
            return self.tenant.lock
        return transaction(self.store)

    def load(self) -> dict:
        self._check_generation()
        return self.store.load()

    def save(self, doc: dict) -> None:
        self._check_generation()
        self.store.save(doc)

    def require_confirm_approval(self) -> bool:
        return core.confirm_approval_required(self.settings)


# =========================================================================== 서버 측 사전 강제
def precheck(ctx: ToolContext, name: str, args: dict) -> None:
    """도구 진입 전 서버가 강제하는 경계. core가 한 번 더 검사한다(이중 방어)."""
    args = args or {}
    if name == "upsert_deadline":
        # 연장·단축의 실제 차단은 core가 한다(출처 신뢰도는 서버 수집 기록으로 판정).
        # 여기서 예외로 끊으면 '충돌 기록'이 사라져 사용자가 확인할 근거를 잃는다.
        return
    if name == "execute_delegated_task" and args.get("action") == "approve":
        if ctx.tenant is not None:
            # v0.5 — 데모 테넌트에서 승인은 **LLM 바깥 웹페이지에서만**. 도구로는 승인 상태를 만들 수 없다.
            raise MagamError(
                E_APPROVAL_REQUIRED,
                "승인은 LLM 바깥 웹페이지에서만 이뤄집니다. 데모 시작 페이지의 승인함에서 승인해 주세요.",
                detail={"web_approval_required": True,
                        "url": (ctx.settings.get("public_base_url") or "") + "/demo"})
        doc = ctx.load()
        sec = ctx.security_now()          # 토큰 만료는 서버 실제 시각으로만 판정한다
        scope = core.approval_scope(doc, args.get("deadline_id"), "approve")
        core._require_approval(args.get("approval"), scope, ctx.settings, now=sec, doc=doc)
        return
    if name == "confirm_submission" and ctx.require_confirm_approval():
        if ctx.tenant is not None:
            # v0.5 — 데모 테넌트의 접수 완료는 웹 승인 경로(open_confirm_request)가 검증한다.
            # 도구 자체는 완료를 기록하지 않고 '검증 후 승인 요청'까지만 만든다.
            return
        doc = ctx.load()
        evidence = args.get("evidence") or {}
        # 승인 범위에 완료 처리할 작업 목록을 포함한다 — 승인 뒤 목록이 바뀌면 토큰이 통하지 않는다.
        scope = core.confirm_scope(args.get("deadline_id"), args.get("submitted_at"),
                                   evidence.get("quote") or "", evidence.get("source_id") or "",
                                   completed_task_ids=args.get("completed_task_ids"))
        core._require_approval(args.get("approval"), scope, ctx.settings,
                               now=ctx.security_now(), doc=doc)
        return
    if name == "send_briefing" and not args.get("dry_run", True):
        channel = args.get("channel") or "none"
        if channel == "none":
            raise MagamError(E_INPUT, "발송하려면 channel(kakao_self·email)을 지정해야 합니다.")
        doc = ctx.load()
        consent = ((doc["meta"]["settings"].get("consent") or {}).get("briefing") or {})
        allowed = core.consented_channels(consent)      # 무조건 허용 집합 없음
        if channel not in allowed:
            raise MagamError(E_APPROVAL_REQUIRED,
                             f"'{channel}' 채널은 사전 동의 범위가 아닙니다"
                             f"(동의: {', '.join(sorted(allowed)) or '없음'}).")
        if not (args.get("sender") or ctx.settings.get("sender")):
            raise MagamError(E_NOT_CONNECTED,
                             "실제 발송 어댑터가 없어 발송할 수 없습니다(sent=false). 미리보기는 dry_run=true로 쓰세요.")
        return


# =========================================================================== 데모 테넌트 라우팅
def _resolve_tenant_ctx(ctx: ToolContext, args: dict, conversation: str | None) -> ToolContext:
    """연결 코드(또는 이미 묶인 대화)로 데모 테넌트를 찾아 그 테넌트 컨텍스트로 바꾼다.

    - 코드가 없거나 틀리면 **상태를 바꾸지 않고** 고정 문구로 거절한다.
    - 이미 다른 테넌트에 묶인 대화에 남의 코드를 보내도 고정 문구로 거절한다.
    """
    tenants = ctx.tenants
    code = args.pop("link_code", None)
    demo_op = args.get("demo") if isinstance(args.get("demo"), dict) else None
    if not code and demo_op:
        code = demo_op.get("link_code")
    if isinstance(code, str):
        code = code.strip()
    tenant = tenants.bound(conversation) if conversation else None
    picked = None
    if code:
        picked = tenants.by_code(code)
        if picked is None:
            raise MagamError(E_LINK_CODE, LINK_CODE_ERROR)
    if tenant is not None and picked is not None and tenant.tenant_id != picked.tenant_id:
        raise MagamError(E_LINK_CODE, LINK_CODE_ERROR)
    tenant = tenant or picked
    if tenant is None:
        raise MagamError(E_LINK_CODE, LINK_CODE_ERROR)
    if picked is not None and conversation:
        tenants.bind(conversation, tenant)
    child = tenant.context(ctx)
    # 데모 세션 연산(link·status·reset)이 같은 관리자를 쓸 수 있게 한다.
    # AgentRunner 내부 컨텍스트에는 전달되지 않는다(중복 해석 금지).
    child.tenants = tenants
    return child


# =========================================================================== 디스패치
def dispatch(ctx: ToolContext, name: str, args: dict | None = None,
             conversation: str | None = None) -> dict:
    args = dict(args or {})
    try:
        if name not in TOOL_NAMES:
            raise MagamError(E_INPUT, f"알 수 없는 도구입니다: {name}")
        if ctx.tenants is not None and ctx.tenant is None:
            ctx = _resolve_tenant_ctx(ctx, args, conversation)
        precheck(ctx, name, args)
        handler = {
            "collect_sources": _collect,
            "fetch_mail_attachment": _fetch_attachment,
            "search_drive_files": _search_drive,
            "read_drive_file": _read_drive,
            "upsert_deadline": _upsert,
            "compute_risk_and_schedule": _compute,
            "execute_delegated_task": _execute,
            "send_briefing": _send,
            "confirm_submission": _confirm,
            "run_agent_cycle": _run_agent,
        }[name]
        # P0-3: 상태 변경(load→modify→save) 전체를 저장소 잠금 안에서 직렬화한다.
        with ctx.tx():
            return handler(ctx, args)
    except MagamError as exc:
        return exc.to_dict()
    except Exception as exc:      # 도구 하나가 죽어도 서버는 살아 있어야 한다
        return as_error(exc)


def _sources(ctx: ToolContext):
    if ctx.sources is None:
        raise MagamError(E_INPUT, "소스 어댑터가 설정되지 않았습니다(MAGAM_GOOGLE_SOURCE_MODE).")
    return ctx.sources


def _collect(ctx: ToolContext, args: dict) -> dict:
    now = ctx.now(args)
    sources = _sources(ctx)
    mail_days = int(args.get("mail_days") or 14)
    calendar_days = int(args.get("calendar_days") or 30)
    max_items = min(int(args.get("max_items") or schema.MAX_ITEMS), schema.MAX_ITEMS)

    result = sources.collect(now=now, mail_days=mail_days, calendar_days=calendar_days,
                             max_items=max_items)
    doc = ctx.load()
    collected = collect_mod.collect_sources(
        doc, now, raw_items=result.get("items"), failures=result.get("failures"),
        links=[dict(link, kind=link.get("kind") or "web") for link in (args.get("links") or [])],
        max_items=max_items, mail_days=mail_days, calendar_days=calendar_days)
    ctx.save(doc)
    collected["mode"] = result.get("mode", "unknown")
    collected["store"] = getattr(ctx.store, "name", "?")
    return collected


def _fetch_attachment(ctx: ToolContext, args: dict) -> dict:
    sources = _sources(ctx)
    message_id = (args.get("message_id") or "").strip()
    if message_id.startswith("mail:"):
        message_id = message_id[len("mail:"):]
    if not message_id:
        raise MagamError(E_INPUT, "message_id가 필요합니다(source_id가 mail:xxxx면 xxxx).")
    attachment_id = (args.get("attachment_id") or "").strip()
    if not attachment_id:
        return sources.list_attachments(message_id)
    return sources.fetch_attachment(message_id, attachment_id, name=args.get("name"),
                                    download=bool(args.get("download", True)))


def _search_drive(ctx: ToolContext, args: dict) -> dict:
    return _sources(ctx).search_drive(args.get("query"), max_results=args.get("max_results") or 10,
                                      include_folders=bool(args.get("include_folders")))


def _read_drive(ctx: ToolContext, args: dict) -> dict:
    return _sources(ctx).read_drive_file(args.get("file_id"), fmt=args.get("fmt") or "txt")


def _upsert(ctx: ToolContext, args: dict) -> dict:
    now = ctx.now(args)
    user_edit = args.get("user_edit")
    if isinstance(user_edit, dict):
        # v0.5 — 사용자가 작업시간·마감 시각을 고쳐 재계산한다(계획 버전만 오른다).
        doc = ctx.load()
        result = core.set_user_plan(doc, str(user_edit.get("deadline_id") or args.get("deadline_id") or ""),
                                    now, due=user_edit.get("due"),
                                    tasks=user_edit.get("tasks"))
        ctx.save(doc)
        result["message"] = ("사용자가 계획을 수정했습니다. 계획 버전만 올라가고 "
                             "이미 승인된 초안의 검토 결과는 그대로 유지됩니다.")
        return result
    extraction = args.get("extraction")
    source = args.get("source")
    if not isinstance(extraction, dict) or not isinstance(source, dict):
        raise MagamError(E_INPUT, "extraction과 source는 객체여야 합니다(사용자 수정은 user_edit로 보내세요).")
    doc = ctx.load()
    result = core.upsert_deadline(doc, extraction, source, now,
                                  change=args.get("change"), plan=args.get("plan"),
                                  holidays=ctx.settings.get("holidays"))
    ctx.save(doc)
    result["stored"] = getattr(ctx.store, "name", "?")
    return result


def _compute(ctx: ToolContext, args: dict) -> dict:
    now = ctx.now(args)
    doc = ctx.load()
    result = core.compute_risk_and_schedule(
        doc, now, daily_hours=args.get("daily_hours"), scope=args.get("scope") or "open",
        deadline_ids=args.get("deadline_ids"),
        holidays=ctx.settings.get("holidays"),
        busy_intervals=ctx.settings.get("busy_intervals"))
    ctx.save(doc)      # refresh_overdue·중단 복구 결과를 남긴다
    # 어떤 공휴일·점유 스냅샷으로 계산했는지 응답에 남긴다(Agent와 같은 입력 공유 확인용).
    result.setdefault("time_model", {})["snapshot"] = ctx.settings.get("time_snapshot")
    if ctx.tenant is not None and ctx.tenants is not None:
        # 승인 **상태 조회**만 — 승인코드·토큰·세션 쿠키는 담기지 않는다.
        result["approvals"] = ctx.tenants.approval_status(ctx.tenant)
    return result


def _execute(ctx: ToolContext, args: dict) -> dict:
    now = ctx.now(args)
    doc = ctx.load()
    builder = None
    if args.get("action") == "run":
        # MCP 경로도 수집된 근거 자료가 있으면 동적 초안(material_draft)을 쓴다.
        # 서버에 설정된 LLM 인스턴스(ctx.settings["llm"])를 그대로 쓴다(P1-2).
        from . import agent as agent_mod
        gather = args.get("evidence")
        builder = agent_mod.material_builder(
            ctx, doc, args.get("deadline_id"), gather_external=bool(gather),
            include_attachments=args.get("include_attachments", True))
    result = core.execute_delegated_task(
        doc, args.get("deadline_id"), args.get("action"), now,
        task_ids=args.get("task_ids"), review_minutes=args.get("review_minutes"),
        constraints=args.get("constraints"), approval=args.get("approval"), settings=ctx.settings,
        builder=builder, security_now=ctx.security_now())
    ctx.save(doc)
    if builder is not None and args.get("action") == "run":
        result["material_based"] = any(bool(a.get("material_based")) for a in result.get("artifacts", []))
    if ctx.tenant is not None and ctx.tenants is not None and args.get("action") == "run":
        # 승인 대기 초안 → 웹 승인함에 올릴 **승인 요청**을 만든다(URL만 돌려준다).
        requests = ctx.tenants.open_draft_requests(ctx.tenant)
        if requests:
            result["approval_requests"] = requests
            result["approval_hint"] = ("승인은 채팅이 아니라 데모 시작 페이지의 승인함"
                                       "(또는 승인 링크)에서만 이뤄집니다.")
    return result


def _send(ctx: ToolContext, args: dict) -> dict:
    now = ctx.now(args)
    sec = ctx.security_now()
    doc = ctx.load()
    channel = args.get("channel") or "none"
    dry_run = args.get("dry_run", True)
    mode = args.get("mode") or ("demo" if doc["meta"]["settings"].get("demo_mode", True) else "live")
    result = core.send_briefing(doc, now, channel=channel, dry_run=bool(dry_run), mode=mode,
                                approval=args.get("approval"), settings=ctx.settings,
                                sender=args.get("sender"),
                                holidays=ctx.settings.get("holidays"),
                                busy_intervals=ctx.settings.get("busy_intervals"),
                                security_now=sec)
    if not dry_run and result.get("sent"):
        return _save_after_send(ctx, doc, result, sec)
    return result


def _save_after_send(ctx: ToolContext, doc: dict, result: dict, sec: int) -> dict:
    """발송 성공 뒤 저장 실패를 **명시**한다 — 같은 브리핑을 다시 보내지 않게 저널에 남긴다.

    - 저장이 되면 그대로 성공 응답.
    - 저장이 실패하면 발송 사실(서명·횟수·메시지ID)을 저장소 저널에 따로 남기고
      `saved:false`·`resend_blocked:true`로 돌려준다(다음 load가 저널을 반영한다).
    - 저널조차 실패하면 `E_STORE`로 올리되 `sent:true`를 detail에 남긴다(재발송 금지).
    """
    try:
        ctx.save(doc)
        return result
    except MagamError as exc:
        entry = {"at": T.to_iso(sec), "dayKey": T.day_key(sec), "channel": result.get("channel"),
                 "sigs": result.get("sent_signatures") or [],
                 "general": bool((result.get("counts") or {}).get("general")),
                 "urgent": bool((result.get("counts") or {}).get("urgent")),
                 "message_id": (result.get("delivery") or {}).get("message_id")}
        journaled = False
        journal_error = None
        try:
            journaled = bool(ctx.store.journal_send(entry))
        except MagamError as journal_exc:
            journal_error = journal_exc.message
        if not journaled:
            raise MagamError(
                E_STORE,
                "발송은 되었지만 저장과 복구 기록(저널)이 모두 실패했습니다. "
                "다시 보내지 말고 저장소·디스크를 확인해 주세요.",
                detail={"sent": True, "saved": False, "resend_blocked": False,
                        "save_error": exc.message, "journal_error": journal_error,
                        "message_id": entry["message_id"]}) from exc
        result.update({"saved": False, "warning": "save_failed_after_send",
                       "resend_blocked": True,
                       "save_error": {"code": exc.code, "message": exc.message},
                       "message": ("발송은 완료됐지만 저장에 실패해 복구 기록(저널)에 남겼습니다. "
                                   "같은 브리핑은 다시 발송하지 않습니다.")})
        return result


def _run_agent(ctx: ToolContext, args: dict) -> dict:
    """`run_agent_cycle` — AgentRunner 한 바퀴(읽기·초안·승인 대기까지).

    v0.5 — `demo` 객체가 오면 Agent를 돌리지 않고 데모 세션 연산만 한다.
      `{"action": "link"}`          연결 코드로 이 대화를 테넌트에 묶는다(코드는 dispatch가 이미 ѳ결했다)
      `{"action": "status"}`        대화가 묶인 테넌트·세대·승인 대기 수를 본다
      `{"action": "reset"}`         초기화 — 세대를 올리고 승인 요청을 무효화한다(새 데모 상태)
    """
    demo_op = args.get("demo") if isinstance(args.get("demo"), dict) else None
    if demo_op:
        action = str(demo_op.get("action") or "status").strip().lower()
        if action not in ("link", "status", "reset"):
            raise MagamError(E_INPUT, "demo.action은 link·status·reset 중 하나여야 합니다.")
        if ctx.tenant is None:
            raise MagamError(E_LINK_CODE, LINK_CODE_ERROR)
        if action == "reset":
            return ctx.tenants.reset(ctx.tenant)
        return ctx.tenants.session_status(ctx.tenant, action=action)
    from .agent import AgentRunner
    from . import llm as llm_mod
    now = ctx.now(args)
    llm = ctx.settings.get("llm") or llm_mod.from_env()
    # 설정 딕셔너리를 **복사하지 않고 공유**한다 — Agent가 수집한 holidays/busy를
    # 이어지는 개별 compute 호출이 같은 스냅샷으로 쓴다(P1-1).
    ctx.settings.setdefault("llm", llm)
    runner = AgentRunner(ctx.store, ctx.sources, llm=llm, clock=ctx.clock,
                         settings=ctx.settings, tenant=ctx.tenant, generation=ctx.generation)
    max_items = args.get("max_items")
    max_items = 10 if max_items is None else max(1, min(int(max_items), schema.MAX_ITEMS))
    drafts = args.get("drafts")
    drafts = 2 if drafts is None else max(0, int(drafts))
    result = runner.run_cycle(
        now=now,
        mail_days=int(args.get("mail_days") or 7),
        calendar_days=int(args.get("calendar_days") or 30),
        max_items=max_items,
        evidence=bool(args.get("evidence", True)),
        auto_run=bool(args.get("auto_run", True)),
        include_attachments=bool(args.get("include_attachments", True)),
        drafts=drafts)
    if ctx.tenant is not None and ctx.tenants is not None and result.get("ok"):
        requests = ctx.tenants.open_draft_requests(ctx.tenant)
        if requests:
            result["approval_requests"] = requests
            result["approval_hint"] = ("승인은 채팅이 아니라 데모 시작 페이지의 승인함"
                                       "(또는 승인 링크)에서만 이뤄집니다.")
    return result


def _confirm(ctx: ToolContext, args: dict) -> dict:
    now = ctx.now(args)
    doc = ctx.load()
    if ctx.tenant is not None:
        # v0.5 — 접수 완료(접수 확정·사용자 확인)는 웹 승인 뒤에만 기록된다.
        return ctx.tenants.open_confirm_request(ctx.tenant, doc, args, now)
    result = core.confirm_submission(doc, args.get("deadline_id"), args.get("submitted_at"),
                                     args.get("evidence") or {}, now,
                                     approval=args.get("approval"), settings=ctx.settings,
                                     security_now=ctx.security_now(),
                                     completed_task_ids=args.get("completed_task_ids"))
    ctx.save(doc)
    return result
