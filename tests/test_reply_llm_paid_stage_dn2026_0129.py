"""DN2026_0129: 유료 LLM 단계 (무료 실패 시 off|claude|gemini_pay 1개). 실호출 없음."""

from __future__ import annotations

import json

import httpx
import pytest

import core.claude_gateway as cg
import core.gemini_gateway as gw
from reply_engine import budget as budget_mod
from reply_engine import classifier, config, generator, llm_router

FREE_FAIL = {"success": False, "text": "", "data": None, "error": "429",
             "api_calls": 3, "attempts": [{"key": "main", "status": 429}]}
OK_JSON = [{"id": "1", "replies": ["좋게 봐주셔서 고마워요"]}]


def _row(est=0.0):
    return {"read_calls": 0, "write_calls": 0, "gemini_calls": 0, "est_cost_krw": est}


def _cost_guard(est=0.0, limit=1000.0):
    return budget_mod.BudgetGuard(_row(est), costs=(5.0, 21.0), limit_krw=limit)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("REPLY_LLM_PAID_PROVIDER", "REPLY_LLM_USD_KRW", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cg.time, "sleep", lambda *_: None)
    llm_router.reset()
    yield
    llm_router.reset()
    cg._transport = None


class _Recorder:
    def __init__(self, *results):
        self.calls, self.results = [], list(results)

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def _paid_env(monkeypatch, provider):
    monkeypatch.setenv("REPLY_LLM_PAID_PROVIDER", provider)
    monkeypatch.setenv("REPLY_LLM_USD_KRW", "1356.29")


# ── router ────────────────────────────────────────────────────────
def test_default_off_no_second_call():
    llm_router.configure(platform="x", guard=_cost_guard(), mode="shadow")
    gem, cla = _Recorder(FREE_FAIL), _Recorder({"success": True})
    r = llm_router.call(gemini_fn=gem, claude_fn=cla, prompt="p", max_tokens=100)
    assert len(gem.calls) == 1 and not cla.calls
    assert r["paid_skip_reason"] == "PAID_OFF" and r["stage"] == "free"


def test_free_success_untouched_kwargs(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard(), mode="shadow")
    gem = _Recorder({"success": True, "data": OK_JSON, "api_calls": 1})
    kwargs = {"prompt": "p", "model": "flash-lite", "max_tokens": 100,
              "temperature": 0.1, "response_json": True, "allow_paid": False}
    r = llm_router.call(gemini_fn=gem, claude_fn=_Recorder({}), **kwargs)
    assert gem.calls[0][1] == kwargs and r["provider"] == "gemini" and r["stage"] == "free"


def test_deterministic_400_not_escalated(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard(), mode="shadow")
    bad = {**FREE_FAIL, "attempts": [{"key": "main", "status": 400}]}
    cla = _Recorder({"success": True})
    r = llm_router.call(gemini_fn=_Recorder(bad), claude_fn=cla, prompt="p", max_tokens=10)
    assert not cla.calls and r["paid_skip_reason"] == "PAID_DETERMINISTIC_ERROR"


def test_claude_selected_success_and_cost(monkeypatch):
    _paid_env(monkeypatch, "claude")
    guard = _cost_guard(est=100.0)
    llm_router.configure(platform="x", guard=guard, mode="shadow")
    cla = _Recorder({"success": True, "data": OK_JSON, "api_calls": 1, "provider": "claude",
                     "usage": {"input_tokens": 1000, "output_tokens": 200}, "attempts": []})
    r = llm_router.call(gemini_fn=_Recorder(FREE_FAIL), claude_fn=cla, prompt="p" * 10,
                        max_tokens=300, temperature=0.75, response_json=True, allow_paid=False)
    args, kwargs = cla.calls[0]
    assert args == ("p" * 10,) and kwargs["max_tokens"] == 812 and kwargs["response_json"] is True
    assert "temperature" not in kwargs
    assert r["stage"] == "paid" and r["provider"] == "claude" and r["claude_calls"] == 1
    assert r["api_calls"] == 3  # gemini 호출 수만 (record_gemini 의미 유지)
    expected_usd = (1000 * 2.0 + 200 * 10.0) / 1e6
    assert r["cost_usd"] == pytest.approx(expected_usd)
    assert guard.row["est_cost_krw"] == pytest.approx(100.0 + expected_usd * 1356.29)


def test_gemini_pay_passes_paid_only(monkeypatch):
    _paid_env(monkeypatch, "gemini_pay")
    guard = _cost_guard()
    llm_router.configure(platform="x", guard=guard, mode="shadow")
    paid = {"success": True, "data": OK_JSON, "api_calls": 1, "paid": True,
            "usage": {"prompt_token_count": 1000, "total_token_count": 1300}}
    gem = _Recorder(FREE_FAIL, paid)
    r = llm_router.call(gemini_fn=gem, claude_fn=_Recorder({}), prompt="p",
                        max_tokens=100, allow_paid=False)
    assert gem.calls[0][1]["allow_paid"] is False and "paid_only" not in gem.calls[0][1]
    assert gem.calls[1][1]["allow_paid"] is True and gem.calls[1][1]["paid_only"] is True
    assert r["provider"] == "gemini_pay" and r["api_calls"] == 4
    assert r["cost_usd"] == pytest.approx((1000 * 0.10 + 300 * 0.40) / 1e6)


@pytest.mark.parametrize("case,reason", [
    ("budget", "PAID_BUDGET_EXCEEDED"), ("fx", "PAID_COST_UNCONFIGURED"),
    ("count", "PAID_BUDGET_UNTRACKED"), ("unconfigured", "PAID_NOT_CONFIGURED"),
    ("facebook", "PAID_NOT_CONFIGURED"),
])
def test_paid_stage_blocked(monkeypatch, case, reason):
    _paid_env(monkeypatch, "claude")
    guard = _cost_guard()
    platform = "x"
    if case == "budget":
        guard = _cost_guard(est=999.99)
    elif case == "fx":
        monkeypatch.delenv("REPLY_LLM_USD_KRW")
    elif case == "count":
        guard = budget_mod.BudgetGuard(_row(), costs=(None, None), limit_krw=1000.0)
    elif case == "facebook":
        platform = "facebook"
    if case != "unconfigured":
        llm_router.configure(platform="x", guard=guard, mode="shadow")
    cla = _Recorder({"success": True})
    r = llm_router.call(gemini_fn=_Recorder(FREE_FAIL), claude_fn=cla, platform=platform,
                        prompt="p" * 3000, max_tokens=900)
    assert not cla.calls and r["paid_skip_reason"] == reason


def test_generator_facebook_never_paid(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard(), mode="shadow")
    monkeypatch.setattr(generator, "gemini_call", lambda **_k: dict(FREE_FAIL))
    monkeypatch.setattr(generator, "claude_call", lambda *a, **k: pytest.fail("paid on FB"))
    batch = generator.generate_batch([{"id": "1", "text": "정리 감사합니다", "label": "POSITIVE"}],
                                     platform="facebook")
    assert batch.sources["1"] == "TEMPLATE_FALLBACK"


def test_generator_x_claude_path(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard(), mode="shadow")
    monkeypatch.setattr(generator, "gemini_call", lambda **_k: dict(FREE_FAIL))
    monkeypatch.setattr(generator, "claude_call", lambda *a, **k: {
        "success": True, "data": OK_JSON, "api_calls": 1, "provider": "claude",
        "usage": {"input_tokens": 10, "output_tokens": 10}})
    batch = generator.generate_batch([{"id": "1", "text": "정리 감사합니다", "label": "POSITIVE"}])
    assert batch.sources["1"] == "AI" and batch.usage[0]["provider"] == "claude"
    assert batch.usage[0]["stage"] == "paid" and batch.usage[0]["claude_calls"] == 1


def test_classifier_default_off_single_call(monkeypatch):
    calls = []
    monkeypatch.setattr(classifier, "gemini_call", lambda **k: calls.append(k) or dict(FREE_FAIL))
    labels = classifier.classify_batch([{"id": "9", "text": "음 글쎄 ㅋㅋ 흠", "parent_text": ""}])
    assert len(calls) <= 1 and labels["9"] == "AMBIGUOUS"
    if calls:
        assert calls[0]["allow_paid"] is False and "paid_only" not in calls[0]


# ── config ────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,expected", [
    ("", "off"), ("CLAUDE", "claude"), (" gemini_pay ", "gemini_pay"),
    ("true", "off"), ("on", "off"),
])
def test_paid_provider_parser(monkeypatch, raw, expected):
    monkeypatch.setenv("REPLY_LLM_PAID_PROVIDER", raw)
    assert config.get_paid_provider() == expected


@pytest.mark.parametrize("raw,expected", [("", None), ("abc", None), ("0", None), ("-1", None),
                                          ("135.6", None), ("inf", None), ("nan", None),
                                          ("50000", None),
                                          ("1356.29", 1356.29)])
def test_usd_krw_parser(monkeypatch, raw, expected):
    monkeypatch.setenv("REPLY_LLM_USD_KRW", raw)
    assert config.get_llm_usd_krw() == expected


# ── gemini paid_only ──────────────────────────────────────────────
def test_gemini_paid_only_filters_keys(monkeypatch):
    monkeypatch.setattr(gw, "_build_keys", lambda: [("main", "k1", False), ("pay", "k4", True)])
    used = []

    class _Models:
        def generate_content(self, **_k):
            raise RuntimeError("503 unavailable")

    class _Client:
        models = _Models()

    monkeypatch.setattr(gw, "_get_client", lambda key: used.append(key) or _Client())
    monkeypatch.setattr(gw.time, "sleep", lambda *_: None)
    gw.call("p", allow_paid=True, paid_only=True, max_api_calls=1)
    assert used == ["k4"]
    used.clear()
    assert gw.call("p", allow_paid=False, paid_only=True)["error"] == "API 키 미설정"
    assert used == []


# ── claude gateway (MockTransport) ────────────────────────────────
def _mock(handler):
    cg._transport = httpx.MockTransport(handler)


def _ok_body(text='[{"id": "1"}]', stop="end_turn"):
    return {"content": [{"type": "thinking", "thinking": "", "signature": "s"},
                        {"type": "text", "text": text}],
            "stop_reason": stop, "usage": {"input_tokens": 50, "output_tokens": 20}}


def test_claude_request_shape(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    seen = {}

    def handler(request):
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body(), headers={"request-id": "req_1"})

    _mock(handler)
    r = cg.call("hello", max_tokens=300, response_json=True)
    body = seen["body"]
    assert seen["headers"]["authorization"] == "Bearer sk-test-secret"
    assert seen["headers"]["anthropic-version"] == "2026-10-21"
    assert body["model"] == "claude-sonnet-5-5" and body["max_tokens"] == 300
    assert body["thinking"] == {"type": "between_tools"}
    assert body["output_config"] == {"effort": "low"}
    assert not {"temperature", "top_p", "top_k", "system"} & set(body)
    assert body["messages"] == [{"role": "user", "content": "hello"}]
    assert r["success"] and r["data"] == [{"id": "1"}] and r["text"] == '[{"id": "1"}]'
    assert r["request_id"] == "req_1" and r["usage"] == {"input_tokens": 50, "output_tokens": 20}
    assert cg.estimate_cost_usd(r["usage"]) == pytest.approx((50 * 2 + 20 * 10) / 1e6)


def test_claude_missing_key_no_call():
    _mock(lambda request: pytest.fail("network call without key"))
    r = cg.call("p")
    assert not r["success"] and r["api_calls"] == 0


def test_claude_529_retried(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    statuses = [529, 529]

    def handler(request):
        if statuses:
            return httpx.Response(statuses.pop(0), json={"error": {"type": "overloaded_error"}})
        return httpx.Response(200, json=_ok_body())

    _mock(handler)
    r = cg.call("p")
    assert r["success"] and r["api_calls"] == 3


@pytest.mark.parametrize("status,body", [
    (400, {"error": {"type": "invalid_request_error"}}),
    (429, {"error": {"type": "rate_limit_error",
                     "details": {"error_code": "enforced_spend_limit_reached"}}}),
])
def test_claude_not_retried(monkeypatch, status, body):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    count = []
    _mock(lambda request: count.append(1) or httpx.Response(status, json=body))
    r = cg.call("p")
    assert not r["success"] and len(count) == 1


def test_claude_max_tokens_stop_is_failure(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _mock(lambda request: httpx.Response(200, json=_ok_body(stop="max_tokens")))
    r = cg.call("p", response_json=True)
    assert not r["success"] and r["stop_reason"] == "max_tokens"


def test_claude_json_fence_and_embedded(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    _mock(lambda request: httpx.Response(200, json=_ok_body('결과:\n[{"id": "2"}]\n끝')))
    assert cg.call("p", response_json=True)["data"] == [{"id": "2"}]


def test_claude_key_redacted(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-very-secret")
    _mock(lambda request: httpx.Response(401, text="bad key sk-very-secret"))
    r = cg.call("p")
    assert "sk-very-secret" not in r["error"] and "[REDACTED]" in r["error"]


def test_budget_helpers():
    guard = _cost_guard(est=990.0)
    assert guard.can_spend_krw(10.0) and not guard.can_spend_krw(10.01)
    guard.record_llm_cost(5.5)
    assert guard.row["est_cost_krw"] == pytest.approx(995.5)
    count_guard = budget_mod.BudgetGuard(_row(), costs=(None, None), limit_krw=1000.0)
    assert not count_guard.can_spend_krw(0.0)


# ── G4 리뷰 반영 (F1·F3·F4·F5·F7) ────────────────────────────────
def test_f1_dry_run_blocks_paid_stage(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard(), mode="dry_run")
    cla = _Recorder({"success": True})
    r = llm_router.call(gemini_fn=_Recorder(FREE_FAIL), claude_fn=cla, prompt="p", max_tokens=10)
    assert not cla.calls and r["paid_skip_reason"] == "PAID_DRY_RUN"


def test_f1_configure_default_mode_is_dry_run(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard())
    cla = _Recorder({"success": True})
    r = llm_router.call(gemini_fn=_Recorder(FREE_FAIL), claude_fn=cla, prompt="p", max_tokens=10)
    assert not cla.calls and r["paid_skip_reason"] == "PAID_DRY_RUN"


def test_f3_reserve_uses_utf8_bytes(monkeypatch):
    _paid_env(monkeypatch, "claude")
    prompt = "가" * 1000  # 1000자 = 3000바이트
    # 예약 = (3000*2 + (10+512)*10)/1e6 * 1356.29 ≈ 15.22원 → 한도 15원이면 차단
    llm_router.configure(platform="x", guard=_cost_guard(limit=15.0), mode="shadow")
    cla = _Recorder({"success": True})
    r = llm_router.call(gemini_fn=_Recorder(FREE_FAIL), claude_fn=cla, prompt=prompt,
                        max_tokens=10)
    assert not cla.calls and r["paid_skip_reason"] == "PAID_BUDGET_EXCEEDED"


def test_f4_unbilled_attempts_charged_at_reserve(monkeypatch):
    _paid_env(monkeypatch, "claude")
    guard = _cost_guard()
    llm_router.configure(platform="x", guard=guard, mode="shadow")
    second = {"success": True, "data": OK_JSON, "api_calls": 3,
              "usage": {"input_tokens": 100, "output_tokens": 10},
              "attempts": [{"status": None, "sent": True, "usage_received": False},
                           {"status": 529, "sent": True, "usage_received": False},
                           {"status": 200, "sent": True, "usage_received": True}]}
    r = llm_router.call(gemini_fn=_Recorder(FREE_FAIL), claude_fn=_Recorder(second),
                        prompt="p", max_tokens=10)
    reserve = (1 * 2.0 + 522 * 10.0) / 1e6
    measured = (100 * 2.0 + 10 * 10.0) / 1e6
    assert r["cost_usd"] == pytest.approx(round(measured + 2 * reserve, 6))
    assert guard.row["est_cost_krw"] == pytest.approx((measured + 2 * reserve) * 1356.29)


def test_f4_timeout_config():
    assert cg.TIMEOUT.connect == 10.0 and cg.TIMEOUT.read == 60.0
    assert cg.TIMEOUT.write == 10.0 and cg.TIMEOUT.pool == 10.0
    assert cg.TOTAL_DEADLINE_SEC == 120.0


def test_f4_total_deadline_stops_retries(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    monkeypatch.setattr(cg, "TOTAL_DEADLINE_SEC", 0.0)  # 1회 시도 후 즉시 상한 도달
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(529, json={"error": {"type": "overloaded_error"}})

    _mock(handler)
    r = cg.call("p")
    assert not r["success"] and len(calls) == 1
    assert r["attempts"][0]["sent"] and not r["attempts"][0]["usage_received"]


@pytest.mark.parametrize("payload", [
    "not-json", '["list"]', '{"content": null, "stop_reason": "end_turn"}',
    '{"content": "text", "stop_reason": "end_turn"}',
])
def test_f5_malformed_200_returns_failure(monkeypatch, payload):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    _mock(lambda request: httpx.Response(200, content=payload.encode()))
    r = cg.call("p", response_json=True)
    assert r["success"] is False and "sk-test-secret" not in str(r)


def test_f5_spend_limit_non_dict_body(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, content=b'["x"]')

    _mock(handler)
    r = cg.call("p")
    assert r["success"] is False and len(calls) == 3  # 한도 아님 → 일반 429 재시도


def test_f5_unexpected_exception_contained(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")

    def boom(*_a, **_k):
        raise RuntimeError("boom sk-test-secret")

    monkeypatch.setattr(cg, "_call", boom)
    r = cg.call("p")
    assert r["success"] is False and "sk-test-secret" not in r["error"]


def test_f7_deterministic_uses_last_attempt(monkeypatch):
    _paid_env(monkeypatch, "claude")
    llm_router.configure(platform="x", guard=_cost_guard(), mode="shadow")
    mixed = {**FREE_FAIL, "attempts": [{"key": "main", "status": 400},
                                       {"key": "sub", "status": 429}]}
    cla = _Recorder({"success": True, "data": OK_JSON, "api_calls": 1,
                     "usage": {"input_tokens": 1, "output_tokens": 1}, "attempts": []})
    r = llm_router.call(gemini_fn=_Recorder(mixed), claude_fn=cla, prompt="p", max_tokens=10)
    assert len(cla.calls) == 1 and r["stage"] == "paid"


def test_r6_02_b2_claude_budget_check_uses_max_attempts(monkeypatch):
    """R6-02 B-2: claude 예약 판정은 최대 시도 수 × 예약액 기준이어야 한다."""
    from core import claude_gateway
    from reply_engine import llm_router

    monkeypatch.setenv("REPLY_LLM_PAID_PROVIDER", "claude")
    monkeypatch.setenv("REPLY_LLM_USD_KRW", "1356.29")
    seen = []

    class _Guard:
        cost_mode = True

        def can_spend_krw(self, krw):
            seen.append(krw)
            return False

        def record_llm_cost(self, krw):
            raise AssertionError("not reached")

    llm_router.configure(platform="x", guard=_Guard(), mode="shadow")
    try:
        result = llm_router.call(
            gemini_fn=lambda **_k: {
                "success": False, "attempts": [{"status": 429}], "api_calls": 1,
            },
            claude_fn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no call")),
            platform="x", prompt="가" * 100, max_tokens=100,
        )
    finally:
        llm_router.reset()
    reserve_usd = (300 * 2.0 + (100 + llm_router.CLAUDE_EXTRA_MAX_TOKENS) * 10.0) / 1_000_000
    assert result["paid_skip_reason"] == "PAID_BUDGET_EXCEEDED"
    assert abs(seen[0] - reserve_usd * claude_gateway.MAX_ATTEMPTS * 1356.29) < 1e-9
