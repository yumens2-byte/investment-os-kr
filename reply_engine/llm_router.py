"""
reply_engine/llm_router.py
============================
DN2026_0129: X Reply Engine LLM 호출 단일 진입점 (STD-PROC-13).

1단계: Gemini 무료 키 (호출부 kwargs 그대로 — allow_paid=False, 프롬프트 바이트 불변)
2단계: 무료 실패 시에만 REPLY_LLM_PAID_PROVIDER로 1개 선택
         off        → 현행 실패 경로 (기본값)
         gemini_pay → GEMINI_API_SUB_PAY_KEY만 (gemini_gateway.call paid_only=True)
         claude     → core.claude_gateway (claude-sonnet-5-5)
       진입 조건: configure(platform="x", mode!=dry_run) 완료 · 호출 platform == "x" ·
                  1단계 마지막 시도가 400/422 아님 ·
                  provider != off · REPLY_LLM_USD_KRW 설정 · 예산 cost 모드 · 예약 비용이 예산 이내
       유료 provider 연쇄 시도 없음. 유료 실패 시 호출부 기존 실패 경로.

FB 경로(run_fb_reply.py)는 configure를 호출하지 않으므로 항상 1단계만 사용한다.

G4 리뷰 반영 (DN2026_0129):
  F1 dry_run은 예산이 DB에 저장되지 않으므로 유료 단계 금지 (PAID_DRY_RUN).
  F3 입력 토큰 예약 = 프롬프트 UTF-8 바이트 수 (보수 상한).
  F4 요청을 보냈으나 usage를 못 받은 시도마다 예약 최악값을 계상 (과대 계상 방향).
  F7 결정적 오류는 1단계 마지막 시도 기준으로 판정.
"""

from __future__ import annotations

import logging

from core.claude_gateway import MAX_ATTEMPTS as CLAUDE_MAX_ATTEMPTS
from reply_engine.config import get_llm_usd_krw, get_paid_provider

VERSION = "1.0.0"  # DN2026_0129

logger = logging.getLogger(__name__)

# 유료 단가 (USD per MTok)
#   gemini-2.5-flash-lite 유료: ai.google.dev/gemini-api/docs/pricing
#     (2026-11-30 조회, 출력 단가는 thinking 포함)
#   claude-sonnet-5-5: core.claude_gateway.PRICE_IN / PRICE_OUT
GEMINI_PAY_PRICE_IN = 0.10
GEMINI_PAY_PRICE_OUT = 0.40
CLAUDE_EXTRA_MAX_TOKENS = 512  # thinking(between_tools) 여유분

DETERMINISTIC_STATUS = {400, 422}

_state: dict = {"platform": None, "guard": None, "mode": "dry_run"}


def configure(platform: str, guard, mode: str = "dry_run") -> None:
    """run_reply.py가 BudgetGuard 생성 직후 호출한다 (X 전용). mode 기본값은 안전 쪽 dry_run."""
    _state["platform"] = platform
    _state["guard"] = guard
    _state["mode"] = mode


def reset() -> None:
    _state["platform"] = None
    _state["guard"] = None
    _state["mode"] = "dry_run"


def _with(result: dict, **fields) -> dict:
    merged = dict(result)
    merged.update(fields)
    return merged


def _deterministic(result: dict) -> bool:
    """F7: 마지막 시도가 400/422면 결정적 오류 (키 1개의 400만으로 차단하지 않음)."""
    attempts = [a for a in result.get("attempts") or [] if isinstance(a, dict)]
    return bool(attempts) and attempts[-1].get("status") in DETERMINISTIC_STATUS


def _prices(provider: str) -> tuple[float, float]:
    if provider == "claude":
        from core import claude_gateway
        return claude_gateway.PRICE_IN, claude_gateway.PRICE_OUT
    return GEMINI_PAY_PRICE_IN, GEMINI_PAY_PRICE_OUT


def _actual_cost_usd(provider: str, result: dict, reserve_usd: float) -> float:
    """usage 기반 실비 + usage를 못 받은 발송 시도 × 예약 최악값 (F4, 과대 계상 방향)."""
    usage = result.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    price_in, price_out = _prices(provider)
    if provider == "claude":
        tokens_in, tokens_out = usage.get("input_tokens"), usage.get("output_tokens")
        attempts = [a for a in result.get("attempts") or [] if isinstance(a, dict)]
        unbilled = sum(1 for a in attempts if a.get("sent") and not a.get("usage_received"))
    else:
        tokens_in = usage.get("prompt_token_count")
        total = usage.get("total_token_count")
        tokens_out = (total - tokens_in) if (total is not None and tokens_in is not None) else None
        unbilled = 0
    calls = int(result.get("api_calls", 0) or 0)
    if tokens_in is None or tokens_out is None:
        if provider == "claude":
            return reserve_usd * max(unbilled, 1 if calls > 0 else 0)
        return reserve_usd if calls > 0 else 0.0
    measured = (int(tokens_in) * price_in + max(0, int(tokens_out)) * price_out) / 1_000_000
    return measured + reserve_usd * unbilled


def call(*, gemini_fn, claude_fn, platform: str = "x", **kwargs) -> dict:
    first = gemini_fn(**kwargs)
    base = {"stage": "free", "provider": "gemini", "cost_usd": 0.0, "claude_calls": 0,
            "paid_skip_reason": None}
    if first.get("success"):
        return _with(first, **base)

    guard = _state["guard"]
    reason = None
    provider = get_paid_provider()
    usd_krw = get_llm_usd_krw()
    if _state["platform"] != "x" or platform != "x" or guard is None:
        reason = "PAID_NOT_CONFIGURED"
    elif _state["mode"] not in ("shadow", "live"):
        reason = "PAID_DRY_RUN"  # F1: dry_run은 예산 미영속 → 유료 금지
    elif _deterministic(first):
        reason = "PAID_DETERMINISTIC_ERROR"
    elif provider == "off":
        reason = "PAID_OFF"
    elif usd_krw is None:
        reason = "PAID_COST_UNCONFIGURED"
    elif not getattr(guard, "cost_mode", False):
        reason = "PAID_BUDGET_UNTRACKED"

    prompt = str(kwargs.get("prompt", ""))
    max_tokens = int(kwargs.get("max_tokens", 1024))
    paid_max_tokens = max_tokens + CLAUDE_EXTRA_MAX_TOKENS if provider == "claude" else max_tokens
    reserve_usd = 0.0
    if reason is None:
        price_in, price_out = _prices(provider)
        # F3: 입력 토큰 상한을 UTF-8 바이트 수로 잡는다 (한국어 1자=3바이트, 보수 상한).
        #     토크나이저 기준 상한 여부는 확인 필요 (platform.claude.com token counting).
        system = str(kwargs.get("system_instruction", "") or "")
        input_upper = len(prompt.encode("utf-8")) + len(system.encode("utf-8"))  # R6-02 B-5
        reserve_usd = (input_upper * price_in + paid_max_tokens * price_out) / 1_000_000
        # R6-02 B-2: usage 미수신 시도마다 예약액을 계상하므로(_actual_cost_usd)
        #   판정도 최대 시도 수 기준.
        attempts_cap = CLAUDE_MAX_ATTEMPTS if provider == "claude" else 1
        if not guard.can_spend_krw(reserve_usd * attempts_cap * usd_krw):
            reason = "PAID_BUDGET_EXCEEDED"

    if reason is not None:
        if reason in ("PAID_COST_UNCONFIGURED", "PAID_BUDGET_UNTRACKED", "PAID_BUDGET_EXCEEDED"):
            # R6-02 B-4 (STD-OBS-03): provider를 켰는데 설정·예산으로 막힌 경우는 WARNING
            logger.warning("[LLMRouter] 유료 단계 차단: %s (provider=%s)", reason, provider)
        elif reason != "PAID_NOT_CONFIGURED":
            logger.info("[LLMRouter] 유료 단계 미진입: %s (provider=%s)", reason, provider)
        return _with(first, **{**base, "paid_skip_reason": reason})

    logger.warning("[LLMRouter] 무료 키 실패 → 유료 단계 진입 provider=%s reserve=$%.5f",
                   provider, reserve_usd)
    if provider == "gemini_pay":
        second = gemini_fn(**{**kwargs, "allow_paid": True, "paid_only": True})
        gemini_calls = int(first.get("api_calls", 0) or 0) + int(second.get("api_calls", 0) or 0)
        claude_calls = 0
    else:
        second = claude_fn(
            prompt,
            system_instruction=str(kwargs.get("system_instruction", "") or ""),
            max_tokens=paid_max_tokens,
            response_json=bool(kwargs.get("response_json", False)),
        )
        gemini_calls = int(first.get("api_calls", 0) or 0)
        claude_calls = int(second.get("api_calls", 0) or 0)

    cost_usd = _actual_cost_usd(provider, second, reserve_usd)
    if cost_usd > 0:
        guard.record_llm_cost(cost_usd * usd_krw)
    attempts = list(first.get("attempts") or []) + list(second.get("attempts") or [])
    logger.info("[LLMRouter] 유료 단계 결과 provider=%s success=%s cost=$%.5f",
                provider, bool(second.get("success")), cost_usd)
    return _with(second, stage="paid", provider=provider, cost_usd=round(cost_usd, 6),
                 claude_calls=claude_calls, paid_skip_reason=None,
                 api_calls=gemini_calls, attempts=attempts)
