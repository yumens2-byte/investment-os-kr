"""DN2026_0145 — 같은 대화·같은 작성자 누적 답글 상한 (날짜 무관)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import run_reply
from reply_engine import config, store
from reply_engine import filter as filter_mod
from reply_engine.policy import BLOCKED_STATES, DEFER_REASONS, encode_metadata
from tests.test_reply_sdk_integration import services  # noqa: F401 (fixture)

A, C = "222", "400"


def _tweet(tid="1", author=A, conv=C):
    return {"id": tid, "author_id": author, "conversation_id": conv}


def _published(tid, *, days=1, author=A, conv=C, **extra):
    return {
        "reply_tweet_id": tid, "author_id": author, "conversation_id": conv, "mode": "live",
        "responded": True, "response_tweet_id": f"9{tid}", "skip_reason": None,
        "response_text": f"이전 답글 {tid}", "error_message": None,
        "created_at": (datetime.now(UTC) - timedelta(days=days)).isoformat(), **extra,
    }


def _history(svc, *rows):
    svc.tables["kr_reply_history"] = list(rows)


def _row(svc, tid):
    return next(r for r in svc.tables["kr_reply_history"] if r["reply_tweet_id"] == tid)


def test_incident_third_reply_blocked_across_days(services):  # noqa: F811
    """12-22~23 실사고: 전날 2회 답한 상대의 새 댓글 → 발행·AI 호출·루트 조회 없이 종결."""
    _history(services, _published("301"), _published("302"))
    services.add_mention("500")
    result = run_reply.main()
    assert services.post_count == 0
    assert services.model_requests == []
    assert result["skip_reasons"]["AUTHOR_CONV_CAP"] == 1
    assert _row(services, "500")["skip_reason"] == "AUTHOR_CONV_CAP"
    # 종결: 다음 회차에 되살아나지 않는다.
    again = run_reply.main()
    assert again["recovered_failures"] == 0 and services.post_count == 0


def test_second_reply_still_allowed(services):  # noqa: F811
    _history(services, _published("301"))
    services.add_mention("500")
    assert run_reply.main()["actual_published"] == 1


@pytest.mark.parametrize("other", [{"conv": "401"}, {"author": "333"}])
def test_other_post_or_other_author_not_counted(services, other):  # noqa: F811
    _history(services, _published("301", **other), _published("302", **other))
    services.add_mention("500")
    assert run_reply.main()["actual_published"] == 1


def test_deferred_daily_cap_row_is_finalized_next_day(services):  # noqa: F811
    """전날 AUTHOR_CAP으로 보류된 댓글이 자정 이후 재시도로 발행되지 않는다."""
    original = datetime.now(UTC) - timedelta(hours=5)
    meta = encode_metadata({
        "id": "500", "text": "감사합니다", "created_at": original,
        "in_reply_to_user_id": "111", "_account_user_id": "111",
    })
    _history(services, _published("301"), _published("302"), _published(
        "500", responded=False, response_tweet_id=None, skip_reason="AUTHOR_CAP",
        comment_text="감사합니다", response_text="", error_message=meta,
        created_at=original.isoformat(),
    ))
    result = run_reply.main()
    assert result["recovered_failures"] == 1
    assert services.post_count == 0
    assert _row(services, "500")["skip_reason"] == "AUTHOR_CONV_CAP"


def test_lookup_failure_defers_and_never_publishes(services, monkeypatch):  # noqa: F811
    monkeypatch.setattr(store, "count_author_conv_responded_bulk", lambda _pairs: None)
    services.add_mention("500")
    run_reply.main()
    assert services.post_count == 0
    assert _row(services, "500")["skip_reason"] == "AUTHOR_CONV_UNVERIFIED"


def test_store_counts_all_days_and_unknown_states(services):  # noqa: F811
    unknown = {"responded": False, "response_tweet_id": None}
    _history(
        services, _published("301", days=40), _published("302", days=0),
        _published("303", skip_reason="PUBLISH_UNKNOWN", **unknown),
        _published("304", skip_reason="CLASS_NEGATIVE", **unknown),
        _published("305", author="333", conv="401"), _published("306", conv="401"),
    )
    got = store.count_author_conv_responded_bulk([(A, C), ("333", "401"), ("", C)])
    assert got == {(A, C): 3, ("333", "401"): 1}
    assert store.count_author_conv_responded_bulk([]) == {}


def test_store_failure_returns_none(monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "get_client", boom)
    assert store.count_author_conv_responded_bulk([(A, C)]) is None


def test_in_run_counter_and_release(monkeypatch):
    monkeypatch.setattr(filter_mod, "REPLY_AUTHOR_DAILY_CAP", 10)
    ctx = filter_mod.CapContext(bulk_ready=True, author_conv_total={(A, C): 1})
    assert filter_mod.check_and_admit(_tweet("1"), ctx) == (True, None)
    assert filter_mod.check_and_admit(_tweet("2"), ctx) == (False, "AUTHOR_CONV_CAP")
    filter_mod.release_admission(_tweet("1"), ctx)
    assert filter_mod.check_and_admit(_tweet("2"), ctx) == (True, None)


def test_facebook_path_unaffected():
    """caps 지정(FB) 호출은 누적 상한을 적용하지 않고, FB repo는 새 조회를 쓰지 않는다."""
    ctx = filter_mod.CapContext(bulk_ready=True, author_conv_total={(A, C): 99})
    caps = filter_mod.CapLimits(author_daily=5, conversation_daily=5)
    assert filter_mod.check_and_admit(_tweet(), ctx, caps=caps) == (True, None)
    assert "count_author_conv_responded_bulk" not in store._BINDABLE


def test_reason_contract():
    assert config.REPLY_AUTHOR_CONV_CAP == 2
    assert "AUTHOR_CONV_CAP" not in DEFER_REASONS | BLOCKED_STATES
    assert "AUTHOR_CONV_UNVERIFIED" in DEFER_REASONS
    assert max(map(len, ("AUTHOR_CONV_CAP", "AUTHOR_CONV_UNVERIFIED"))) <= 30  # varchar(30)
