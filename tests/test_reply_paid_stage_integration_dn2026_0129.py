"""DN2026_0129 F6: 유료 LLM 단계 run_reply 통합 + X 프롬프트 골든 (실호출 없음).

(i)   dry_run + PROVIDER=claude + Gemini 실패 → Claude 0회, PAID_DRY_RUN 기록
(ii)  shadow + Claude 성공 → 비용 계상분이 생성 직후 upsert_budget으로 즉시 저장 (F2)
(iii) X 분류·생성 프롬프트 sha256 골든 — af5f521 원본 코드로 계산한 값 (프롬프트 바이트 불변)
"""

from __future__ import annotations

import hashlib

import pytest

import run_reply
from reply_engine import classifier, generator, llm_router
from tests.test_reply_pipeline import _base_env, _install_x, _MemStore, _quiet

# af5f521 원본(core/gemini_gateway 직접 호출 시절)에서 아래 입력으로 계산한 프롬프트 sha256
X_CLASSIFIER_PROMPT_SHA256_AF5F521 = (
    "0abe2a366be10336d459eedb570de0c1ff68dd0002d10d23fb074b7b05f13faf"
)
X_GENERATOR_PROMPT_SHA256_AF5F521 = (
    "0d52ea5e98257a454ce352116ffd37f03eeda937309465c3a1a2170866fd703a"
)

CLAUDE_OK = {
    "success": True, "text": "", "data": [{"id": "100", "replies": ["매일 봐주셔서 고마워요"]}],
    "model": "claude-sonnet-5-5", "key_used": "anthropic", "paid": True, "error": None,
    "api_calls": 1, "attempts": [{"status": 200, "sent": True, "usage_received": True}],
    "usage": {"input_tokens": 3000, "output_tokens": 500}, "provider": "claude",
}


@pytest.fixture(autouse=True)
def _reset_router():
    llm_router.reset()
    yield
    llm_router.reset()


def _paid_run(monkeypatch, mode, provider="claude"):
    _base_env(monkeypatch, mode)
    monkeypatch.setenv("X_READ_COST_KRW", "5")
    monkeypatch.setenv("X_WRITE_COST_KRW", "21")
    monkeypatch.setenv("REPLY_LLM_USD_KRW", "1356.29")
    if provider:
        monkeypatch.setenv("REPLY_LLM_PAID_PROVIDER", provider)
    else:
        monkeypatch.delenv("REPLY_LLM_PAID_PROVIDER", raising=False)
    _quiet(monkeypatch)
    # 생성 1단계(무료) 실패 → 유료 단계 후보
    monkeypatch.setattr(
        generator, "gemini_call",
        lambda **_k: {"success": False, "data": None, "error": "429", "api_calls": 3,
                      "attempts": [{"key": "main", "status": 429}]},
    )
    claude_calls: list = []
    monkeypatch.setattr(
        generator, "claude_call",
        lambda *a, **k: claude_calls.append((a, k)) or dict(CLAUDE_OK),
    )
    monkeypatch.setattr(classifier, "claude_call",
                        lambda *a, **k: pytest.fail("classifier paid call not expected"))
    mem = _MemStore()
    mem.install(monkeypatch)
    published: list = []
    _install_x(monkeypatch, published)
    result = run_reply.main()
    return result, mem, claude_calls, published


def _paid_usage(result):
    return [u for u in result.get("model_usage", []) if u.get("stage") == "paid"]


def test_i_dry_run_blocks_claude(monkeypatch):
    result, mem, claude_calls, published = _paid_run(monkeypatch, "dry_run")
    assert result["success"] is True
    assert claude_calls == []
    reasons = {u.get("paid_skip_reason") for u in result["model_usage"]}
    assert "PAID_DRY_RUN" in reasons
    assert mem.budget_saved == [] and published == []  # dry_run은 DB·발행 없음


def test_ii_shadow_claude_cost_persisted_immediately(monkeypatch):
    base_result, base_mem, base_calls, _ = _paid_run(monkeypatch, "shadow", provider=None)
    assert base_calls == []
    baseline_saves = len(base_mem.budget_saved)
    llm_router.reset()

    result, mem, claude_calls, published = _paid_run(monkeypatch, "shadow")
    assert result["success"] is True and published == []  # shadow는 발행 없음
    assert len(claude_calls) == 1
    expected_krw = (3000 * 2.0 + 500 * 10.0) / 1e6 * 1356.29
    paid = _paid_usage(result)
    assert len(paid) == 1 and paid[0]["provider"] == "claude"
    assert paid[0]["cost_usd"] == pytest.approx(0.011)
    # F2: 생성 직후 추가 저장 1회 (기존 저장 지점 수 + 1). 첫 저장(생성 직후)에 이미
    #     유료 비용이 들어 있어야 한다 — 이후 단계에서 job이 죽어도 유실되지 않는다.
    assert len(mem.budget_saved) == baseline_saves + 1
    base_est = float(base_mem.budget_saved[-1]["est_cost_krw"])  # 무료 경로 최종 계상(읽기)
    assert float(mem.budget_saved[0]["est_cost_krw"]) == pytest.approx(base_est + expected_krw)
    assert float(mem.budget_saved[-1]["est_cost_krw"]) == pytest.approx(base_est + expected_krw)

def test_ii_router_state_reset_after_main(monkeypatch):
    _paid_run(monkeypatch, "shadow")
    assert llm_router._state["platform"] is None and llm_router._state["guard"] is None


def _capture(monkeypatch, module):
    prompts: list[str] = []
    monkeypatch.setattr(
        module, "gemini_call",
        lambda **k: prompts.append(k["prompt"]) or {"success": False, "error": "x"},
    )
    return prompts


def test_iii_x_classifier_prompt_golden(monkeypatch):
    prompts = _capture(monkeypatch, classifier)
    classifier.classify_batch([{"id": "9", "text": "광고 아님 www.example.com 들어와봐요",
                                "parent_text": "CPI 발표 정리", "foreign_thread": False}])
    assert len(prompts) == 1
    assert hashlib.sha256(prompts[0].encode()).hexdigest() == X_CLASSIFIER_PROMPT_SHA256_AF5F521


def test_iii_x_generator_prompt_golden(monkeypatch):
    prompts = _capture(monkeypatch, generator)
    generator.generate_batch([{"id": "1", "text": "오늘 지표 정리 감사합니다",
                               "parent_text": "CPI 발표 정리", "label": "POSITIVE",
                               "_account_user_id": "111", "_preserve_subject": True}])
    assert len(prompts) == 1
    assert hashlib.sha256(prompts[0].encode()).hexdigest() == X_GENERATOR_PROMPT_SHA256_AF5F521
