"""
reply_engine/filter.py
========================
수집된 멘션을 답글 후보로 거르는 필터 체인.

각 필터는 (통과 여부, skip_reason)을 반환하며, 첫 탈락 사유만 기록한다.
skip_reason 코드:
  OUT_OF_SCOPE   — 내 게시글에 대한 직접 답글이 아님 (외부 멘션 등)
  SELF           — 내 계정이 작성
  DUP            — 이미 처리 이력 존재 (L1)
  BLACKLIST      — 블랙리스트 사용자
  EXPIRED        — 작성 후 REPLY_MAX_AGE_HOURS 경과 (승인 D)
  TOO_SHORT      — 텍스트 2자 미만
  SPAM_LINK      — URL 포함
  SPAM_KEYWORD   — 스팸 키워드 포함
  SPAM_ACCOUNT   — 신생/무팔로워 계정 휴리스틱
  AUTHOR_CAP     — 사용자별 일일 상한 도달 (L4, DB 실적 기준)
  CONV_CAP       — 대화별 일일 상한 도달 (L5, DB 실적 기준)
  AUTHOR_CAP_RUN — 이번 실행 내 선행 승인으로 사용자 상한 도달 (L4, R-2)
  CONV_CAP_RUN   — 이번 실행 내 선행 승인으로 대화 상한 도달 (L5, R-2)
  AUTHOR_CONV_CAP — 같은 대화·같은 작성자 누적 상한 도달 (날짜 무관, 종결, DN2026_0145)
  AUTHOR_CONV_UNVERIFIED — 누적 조회 실패 (보류 후 재시도, DN2026_0145)

v1.1.0 (2026-08-30, R-2/R-5):
  R-2 캡 이중 계수 — check_caps_and_dup은 Step3에서 전건 일괄 실행되므로
    발행 전 시점의 DB 카운트가 항상 0이었고, 동일 배치 내 동일 저자 다건이
    전량 통과했다. 실사고(08-30 artifact): author_id=2057775414777671680에게
    한 실행에서 2건 발행 — REPLY_AUTHOR_DAILY_CAP=1 위반.
    Notion 공통지침 '캡 이중 계수 규약'(2026-08-18)에 따라
    DB 스냅샷 + in-run 카운터 이중 계수로 재구성.
  R-5 배치 조회 — 후보 N건 × 3쿼리를 CapContext 1회 구성(3쿼리)으로 대체.

v2.1.0 (2026-10-07, FB-1): 플랫폼 공통화.
  check_tweet(max_age_hours=), build_cap_context(repo=), check_and_admit(repo=, caps=)
  키워드 전용 인자를 추가했다. 미지정 시 기존 X 동작(모듈 store·config 상수)과 동일하다.

v2.2.0 (2026-12-23, DN2026_0145): 대화·작성자 누적 상한 (X 전용).
  실측 12-22~23: 같은 글에서 같은 사람에게 하루 2회씩 이틀, 총 4회 발행.
  일일 상한은 자정에 초기화되고 보류분도 다음 날 재시도되므로 누적 판정을 따로 둔다.
  FB(repo=/caps= 지정)는 적용하지 않는다.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from reply_engine import store
from reply_engine.config import (
    REPLY_AUTHOR_CONV_CAP,
    REPLY_AUTHOR_DAILY_CAP,
    REPLY_CONV_DAILY_CAP,
    REPLY_LINK_REVIEW_ENABLED,
    REPLY_MAX_AGE_HOURS,
    SPAM_ACCOUNT_MIN_AGE_DAYS,
    SPAM_ACCOUNT_MIN_FOLLOWERS,
    SPAM_KEYWORDS,
)
from reply_engine.policy import REACTION_PATTERN

VERSION = "2.2.0"  # DN2026_0145

logger = logging.getLogger(__name__)

_URL_PATTERN = re.compile(r"https?://|t\.co/", re.IGNORECASE)


def is_korean_dominant(text: str, threshold: float = 0.3) -> bool:
    """문자 중 한글 비율을 검사한다. 이모지/기호뿐이면 언어 판정을 보류한다."""
    body = re.sub(r"@\w+", "", text or "")
    letters = re.findall(r"[A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ]", body)
    if not letters:
        return True
    korean = sum(bool(re.fullmatch(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", ch)) for ch in letters)
    return korean / len(letters) >= threshold


def _to_aware_utc(value) -> datetime | None:
    """tweepy datetime 또는 ISO 문자열을 aware UTC datetime으로 정규화."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def check_tweet(
    tweet: dict,
    user: dict | None,
    my_user_id: str,
    blacklist: set[str],
    *,
    max_age_hours: int | None = None,
) -> tuple[bool, str | None]:
    """
    단건 필터 (DB 카운트 불필요한 정적 검사).
    반환: (통과 여부, skip_reason | None)
    """
    author_id = tweet.get("author_id", "")
    text = (tweet.get("text") or "").strip()

    # 범위: 내 게시글(내 트윗)에 대한 직접 답글만
    if tweet.get("in_reply_to_user_id") != my_user_id:
        return False, "OUT_OF_SCOPE"

    # 자기 자신 (스레드 셀프 답글)
    if author_id == my_user_id:
        return False, "SELF"

    # 블랙리스트
    if author_id in blacklist:
        return False, "BLACKLIST"

    # 만료 (승인 D — 24h 경과 폐기)
    created = _to_aware_utc(tweet.get("created_at"))
    if created is not None:
        age = datetime.now(UTC) - created
        ttl = REPLY_MAX_AGE_HOURS if max_age_hours is None else max_age_hours
        if age > timedelta(hours=ttl):
            return False, "EXPIRED"

    # 텍스트 휴리스틱 (멘션 핸들 제거 후 실질 텍스트 기준)
    body = re.sub(r"@\w+", "", text).strip()
    if len(body) < 2 and not REACTION_PATTERN.fullmatch(body):
        return False, "TOO_SHORT"
    if _URL_PATTERN.search(text) and not REPLY_LINK_REVIEW_ENABLED:
        return False, "SPAM_LINK"
    for kw in SPAM_KEYWORDS:
        if kw in text:
            # Generic words alone are not proof of promotion.
            if kw in {"광고", "홍보", "카톡"}:
                if not re.search(r"(?:광고|홍보|카톡).*(?:문의|연락|가입|초대|참여|신청)", body):
                    continue
            return False, "SPAM_KEYWORD"

    # 외국어 댓글은 생성 단계에서 AI를 호출하지 않고 검수된 정형 문구로 응답한다.
    # 여기서 제거하면 R-9 안전 경로 자체가 도달 불가능해진다.

    # 계정 휴리스틱 (user 정보가 있을 때만 — 없으면 통과)
    if user is not None:
        followers = int(user.get("followers", 0))
        acct_created = _to_aware_utc(user.get("created_at"))
        if followers < SPAM_ACCOUNT_MIN_FOLLOWERS and acct_created is not None:
            acct_age_days = (datetime.now(UTC) - acct_created).days
            if acct_age_days < SPAM_ACCOUNT_MIN_AGE_DAYS:
                return False, "SPAM_ACCOUNT"

    return True, None


@dataclass(frozen=True)
class CapLimits:
    """사용자·대화 일일 상한 (FB-1). 미지정 시 X config 상수를 사용한다."""

    author_daily: int
    conversation_daily: int


@dataclass
class CapContext:
    """
    캡 판정 컨텍스트 (R-2/R-5).

    DB 스냅샷(당일 발행 실적) + in-run 카운터(이번 실행 내 승인 건수)를
    이중 계수한다. DB만 참조하면 발행 전 시점 카운트가 0이라
    동일 배치 내 다건이 전부 통과한다 (08-30 실사고).
    """

    existing_ids: set[str] = field(default_factory=set)
    history_rows: dict[str, dict] = field(default_factory=dict)
    author_today: dict[str, int] = field(default_factory=dict)
    conv_today: dict[str, int] = field(default_factory=dict)
    author_run: dict[str, int] = field(default_factory=dict)
    conv_run: dict[str, int] = field(default_factory=dict)
    # DN2026_0145: (author_id, conversation_id) 누적. None = 조회 실패 (발행 보류)
    author_conv_total: dict[tuple[str, str], int] | None = field(default_factory=dict)
    author_conv_run: dict[tuple[str, str], int] = field(default_factory=dict)
    bulk_ready: bool = False


def build_cap_context(
    tweets: list[dict],
    existing_ids: set[str] | None = None,
    *,
    repo=None,
) -> CapContext:
    """
    후보 트윗 목록으로 배치 스냅샷을 1회 구성한다 (R-5, X는 누적 조회 포함).
    정적 필터 통과 건에만 호출해 조회 대상을 최소화한다.
    repo: store 호환 객체(FB는 store.bind 뷰). None이면 X store 모듈.
    """
    author_conv: dict[tuple[str, str], int] | None = {}
    if repo is None:  # DN2026_0145: 누적 상한은 X 전용
        author_conv = store.count_author_conv_responded_bulk([_pair(t) for t in tweets])
    repo = store if repo is None else repo
    ids = [t.get("id", "") for t in tweets]
    authors = [t.get("author_id", "") for t in tweets]
    convs = [t.get("conversation_id", "") for t in tweets]
    existing = existing_ids if existing_ids is not None else repo.history_exists_bulk(ids)
    return CapContext(
        existing_ids=existing,
        history_rows=getattr(existing, "rows", {}),
        author_today=repo.count_author_responded_today_bulk(authors),
        conv_today=repo.count_conversation_responded_today_bulk(convs),
        author_conv_total=author_conv,
        bulk_ready=True,
    )


def _pair(tweet: dict) -> tuple[str, str]:
    return tweet.get("author_id", ""), tweet.get("conversation_id", "")


def check_author_conv_cap(tweet: dict, ctx: CapContext) -> tuple[bool, str | None]:
    """같은 대화·같은 작성자 누적 상한 판정 (DN2026_0145). 슬롯은 점유하지 않는다."""
    if ctx.author_conv_total is None:
        return False, "AUTHOR_CONV_UNVERIFIED"
    pair = _pair(tweet)
    used = ctx.author_conv_total.get(pair, 0) + ctx.author_conv_run.get(pair, 0)
    return (False, "AUTHOR_CONV_CAP") if used >= REPLY_AUTHOR_CONV_CAP else (True, None)


def check_and_admit(
    tweet: dict,
    ctx: CapContext | None = None,
    *,
    repo=None,
    caps: CapLimits | None = None,
) -> tuple[bool, str | None]:
    """
    L1 중복 / L4 사용자 상한 / L5 대화 상한 판정.

    ⚠️ 부수효과: 통과 시 ctx의 in-run 카운터를 증가시킨다 (승인 = 슬롯 점유).
       ctx=None이면 레거시 단건 쿼리 경로로 동작하며 in-run 계수는 없다.

    반환: (통과 여부, skip_reason | None)
    """
    reply_tweet_id = tweet.get("id", "")
    author_id = tweet.get("author_id", "")
    conversation_id = tweet.get("conversation_id", "")

    if ctx is not None and ctx.bulk_ready:
        if reply_tweet_id in ctx.existing_ids:
            return False, "DUP"
        author_base = ctx.author_today.get(author_id, 0)
        conv_base = ctx.conv_today.get(conversation_id, 0)
    else:
        repo = store if repo is None else repo
        if repo.history_exists(reply_tweet_id):
            return False, "DUP"
        author_base = repo.count_author_responded_today(author_id)
        conv_base = repo.count_conversation_responded_today(conversation_id)

    if caps is None and ctx is not None:  # DN2026_0145: 종결 사유를 일일 상한보다 먼저 판정
        passed, reason = check_author_conv_cap(tweet, ctx)
        if not passed:
            return False, reason

    author_run = ctx.author_run.get(author_id, 0) if ctx is not None else 0
    conv_run = ctx.conv_run.get(conversation_id, 0) if ctx is not None else 0
    author_cap = REPLY_AUTHOR_DAILY_CAP if caps is None else caps.author_daily
    conv_cap = REPLY_CONV_DAILY_CAP if caps is None else caps.conversation_daily

    if author_base + author_run >= author_cap:
        return False, "AUTHOR_CAP_RUN" if author_run else "AUTHOR_CAP"

    if conv_base + conv_run >= conv_cap:
        return False, "CONV_CAP_RUN" if conv_run else "CONV_CAP"

    if ctx is not None:
        ctx.author_run[author_id] = author_run + 1
        ctx.conv_run[conversation_id] = conv_run + 1
        pair = _pair(tweet)
        ctx.author_conv_run[pair] = ctx.author_conv_run.get(pair, 0) + 1

    return True, None


def check_caps_and_dup(tweet: dict) -> tuple[bool, str | None]:
    """하위호환 래퍼 (기존 호출부·테스트 보존). in-run 계수 없음."""
    return check_and_admit(tweet, None)


def check_duplicate(tweet: dict, ctx: CapContext) -> tuple[bool, str | None]:
    return (False, "DUP") if tweet.get("id") in ctx.existing_ids else (True, None)


def release_admission(tweet: dict, ctx: CapContext) -> None:
    """Return a reservation only when publication is known not to have happened."""
    author = tweet.get("author_id", "")
    conversation = tweet.get("conversation_id", "")
    ctx.author_run[author] = max(0, ctx.author_run.get(author, 0) - 1)
    ctx.conv_run[conversation] = max(0, ctx.conv_run.get(conversation, 0) - 1)
    pair = _pair(tweet)
    ctx.author_conv_run[pair] = max(0, ctx.author_conv_run.get(pair, 0) - 1)
