"""
core/claude_gateway.py
========================
Claude Messages API 텍스트 호출 (DN2026_0129, X Reply Engine 유료 LLM 단계 전용).

- httpx 직접 호출 (requirements-reply.lock 불변, SDK 미도입)
- 모델 claude-sonnet-5-5 (platform.claude.com models/overview, 2026-11-30 조회)
- Sonnet 5.5 제약 (migration-guide, 2026-11-30 조회):
    temperature / top_p / top_k 전송 시 400 → 전송하지 않는다.
    prefill(마지막 assistant 턴) 400 → 사용하지 않는다.
    thinking 미지정 시 adaptive → between_tools + effort low로 최소화.
- 반환 dict는 core.gemini_gateway.call과 같은 키
  (+ usage, request_id, stop_reason, provider).

환경변수: ANTHROPIC_API_KEY (호출 시점 판독, 미설정 시 호출 없이 실패)
"""

from __future__ import annotations

import json
import logging
import os
import time

import httpx

VERSION = "1.0.0"  # DN2026_0129

logger = logging.getLogger(__name__)
# STD-SEC-01: 네트워크 로거는 WARNING 고정 (요청 헤더·URL 노출 방지)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"  # platform.claude.com api/versioning (latest, 2026-11-30 조회)
MODEL = "claude-sonnet-5-5"

# 단가 (USD per MTok) — platform.claude.com about-claude/pricing, 2026-11-30 조회
PRICE_IN = 2.0
PRICE_OUT = 10.0

# DN2026_0129 F4: 연결·쓰기·풀 10초, 읽기 60초 (비스트리밍 출력 대기).
# TOTAL_DEADLINE_SEC 경과 후에는 새 시도를 시작하지 않는다
# (진행 중 시도 포함 최악 약 190초, job timeout 45분 내).
TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)
TOTAL_DEADLINE_SEC = 120.0
MAX_ATTEMPTS = 3
BACKOFF_CAP_SEC = 8.0
RETRY_STATUS = {429, 500, 502, 503, 504, 529}
NO_RETRY_STATUS = {400, 401, 402, 403, 404, 413}

_transport: httpx.BaseTransport | None = None  # 테스트용 주입점 (MockTransport)


def estimate_cost_usd(usage: dict | None) -> float:
    usage = usage or {}
    tokens_in = int(usage.get("input_tokens") or 0)
    tokens_out = int(usage.get("output_tokens") or 0)
    return (tokens_in * PRICE_IN + tokens_out * PRICE_OUT) / 1_000_000


def _fail(error: str, *, api_calls: int = 0, attempts: list | None = None,
          fallback_value: str | None = None, **extra) -> dict:
    result = {
        "success": False, "text": fallback_value or "", "data": None, "model": MODEL,
        "key_used": "anthropic", "paid": True, "error": error, "api_calls": api_calls,
        "attempts": attempts or [], "usage": {}, "request_id": None, "stop_reason": None,
        "provider": "claude",
    }
    result.update(extra)
    return result


def _parse_json(text: str):
    clean = text.strip()
    if clean.startswith("```"):
        clean = clean.split("\n", 1)[-1]
    if clean.endswith("```"):
        clean = clean.rsplit("```", 1)[0]
    clean = clean.strip()
    try:
        return json.loads(clean)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (clean.find("["), clean.find("{")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    end = max(clean.rfind("]"), clean.rfind("}"))
    if end <= start:
        return None
    try:
        return json.loads(clean[start:end + 1])
    except json.JSONDecodeError:
        return None


def _retry_wait(response: httpx.Response | None, attempt: int) -> float:
    if response is not None:
        raw = response.headers.get("retry-after", "").strip()
        try:
            return min(BACKOFF_CAP_SEC, max(0.0, float(raw)))
        except ValueError:
            pass
    return min(BACKOFF_CAP_SEC, float(2 ** attempt))


def _is_spend_limit(response: httpx.Response) -> bool:
    # DN2026_0129 F5: 본문이 JSON·dict가 아니어도 예외를 내지 않는다.
    try:
        body = response.json()
        if not isinstance(body, dict):
            return False
        error = body.get("error")
        details = error.get("details") if isinstance(error, dict) else None
        code = details.get("error_code") if isinstance(details, dict) else None
        return code == "enforced_spend_limit_reached"
    except Exception:  # noqa: BLE001 — 판정 실패는 '한도 아님'으로 취급
        return False


def _parse_success(payload) -> tuple[str, dict, object]:
    """DN2026_0129 F5: 200 본문 → (text, usage, stop_reason). 형식 오류는 ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("payload not dict")
    content = payload.get("content")
    if not isinstance(content, list):
        raise ValueError("content not list")
    text = "".join(
        str(block.get("text", "")) for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()
    raw_usage = payload.get("usage")
    raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
    usage = {
        "input_tokens": raw_usage.get("input_tokens"),
        "output_tokens": raw_usage.get("output_tokens"),
    }
    return text, usage, payload.get("stop_reason")


def call(
    prompt: str,
    system_instruction: str = "",
    max_tokens: int = 1024,
    response_json: bool = False,
    fallback_value: str | None = None,
) -> dict:
    """Claude 텍스트 호출. temperature 계열 인자는 받지 않는다 (Sonnet 5.5 400).

    DN2026_0129 F5: 어떤 예외도 밖으로 내보내지 않고 실패 dict를 반환한다.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    try:
        return _call(api_key, prompt, system_instruction, max_tokens, response_json,
                     fallback_value)
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"
        if api_key:
            message = message.replace(api_key, "[REDACTED]")
        logger.error("[ClaudeGW] 예기치 않은 예외 → 실패 처리 error_type=%s", type(exc).__name__)
        return _fail(message, fallback_value=fallback_value)


def _call(api_key, prompt, system_instruction, max_tokens, response_json, fallback_value) -> dict:
    if not api_key:
        logger.warning("[ClaudeGW] ANTHROPIC_API_KEY 미설정 — 호출 스킵")
        return _fail("API 키 미설정", fallback_value=fallback_value)

    body: dict = {
        "model": MODEL,
        "max_tokens": int(max_tokens),
        "messages": [{"role": "user", "content": prompt}],
        "thinking": {"type": "between_tools"},
        "output_config": {"effort": "low"},
    }
    if system_instruction:
        body["system"] = system_instruction
    headers = {
        "Authorization": f"Bearer {api_key}",
        "anthropic-version": API_VERSION,
        "content-type": "application/json",
    }

    def _redact(text: str) -> str:
        return text.replace(api_key, "[REDACTED]")

    attempts: list[dict] = []
    api_calls = 0
    last_error = ""
    started = time.monotonic()
    with httpx.Client(timeout=TIMEOUT, transport=_transport) as client:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if attempt > 1 and time.monotonic() - started >= TOTAL_DEADLINE_SEC:
                last_error = last_error or "deadline"
                logger.warning("[ClaudeGW] 총 시간 상한 %ss 도달 — 추가 시도 중단",
                               TOTAL_DEADLINE_SEC)
                break
            response = None
            try:
                api_calls += 1
                response = client.post(API_URL, headers=headers, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = _redact(f"{type(exc).__name__}: {exc}")
                # sent=True·usage_received=False → 라우터가 예약 최악값으로 계상 (F4)
                attempts.append({"key": "anthropic", "model": MODEL, "status": None,
                                 "error_type": type(exc).__name__, "sent": True,
                                 "usage_received": False})
                logger.warning("[ClaudeGW] failure attempt=%s error_type=%s",
                               attempt, type(exc).__name__)
                if attempt < MAX_ATTEMPTS:
                    time.sleep(_retry_wait(None, attempt))
                continue

            status = response.status_code
            request_id = response.headers.get("request-id")
            attempt_row = {"key": "anthropic", "model": MODEL, "status": status,
                           "request_id": request_id, "sent": True, "usage_received": False}
            attempts.append(attempt_row)
            if status == 200:
                try:
                    text, usage, stop_reason = _parse_success(response.json())
                except Exception as exc:  # noqa: BLE001 — DN2026_0129 F5
                    last_error = _redact(f"invalid 200 body: {type(exc).__name__}")
                    logger.warning("[ClaudeGW] 200 응답 형식 오류 → 실패 처리 request_id=%s",
                                   request_id)
                    break
                attempt_row["usage_received"] = (
                    usage.get("input_tokens") is not None and usage.get("output_tokens") is not None
                )
                if stop_reason != "end_turn":
                    logger.warning("[ClaudeGW] stop_reason=%s → 실패 처리", stop_reason)
                    return _fail(f"stop_reason={stop_reason}", api_calls=api_calls,
                                 attempts=attempts, fallback_value=fallback_value,
                                 usage=usage, request_id=request_id, stop_reason=stop_reason)
                result = {
                    "success": True, "text": text, "data": None, "model": MODEL,
                    "key_used": "anthropic", "paid": True, "error": None,
                    "api_calls": api_calls, "attempts": attempts, "usage": usage,
                    "request_id": request_id, "stop_reason": stop_reason, "provider": "claude",
                }
                if response_json:
                    result["data"] = _parse_json(text)
                    if result["data"] is None:
                        logger.warning("[ClaudeGW] JSON 파싱 실패 (text는 유지)")
                logger.info("[ClaudeGW] 호출 성공 | model=%s attempt=%s len=%s",
                            MODEL, attempt, len(text))
                return result

            last_error = _redact(f"HTTP {status}: {response.text[:300]}")
            logger.warning("[ClaudeGW] failure attempt=%s status=%s request_id=%s",
                           attempt, status, request_id)
            if status == 429 and _is_spend_limit(response):
                logger.error("[ClaudeGW] 월 지출 한도 도달(spend limit) — 재시도 안 함")
                break
            if status in NO_RETRY_STATUS or status not in RETRY_STATUS:
                break
            if attempt < MAX_ATTEMPTS:
                time.sleep(_retry_wait(response, attempt))

    logger.error("[ClaudeGW] 호출 실패: %s", last_error[:200])
    return _fail(last_error, api_calls=api_calls, attempts=attempts,
                 fallback_value=fallback_value)
