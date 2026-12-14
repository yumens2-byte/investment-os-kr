"""Reply Engine 운영 DB의 스키마 계약과 핵심 데이터 정합성을 점검한다.

v1.2.0 (2026-12-14): unresolved_publications 표본에 사유를 담는 details를 추가.
  ID만으로는 PUBLISHING(전송 전) / PUBLISH_UNKNOWN(응답 증적 없음) /
  DB_CONFIRM_FAIL(발행 후 기록 실패)을 구분할 수 없어, DB 접근 없이 진단이 불가능했다.
  issues·samples 형식은 그대로 두어 기존 소비자를 깨지 않는다.

v1.1.0 (2026-10-07, FB-1): audit_reply_db(required_contracts=, optional_contracts=,
history_table=) 키워드 인자 추가. 미지정 시 X 계약(kr_reply_*)으로 기존과 동일하다.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from db.supabase_client import get_client

VERSION = "1.2.0"

# 발행 결과가 확정되지 않은 상태. 사유마다 후속 조치가 다르다.
UNRESOLVED_PUBLICATION_REASONS = frozenset({"PUBLISHING", "PUBLISH_UNKNOWN", "DB_CONFIRM_FAIL"})

REQUIRED_TABLE_CONTRACTS = {
    "kr_reply_history": (
        "reply_tweet_id,conversation_id,author_id,author_username,comment_text,"
        "classification,responded,response_tweet_id,skip_reason,response_text,"
        "error_message,dry_run,mode,created_at"
    ),
    "kr_reply_cursor": "account,since_id,my_user_id,updated_at",
    "kr_reply_budget": ("budget_date,read_calls,write_calls,gemini_calls,est_cost_krw,updated_at"),
    "kr_reply_blacklist": "author_id",
}

OPTIONAL_TABLE_CONTRACTS = {
    "kr_reply_likes": "reply_tweet_id,author_id,mode,would_like,created_at,liked_at",
}


def _sample(table: str, columns: str, limit: int) -> list[dict[str, Any]]:
    query = get_client().table(table).select(columns)
    if table.endswith("_reply_history"):
        query = query.order("created_at", desc=True)
    result = query.limit(limit).execute()
    return list(result.data or [])


def _is_older_than(value: Any, cutoff: datetime) -> bool:
    """Treat only valid timestamps as stale; malformed values remain visible in the sample."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed < cutoff
    except (TypeError, ValueError):
        return False


def audit_reply_db(
    history_limit: int = 5000,
    *,
    require_likes: bool = False,
    terminal_grace_minutes: int = 60,
    required_contracts: dict[str, str] | None = None,
    optional_contracts: dict[str, str] | None = None,
    history_table: str = "kr_reply_history",
) -> dict[str, Any]:
    """테이블 계약과 history 불변식을 읽기 전용으로 검사한다.

    ``healthy``는 필수 스키마 조회가 모두 성공하고 중복 발행 ID나 발행 상태
    불일치가 없을 때만 참이다. 좋아요 테이블은 기능이 활성화된 경우에만 필수다.
    운영 DB 전체 덤프를 리포트에 노출하지 않고 건수와 ID 표본만 반환한다.
    """
    report: dict[str, Any] = {
        "healthy": True,
        "schema_errors": {},
        "optional_schema_errors": {},
        "schema_error_codes": {},
        "optional_schema_error_codes": {},
        "rows_checked": 0,
        "issues": {},
        "samples": {},
        "details": {},
        "truncated": False,
        "terminal_grace_minutes": max(0, terminal_grace_minutes),
    }
    rows_by_table: dict[str, list[dict[str, Any]]] = {}
    required = REQUIRED_TABLE_CONTRACTS if required_contracts is None else required_contracts
    optional = OPTIONAL_TABLE_CONTRACTS if optional_contracts is None else optional_contracts
    if history_table not in required:
        raise ValueError(f"history table {history_table!r} must be a required contract")
    contracts = {**required, **optional}
    for table, columns in contracts.items():
        try:
            # history는 limit+1을 읽어 잘림 여부를 정확히 판정한다. 나머지 테이블은
            # 컬럼 계약 확인만 하므로 한 행이면 충분하다.
            limit = max(1, history_limit) + 1 if table == history_table else 1
            rows_by_table[table] = _sample(table, columns, limit)
        except Exception as exc:
            is_required = table in required or require_likes
            error_bucket = "schema_errors" if is_required else "optional_schema_errors"
            report[error_bucket][table] = type(exc).__name__
            # SQLSTATE/PostgREST codes identify permissions, missing columns and
            # stale schema cache without exposing exception URLs or credentials.
            code = str(getattr(exc, "code", ""))
            if re.fullmatch(r"(?:[0-9A-Z]{5}|PGRST[0-9]{3})", code):
                code_bucket = "schema_error_codes" if is_required else "optional_schema_error_codes"
                report[code_bucket][table] = code
            if is_required:
                report["healthy"] = False

    requested_limit = max(1, history_limit)
    sampled_history = rows_by_table.get(history_table, [])
    report["truncated"] = len(sampled_history) > requested_limit
    history = sampled_history[:requested_limit]
    report["rows_checked"] = len(history)
    if not history:
        return report

    state_mismatch = [
        str(row.get("reply_tweet_id"))
        for row in history
        if bool(row.get("responded")) != bool(row.get("response_tweet_id"))
    ]
    response_counts = Counter(
        str(row["response_tweet_id"]) for row in history if row.get("response_tweet_id")
    )
    duplicate_responses = [key for key, count in response_counts.items() if count > 1]
    invalid_live = [
        str(row.get("reply_tweet_id"))
        for row in history
        if row.get("mode") == "live" and not row.get("responded") and not row.get("skip_reason")
    ]
    grace_cutoff = datetime.now(UTC) - timedelta(minutes=max(0, terminal_grace_minutes))
    stale_invalid_live = [
        str(row.get("reply_tweet_id"))
        for row in history
        if row.get("mode") == "live"
        and not row.get("responded")
        and not row.get("skip_reason")
        and _is_older_than(row.get("created_at"), grace_cutoff)
    ]

    for name, values in (
        ("publish_state_mismatch", state_mismatch),
        ("duplicate_response_tweet_id", duplicate_responses),
        ("live_without_terminal_state", invalid_live),
        ("stale_live_without_terminal_state", stale_invalid_live),
    ):
        report["issues"][name] = len(values)
        report["samples"][name] = values[:10]

    # Individual unknown outcomes require review, but do not disable all other replies.
    unresolved_rows = [
        row
        for row in history
        if row.get("mode") == "live"
        and row.get("skip_reason") in UNRESOLVED_PUBLICATION_REASONS
        and not row.get("response_tweet_id")
    ]
    report["issues"]["unresolved_publications"] = len(unresolved_rows)
    report["samples"]["unresolved_publications"] = [
        str(row.get("reply_tweet_id")) for row in unresolved_rows[:10]
    ]
    # 사유가 있어야 조치를 정할 수 있다. PUBLISHING은 전송 전 중단, PUBLISH_UNKNOWN은
    # 발행 여부 자체가 불명, DB_CONFIRM_FAIL은 발행됐을 수 있어 재발행 금지 대상이다.
    report["details"]["unresolved_publications"] = [
        {
            "reply_tweet_id": str(row.get("reply_tweet_id")),
            "skip_reason": row.get("skip_reason"),
            "created_at": row.get("created_at"),
        }
        for row in unresolved_rows[:10]
    ]

    # 상태 불일치와 response ID 중복은 중복 발행/캡 누락으로 이어지는 치명적 이상이다.
    if state_mismatch or duplicate_responses or stale_invalid_live:
        report["healthy"] = False
    return report
