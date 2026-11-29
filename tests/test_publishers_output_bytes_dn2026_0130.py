"""
tests/test_publishers_output_bytes_dn2026_0130.py
==================================================
DN2026_0130: ruff 전 레포 적용(E501 문자열 분할·Optional 표기) 후 publishers 출력 바이트 불변 고정.
골든 sha256은 수정 전 커밋 232d557 코드로 산출했다. 외부 API 호출 없음(gateway mock).
"""

from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

import core.gemini_gateway as gw
from publishers import kr_ai_formatter as ai
from publishers import kr_formatter as kf

MARKET = {
    "kospi": 2700.0, "kospi_chg_pct": 0.5, "kosdaq": 870.0, "kosdaq_chg_pct": -0.3,
    "samsung": 80000.0, "samsung_chg_pct": 1.2, "skhynix": 195000.0, "skhynix_chg_pct": -0.8,
    "krw_usd": 1380.0, "krw_usd_chg": -2.5, "us10y": 4.45, "us10y_chg": 0.02, "us2y": 4.85,
    "dxy": 104.1, "dxy_chg_pct": 0.1, "t10y2y": -0.40,
}
SIGNAL = {
    "market_signal": "주의", "signal_score": 1, "krw_regime": "WEAK",
    "foreign_pressure": "MEDIUM", "rate_burden": "MEDIUM", "yield_spread": "INVERTED",
}
SECTOR = [
    {"name": "반도체", "direction": "up", "chg_pct": 1.5, "ratio": 60},
    {"name": "2차전지", "direction": "down", "chg_pct": -1.2, "ratio": 40},
]

AI_GOLDEN = {
    "first_prompt": "f3389322700dd2336727a0e3a688ef367d865b617160814b92faca2ebf8df715",
    "retry_prompt": "c3bf7a76634373fdcb6d56df768d25025fde6bff9fc390c07817c948f7e6141a",
    "system": "6928b0d673f0ab1fd30715a684655b7d2434fcb8a1ced8d0c2744dc2b80605aa",
}
SIGNAL_GOLDEN = {
    "signal_공격_LOW": "241b1bb0aaf179b04a0229bd66055c0d45b35981fdca90043eacb13850d7391c",
    "signal_공격_MEDIUM": "49d48c155f88cfd1591a84c56338bb3c2a60a46754f005cf681b5ff9d8537a5b",
    "signal_공격_HIGH": "eebf20cf4278f5a6186e3adc471ab2e21e39d351445e6b4f94dd8288b4eebf91",
    "signal_중립_LOW": "468bbaf5891e8cdac88b90631c3a41b250250a0c0aa15cc4b9c75c99843fa0e2",
    "signal_중립_MEDIUM": "53632c75f66a0cbcc91fe976b44f8e68463be7b4ed83ba84c8afa10404ff5b5d",
    "signal_중립_HIGH": "85a3a3ec2d176d991104cae185ee5ae2dc456ed4ad18cadfe40a1d89fdea9c21",
    "signal_주의_LOW": "70b85d7eae2c31b41135bd16d24a9b1aa8f325c4fab1b94d514d55aa81801777",
    "signal_주의_MEDIUM": "935ecd4ca60aae7c062990e10392c9bfa74166443837ad85fde065e362c813c5",
    "signal_주의_HIGH": "116ad274adfe58732b40ebd980b82e0da454f550a86c7af7d041a5c452743be7",
    "signal_회피_LOW": "59f0d8a6ac2f3093b7b2669a28c5b5be06ccbdbff828bd578f9c6051b0e8894e",
    "signal_회피_MEDIUM": "7751e8688943786f560a1caf96d230c32a8dd8e34cf9f068dcf736cf99ba0039",
    "signal_회피_HIGH": "70e8d01d3c091c27810b1f9ae7fe7901d4cd00ea3413b95dd305c7cd7810e523",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_ai_thread_prompts_bytes_unchanged():
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:  # 1차: 길이 초과 → 재시도 프롬프트 경로
            return {"success": True, "text": "",
                    "data": {"tweet1": "A", "tweet2": "X" * 300, "tweet3": "C"}}
        return {"success": True, "text": "",
                "data": {"tweet1": "정상1", "tweet2": "정상2", "tweet3": "정상3"}}

    with patch.object(gw, "call", fake), patch.object(gw, "is_available", lambda: True):
        out = ai.generate_ai_thread(MARKET, SIGNAL, SECTOR)
    assert out == ["정상1", "정상2", "정상3"]
    assert _sha(calls[0]["prompt"]) == AI_GOLDEN["first_prompt"]
    assert _sha(calls[1]["prompt"]) == AI_GOLDEN["retry_prompt"]
    assert _sha(calls[0]["system_instruction"]) == AI_GOLDEN["system"]


@pytest.mark.parametrize("key", sorted(SIGNAL_GOLDEN))
def test_signal_tweet_bytes_unchanged(key):
    _, sig, fp = key.split("_")
    tweet = kf._format_signal_tweet(
        {"market_signal": sig, "foreign_pressure": fp, "rate_burden": "HIGH"}, "#KOSPI #국장"
    )
    assert _sha(tweet) == SIGNAL_GOLDEN[key]


def test_versions_dn2026_0130():
    assert ai.VERSION == "1.0.1"
    assert kf.VERSION == "1.1.1"
