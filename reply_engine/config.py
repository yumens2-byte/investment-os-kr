"""
reply_engine/config.py
========================
X Reply Engine 설정 상수 (config/settings.py 무수정 원칙 — 독립 관리).

환경변수 (GitHub Variables → workflow env):
  REPLY_ENABLED     — 'true'가 아니면 파이프라인 즉시 종료 (긴급 정지 스위치)
  REPLY_MODE        — dry_run | shadow | live (인식 불가 값은 dry_run으로 강등)
  DAILY_BUDGET_KRW  — 일일 비용 상한 (기본 1000)
  X_READ_COST_KRW   — X 읽기 1콜 단가 (미설정 시 count 모드 fallback)
  X_WRITE_COST_KRW  — X 쓰기 1콜 단가 (미설정 시 count 모드 fallback)
  REPLY_DAILY_CAP   — 일일 답글 상한 (기본 8, 운영값은 GitHub Variables로 관리)

v1.0.6 (2026-08-27): 정책 상수 원복 — 운영 상한 변경은 코드가 아닌
  GitHub Variables(REPLY_DAILY_CAP)로 관리 (테스트 게이트 6건 실패 원인 해소).
  FALLBACK 상수는 단가 미설정 시 비상 보수 경로이므로 저상한(16/5) 유지.

v1.1.0 (2026-08-30, R-3): 멘션 수집 상한을 API 하한 5 → 상한 100으로 상향.
  읽기 콜 수는 max_results와 무관하게 1콜이므로 예산 영향 0.
  실측(08-30 artifact) collected=5 = 상한 포화 → 초과분이 커서 전진으로 영구 소실.
  범위 밖 변수 오입력이 X API 400을 유발하지 않도록 env_int_clamped 도입.
v1.2.0 (2026-08-30, R-9): REPLY_NON_KR_LATIN_THRESHOLD 신설.
  외국어 댓글에 AI가 의도를 지어낸 답글을 발행한 라이브 사고 대응.
  차단이 아니라 '정형 문구 전환' 임계로 사용한다 (마스터 확정 C안).
v1.3.0 (2026-08-30, R-10/B): env_bool 헬퍼 신설.
  R-10 — REPLY_CURSOR_STALE_WARN_HOURS (커서 정체 경고 임계).
  B안  — REPLY_FOREIGN_THREAD_ENABLED / _RUN_CAP (타인 스레드 저상한 허용).

v1.4.0 (2026-09-04, R-11): REPLY_RETRY_WINDOW_HOURS 신설 (발행 실패 재시도 창).
v1.5.0 (2026-09-10): 회당 발행 상한을 추가하고 운영 상한을 유효 범위로 제한.
v2.1.0 (2026-10-07, FB-1): is_enabled(var=) / get_mode(var=) 키워드 인자 추가.
  기본값은 REPLY_ENABLED / REPLY_MODE 그대로이며, Facebook은 FACE_REPLY_* 변수로
  같은 엄격 판독 규칙(정확히 'true', 인식 불가 모드는 dry_run 강등)을 재사용한다.
v2.2.0 (2026-10-28): REPLY_MAX_LENGTH_LONG / REPLY_LONG_COMMENT_CHARS 신설 (긴 의견 답글 상한).
v2.3.0 (2026-11-06, DN2026_0100): REPLY_FOREIGN_THREAD_DAILY_CAP, get_read_resource_cost()
  (X_READ_RESOURCE_COST_KRW, 읽기 리소스 단위 계상) 신설.
v2.4.0 (2026-11-30, DN2026_0129): get_paid_provider()
  (REPLY_LLM_PAID_PROVIDER = off|claude|gemini_pay, 미등록·그 외 값 off),
  get_llm_usd_krw() (REPLY_LLM_USD_KRW, 유료 LLM 원화 환산 환율) 신설.
v2.5.0 (2026-12-23, DN2026_0145): REPLY_AUTHOR_CONV_CAP 신설
  (같은 대화·같은 작성자 누적 답글 상한, 날짜 무관, 기본 2).
"""

from __future__ import annotations

import logging
import math
import os

VERSION = "2.5.0"  # DN2026_0129 · DN2026_0145


def env_int(name: str, default: int) -> int:
    """
    int 환경변수 안전 파서 (H-1, 2026-08-20).
    yml이 미등록 GitHub Variable을 전달하면 env가 빈 문자열('')로 설정되어
    int('')가 import 시점에 크래시하는 결함의 근본 수정 — 빈 값/파싱 불가는 기본값.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def env_int_clamped(name: str, default: int, lo: int, hi: int) -> int:
    """
    범위 강제 int 환경변수 파서 (R-3, 2026-08-30).
    API 허용 범위를 벗어난 변수 오입력이 런타임 400을 유발하는 것을 차단한다.
    범위 밖 값은 조용히 잘라내지 않고 기본값으로 되돌린다 (오입력 은폐 방지).
    """
    value = env_int(name, default)
    if value < lo or value > hi:
        return default
    return value


def env_bool(name: str, default: bool) -> bool:
    """
    bool 환경변수 파서 (R-10/B, 2026-08-30).
    미설정·빈 문자열이면 기본값. 'true'/'1'/'yes'만 참으로 본다(대소문자 무시).
    2026-08-20 사고(REPLY_MODE에 'true' 오입력)를 감안해 관대한 파싱은 하지 않는다.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("true", "1", "yes")


# ---------------------------------------------------------------------------
# 답글 정책 상한
# ---------------------------------------------------------------------------
# 잘못된 음수/과대 설정이 보호 장치를 무력화하지 않도록 모두 범위를 강제한다.
REPLY_DAILY_CAP: int = env_int_clamped("REPLY_DAILY_CAP", 8, 1, 50)
REPLY_RUN_CAP: int = env_int_clamped("REPLY_RUN_CAP", 2, 1, 10)
REPLY_AUTHOR_DAILY_CAP: int = env_int_clamped("REPLY_AUTHOR_DAILY_CAP", 1, 1, 10)
REPLY_CONV_DAILY_CAP: int = env_int_clamped("REPLY_CONV_DAILY_CAP", 3, 1, 20)
# DN2026_0145: 일일 상한은 KST 자정마다 초기화되어 같은 대화가 날짜를 넘겨 이어졌다.
REPLY_AUTHOR_CONV_CAP: int = env_int_clamped("REPLY_AUTHOR_CONV_CAP", 2, 1, 10)
REPLY_LIKE_PER_RUN: int = env_int_clamped("REPLY_LIKE_PER_RUN", 20, 1, 100)
REPLY_LIKE_PER_DAY: int = env_int_clamped("REPLY_LIKE_PER_DAY", 50, 1, 1000)
REPLY_MAX_AGE_HOURS: int = env_int_clamped("REPLY_MAX_AGE_HOURS", 24, 1, 168)

# 답글 텍스트 규격
REPLY_MAX_LENGTH: int = 40  # 공백 포함 최대 길이 ("한 줄 미만" 정책)
# 2026-10-28: 긴 의견에 12자 상투 답글이 붙던 문제 — 긴 댓글에만 상한을 넓힌다.
REPLY_MAX_LENGTH_LONG: int = 60
REPLY_LONG_COMMENT_CHARS: int = 40  # 멘션·공백 정규화 후 본문 길이 기준
REPLY_SIMILARITY_THRESHOLD: float = 0.6  # 최근 발행분 대비 자카드 유사도 상한
REPLY_RECENT_COMPARE_COUNT: int = 30  # 유사도 비교 대상 최근 발행 건수

# 발행 간 지터 (초) — live 모드 전용
PUBLISH_JITTER_MIN_SEC: int = 40
PUBLISH_JITTER_MAX_SEC: int = 180

# 실행 시작 지터 (초) — live 모드 전용
STARTUP_JITTER_MAX_SEC: int = 300

# 발행 직전 부하 분산 딜레이 상한 (초) — live 모드 전용, 첫 발행 직전 1회 적용.
# 플랫폼 정책 우회 수단이 아니며 동시 실행과 순간 부하를 줄이기 위한 완충이다.
PUBLISH_START_DELAY_MAX_SEC: int = env_int("REPLY_PUBLISH_DELAY_MAX_SEC", 600)

# ---------------------------------------------------------------------------
# 수집 설정
# ---------------------------------------------------------------------------
# R-3 (2026-08-30): 5(API 하한) → 100(API 상한).
# get_users_mentions는 max_results와 무관하게 읽기 1콜이므로 예산 증분 0.
# 범위 밖 변수는 env_int_clamped가 기본값으로 되돌린다 (X API 400 차단).
MENTIONS_MAX_RESULTS: int = env_int_clamped("REPLY_MENTIONS_MAX_RESULTS", 100, 5, 100)
# 포화 시 pagination_token을 따라갈 최대 페이지 수. 3페이지면 실행당 최대 300건을
# 회수하면서도 cron 4회 기준 count-mode 읽기 예산을 과도하게 잠식하지 않는다.
MENTIONS_MAX_PAGES: int = env_int_clamped("REPLY_MENTIONS_MAX_PAGES", 3, 1, 5)

# ---------------------------------------------------------------------------
# 예산 count 모드 fallback 상한 (단가 미설정 시)
# ---------------------------------------------------------------------------
# reply(멘션1+루트1)×4회 + following(타임라인1)×2회 + 여유 (2026-08-20 Q4 승인)
FALLBACK_READ_CALLS_PER_DAY: int = 16
FALLBACK_WRITE_CALLS_PER_DAY: int = 5

# ---------------------------------------------------------------------------
# 금지어 — 답글에 포함 시 발행 차단 (생성 오작동 신호로 간주)
# ---------------------------------------------------------------------------
BANNED_WORDS: tuple[str, ...] = (
    "매수",
    "매도",
    "수익 보장",
    "수익보장",
    "종목 추천",
    "종목추천",
    "리딩방",
    "오픈채팅",
    "텔레그램",
    "투자 권유",
)

# 스팸 휴리스틱 — 댓글에 포함 시 무응답
SPAM_KEYWORDS: tuple[str, ...] = (
    "리딩방",
    "오픈채팅",
    "수익 보장",
    "수익보장",
    "무료 체험",
    "무료체험",
    "종목 추천방",
    "카톡",
    "광고",
    "홍보",
)

# 스팸 계정 휴리스틱
SPAM_ACCOUNT_MIN_FOLLOWERS: int = 2
SPAM_ACCOUNT_MIN_AGE_DAYS: int = 30

# ---------------------------------------------------------------------------
# 언어 판정 (R-9, 2026-08-30)
# ---------------------------------------------------------------------------
# 멘션 제외 후 한글이 없고 라틴 문자가 이 값 이상이면 외국어 댓글로 판정한다.
# 외국어 댓글은 무응답이 아니라 AI 생성 대신 정형 문구 풀을 사용한다 (C안).
# 3자: "Nice", "GOOD" 등 짧은 영어 칭찬까지 정형 문구로 처리 — 보수적 기본값.
# 이모지·숫자·기호 전용 댓글("👍", "!!!")은 라틴 0자라 영향받지 않는다.
REPLY_NON_KR_LATIN_THRESHOLD: int = env_int("REPLY_NON_KR_LATIN_THRESHOLD", 3)

# ---------------------------------------------------------------------------
# 커서 무결성 관측 (R-10, 2026-08-30)
# ---------------------------------------------------------------------------
# 커서는 신규 멘션이 있을 때만 전진하므로, updated_at이 오래 정체됐다는 것은
# "장시간 신규 멘션 없음"을 뜻한다. 수집 0건이 정상(커서 동작)인지
# 이상(X_MY_USER_ID 오등록 등)인지 구분하는 지표로 쓴다.
REPLY_CURSOR_STALE_WARN_HOURS: int = env_int("REPLY_CURSOR_STALE_WARN_HOURS", 24)

# ---------------------------------------------------------------------------
# 재시도 창 (R-11, 2026-09-04)
# ---------------------------------------------------------------------------
# 중복 판정 기준이 '이력 존재'에서 '실제 발행됨'으로 바뀌면서, 미발행 이력은
# 재처리 대상이 된다. 발행이 계속 실패하는 건이 매 실행마다 재시도되는 것을
# 막기 위해, 기록 시각으로부터 이 시간이 지나면 재시도를 종결한다.
# cron 4회/일 기준 24시간 = 최대 4회 재시도.
REPLY_RETRY_WINDOW_HOURS: int = env_int("REPLY_RETRY_WINDOW_HOURS", 24)

# ---------------------------------------------------------------------------
# 타인 스레드 응답 (B안, 2026-08-30 마스터 승인)
# ---------------------------------------------------------------------------
# "내가 타인 게시글에 단 댓글"에 달린 대댓글은 in_reply_to_user_id가 나이므로
# 나에게 직접 말을 건 것이지만, 원 게시글 작성자가 타인이라 P-1에서 차단돼 왔다.
# 실측 표본에서 탈락분의 100%(수집의 37.5%)를 차지해 발행량 병목이었다.
# 남의 스레드에서의 자동 답글은 스팸으로 비칠 수 있으므로 회당 저상한을 둔다.
#
# 주의: 일일 상한이 아니라 '회당' 상한이다. kr_reply_history에 타인 스레드
# 여부를 저장하는 컬럼이 없어 DB 기준 일일 집계가 불가능하기 때문이며,
# 스키마 변경 없이 안전하게 제한하기 위한 설계다.
# DN2026_0100: 랜덤 실행(DN2026_0099, DN2026_0102 이후 90~160분 → 하루 약 10~13회)으로
#   '회당 상한 × 실행 수'가 일 상한 역할을 못 하므로, metadata(foreign_thread) 기준
#   일일 상한 REPLY_FOREIGN_THREAD_DAILY_CAP을 별도로 둔다 (STD-PUB-09 이중 계수).
# ⚠️ 기본 비활성(opt-in). P-1(2026-08-18)은 실사고 대응 방어선이다:
#    내가 타인 글에 축하 댓글 → 글 주인이 "축하해주셔서 감사합니다" 답글 →
#    봇이 "축하해주셔서 진심으로 감사합니다"로 미러링한 주객전도 사고.
#    v2에서는 부모/루트 작성자를 구분하고 부모 작성자를 추가 검증한다.
#    활성화 전에는 원문 기반 역할 반전 검수가 필요하다.
#    GATE_ECHO가 어휘 중복은 잡지만("축하해주셔서..." 재현 시 차단 실측 확인),
#    의미 역전("축하드려요! 🎉")은 통과하므로 2차 방어선은 불완전하다.
REPLY_FOREIGN_THREAD_ENABLED: bool = env_bool("REPLY_FOREIGN_THREAD_ENABLED", False)
REPLY_FOREIGN_THREAD_RUN_CAP: int = env_int_clamped("REPLY_FOREIGN_THREAD_RUN_CAP", 1, 1, 3)
# DN2026_0100: 타인 스레드 일일 상한 (기본 4 = 종전 cron 4회 × 회당 1의 실질 상한 유지)
REPLY_FOREIGN_THREAD_DAILY_CAP: int = env_int_clamped("REPLY_FOREIGN_THREAD_DAILY_CAP", 4, 1, 20)

# Link-bearing comments can be reviewed in context; opt-in until offline quality review.
REPLY_LINK_REVIEW_ENABLED: bool = env_bool("REPLY_LINK_REVIEW_ENABLED", False)


# ---------------------------------------------------------------------------
# 환경변수 판독 헬퍼
# ---------------------------------------------------------------------------


def is_enabled(var: str = "REPLY_ENABLED") -> bool:
    """긴급 정지 스위치. 변수(기본 REPLY_ENABLED)가 정확히 'true'일 때만 동작."""
    return os.environ.get(var, "").strip().lower() == "true"


def is_like_enabled() -> bool:
    """좋아요는 명시적으로 활성화한 경우에만 수행한다 (안전한 opt-in)."""
    return env_bool("REPLY_LIKE_ENABLED", False)


def get_mode(var: str = "REPLY_MODE") -> str:
    """모드 판독(기본 REPLY_MODE). 인식 불가 값은 dry_run으로 강등 (fail-safe)."""
    mode = os.environ.get(var, "dry_run").strip().lower()
    if mode not in ("dry_run", "shadow", "live"):
        return "dry_run"
    return mode


def get_daily_budget_krw() -> float:
    """일일 비용 상한 (기본 1000원)."""
    raw = os.environ.get("DAILY_BUDGET_KRW", "1000").strip()
    try:
        return float(raw)
    except ValueError:
        return 1000.0


def get_cost_per_call() -> tuple[float | None, float | None]:
    """
    (읽기 단가, 쓰기 단가). 미설정/파싱 불가 시 None → count 모드 fallback.
    """

    def _parse(name: str) -> float | None:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if value >= 0 else None

    return _parse("X_READ_COST_KRW"), _parse("X_WRITE_COST_KRW")


def get_read_resource_cost() -> float | None:
    """DN2026_0100: X 읽기 리소스 1건 단가(원). 미설정/파싱 불가/음수 → None(호출 단위 계상 유지).

    X API는 반환 리소스 단위로 과금한다(docs.x.com pricing, Posts: Read $0.005/resource).
    호출 단위 X_READ_COST_KRW는 사전 판정(예약)용으로 그대로 쓰고, 이 값은 실제 계상에만 쓴다.
    """
    raw = os.environ.get("X_READ_RESOURCE_COST_KRW", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def get_my_user_id() -> str:
    """
    X_MY_USER_ID 변수 (선택). 설정 시 get_me 호출 생략 (읽기 1콜 절약).
    숫자 문자열만 유효 — 그 외는 미설정 취급.
    """
    raw = os.environ.get("X_MY_USER_ID", "").strip()
    return raw if raw.isdigit() else ""


# ---------------------------------------------------------------------------
# DN2026_0129: 유료 LLM 단계 (Gemini 무료 키 전부 실패 시에만)
# ---------------------------------------------------------------------------
PAID_PROVIDERS: tuple[str, ...] = ("off", "claude", "gemini_pay")


def get_paid_provider() -> str:
    """REPLY_LLM_PAID_PROVIDER 판독. 빈 값 = off, 인식 불가 값 = off + WARNING (STD-CFG-01)."""
    raw = os.environ.get("REPLY_LLM_PAID_PROVIDER", "").strip().lower()
    if not raw:
        return "off"
    if raw not in PAID_PROVIDERS:
        logging.getLogger(__name__).warning(
            "[Config] REPLY_LLM_PAID_PROVIDER 인식 불가 값 → off 강등 (허용: off|claude|gemini_pay)"
        )
        return "off"
    return raw


LLM_USD_KRW_MIN = 500.0   # DN2026_0129 F7: 단위 오입력(예: 135.6) 차단용 범위
LLM_USD_KRW_MAX = 5000.0


def get_llm_usd_krw() -> float | None:
    """REPLY_LLM_USD_KRW (USD→KRW 환율). 미설정·파싱 불가·비유한·범위(500~5000) 밖 → None
    (유료 단계 차단). 미설정 외 사유는 WARNING을 남긴다 (DN2026_0129 F7)."""
    raw = os.environ.get("REPLY_LLM_USD_KRW", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        logging.getLogger(__name__).warning("[Config] REPLY_LLM_USD_KRW 파싱 불가 → 유료 단계 차단")
        return None
    if not math.isfinite(value) or not (LLM_USD_KRW_MIN <= value <= LLM_USD_KRW_MAX):
        logging.getLogger(__name__).warning(
            "[Config] REPLY_LLM_USD_KRW=%s 범위(%s~%s) 밖 → 유료 단계 차단",
            raw, LLM_USD_KRW_MIN, LLM_USD_KRW_MAX,
        )
        return None
    return value
