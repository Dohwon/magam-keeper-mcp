"""저장·수집 어댑터.

같은 core를 세 백엔드(JSON/Notion/Sheets 확장)와 두 소스 모드(픽스처/gog)에서 쓸 수 있게
I/O만 분리했다. core는 어느 어댑터가 붙었는지 모른다.
"""
from .base import Store, from_env, validate_doc
from .google_sources import (FixtureGoogleSources, GogGoogleSources, busy_intervals_from_payload,
                             extract_document_text, holiday_dates_from_payload, parse_calendar,
                             parse_gmail)
from .store_json import JsonStore
from .store_notion import NotionConfigError, NotionStore, deadline_properties, task_properties

__all__ = [
    "Store", "validate_doc", "from_env",
    "JsonStore",
    "NotionStore", "NotionConfigError", "deadline_properties", "task_properties",
    "FixtureGoogleSources", "GogGoogleSources", "parse_gmail", "parse_calendar",
    "extract_document_text", "holiday_dates_from_payload", "busy_intervals_from_payload",
]
