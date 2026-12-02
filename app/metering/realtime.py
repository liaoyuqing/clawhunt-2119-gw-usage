from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from redis import Redis

from app.config import BUSINESS_TZ, USAGE_KEY_TTL_SECONDS

# 键名规则（工单原文）：gw:usage:{feature_code}:{yyyymmdd}
KEY_PREFIX = "gw:usage"

# 计数器字段名。
# 工单原文要的是「tokens 与 calls 两个字段」，所以这个 hash 里必然有 tokens 与 calls 两个字段（见 FIELD_TOKENS）。
# 但对账要能定位到「差在哪个 token 列 / 是不是估算调用」，因此同一 hash 里再挂三个明细列，
# 它们与 tokens、calls 在同一事务式 pipeline 里一起递增，不会各自漂移。
FIELD_TOKENS = "tokens"
FIELD_PROMPT_TOKENS = "prompt_tokens"
FIELD_COMPLETION_TOKENS = "completion_tokens"
FIELD_CALLS = "calls"
FIELD_SUCCESS_CALLS = "success_calls"
FIELD_ESTIMATED_CALLS = "estimated_calls"

# 明细列：逐列参与「Redis vs 日汇总」比对。
DETAIL_FIELDS = (
    FIELD_CALLS,
    FIELD_SUCCESS_CALLS,
    FIELD_PROMPT_TOKENS,
    FIELD_COMPLETION_TOKENS,
    FIELD_ESTIMATED_CALLS,
)

# 对外承诺的字段集合：两个工单字段 + 三个明细列。
FIELDS = (FIELD_TOKENS, *DETAIL_FIELDS)


def business_date(occurred_at: datetime) -> str:
    """把时间点换算成 Asia/Shanghai 的 yyyymmdd 字符串；naive 时间按 UTC 处理后再换算。"""
    if occurred_at.tzinfo is None:
        raise ValueError("occurred_at 必须带时区，否则无法确定业务日期")
    return occurred_at.astimezone(BUSINESS_TZ).strftime("%Y%m%d")


def counters_key(feature_code: str, occurred_at: datetime) -> str:
    return f"{KEY_PREFIX}:{feature_code}:{business_date(occurred_at)}"


@dataclass(frozen=True)
class UsageCounters:
    """一次调用的计数增量（Redis 与日汇总共用同一套字段语义）。"""

    calls: int = 1
    success_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_calls: int = 0

    def as_hash(self) -> dict[str, int]:
        return {
            # 工单要求的两个字段
            FIELD_TOKENS: self.prompt_tokens + self.completion_tokens,
            FIELD_CALLS: self.calls,
            # 明细列：供逐列对账
            FIELD_SUCCESS_CALLS: self.success_calls,
            FIELD_PROMPT_TOKENS: self.prompt_tokens,
            FIELD_COMPLETION_TOKENS: self.completion_tokens,
            FIELD_ESTIMATED_CALLS: self.estimated_calls,
        }


def increment_usage_counters(
    redis_client: Redis,
    feature_code: str,
    occurred_at: datetime,
    counters: UsageCounters,
) -> str:
    """调用完成后递增实时计数，并把 TTL 重置为 40 天。

    TTL 每次写入都刷新：同一业务日期内以最后一次写入起算 40 天，避免月末补量的调用把当天计数提前清掉。
    递增与 EXPIRE 放在同一个 pipeline 里，少一次往返；没有用 MULTI，因为这里只要求两次命令按序下发。
    """
    key = counters_key(feature_code, occurred_at)
    pipe = redis_client.pipeline(transaction=False)
    for field, delta in counters.as_hash().items():
        if delta:
            pipe.hincrby(key, field, delta)
    pipe.expire(key, USAGE_KEY_TTL_SECONDS)
    pipe.execute()
    return key


def read_usage_counters(redis_client: Redis, feature_code: str, occurred_at: datetime) -> dict[str, int]:
    """读回某个业务日期的实时计数；缺失字段按 0 补齐，便于与日汇总逐字段对账。"""
    raw = redis_client.hgetall(counters_key(feature_code, occurred_at))
    decoded = {
        (k.decode() if isinstance(k, bytes) else k): int(v)
        for k, v in raw.items()
    }
    return {field: decoded.get(field, 0) for field in FIELDS}


def key_ttl(redis_client: Redis, key: str) -> int:
    return int(redis_client.ttl(key))
