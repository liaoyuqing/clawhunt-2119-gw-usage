from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from redis import Redis

from app.config import BUSINESS_TZ, USAGE_KEY_TTL_SECONDS

# 键名规则（工单原文）：gw:usage:{feature_code}:{yyyymmdd}
KEY_PREFIX = "gw:usage"

# 这个 hash 里只放工单规定的两个字段：tokens 与 calls。
#
# 粒度必须说清楚：key 里只有 feature_code 与业务日期，没有 org_id / model_id，
# 所以它是「按功能 × 业务日」的粗粒度累计；(org_id, feature_code, model_id) 这个细粒度
# 只存在于 gw_usage_daily 表。两种粒度不矛盾，因为日汇总按 feature_code 聚合后与它相等：
#   SUM(gw_usage_daily.calls)                              == HGET key calls
#   SUM(prompt_tokens + completion_tokens)                 == HGET key tokens
# 其余派生量（success_calls / prompt_tokens / completion_tokens / estimated_calls / cost_fen）
# 一律不进这个 key，只在日汇总表里由日汇总任务从 gw_call_logs 重算得出。
FIELD_TOKENS = "tokens"
FIELD_CALLS = "calls"

# 对外承诺的字段集合：恰好工单要求的两个。
FIELDS = (FIELD_TOKENS, FIELD_CALLS)


def business_date(occurred_at: datetime) -> str:
    """把时间点换算成 Asia/Shanghai 的 yyyymmdd 字符串；naive 时间无法确定业务日期，直接拒绝。"""
    if occurred_at.tzinfo is None:
        raise ValueError("occurred_at 必须带时区，否则无法确定业务日期")
    return occurred_at.astimezone(BUSINESS_TZ).strftime("%Y%m%d")


def counters_key(feature_code: str, occurred_at: datetime) -> str:
    """拼实时键；feature_code 为空或含冒号都会让 gw:usage:{feature}:{yyyymmdd} 分段歧义，直接拒绝。"""
    if not feature_code:
        raise ValueError("feature_code 不能为空")
    if ":" in feature_code:
        raise ValueError("feature_code 不能包含冒号，否则键分段会歧义")
    return f"{KEY_PREFIX}:{feature_code}:{business_date(occurred_at)}"


@dataclass(frozen=True)
class UsageCounters:
    """一次调用带来的两个计数增量：调用数 +1，token 数累加。"""

    calls: int = 1
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def as_hash(self) -> dict[str, int]:
        return {
            FIELD_TOKENS: self.prompt_tokens + self.completion_tokens,
            FIELD_CALLS: self.calls,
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
    """读回某个业务日期的实时计数；两个字段缺失时按 0 补齐，便于与日汇总聚合值比对。"""
    raw = redis_client.hgetall(counters_key(feature_code, occurred_at))
    decoded = {
        (k.decode() if isinstance(k, bytes) else k): int(v)
        for k, v in raw.items()
    }
    return {field: decoded.get(field, 0) for field in FIELDS}


def key_ttl(redis_client: Redis, key: str) -> int:
    return int(redis_client.ttl(key))
