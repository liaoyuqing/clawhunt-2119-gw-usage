from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from redis import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.metering.realtime import FIELD_CALLS, FIELD_TOKENS, read_usage_counters
from app.models.gw_usage_daily import GwUsageDaily


@dataclass(frozen=True)
class CounterDiff:
    """一处不一致：某个功能在某天的某个字段，Redis 与日汇总聚合值对不上。"""

    feature_code: str
    field: str
    redis_value: int
    rollup_value: int


def rollup_totals_by_feature(session: Session, usage_date: date, feature_codes: list[str]) -> dict[str, dict[str, int]]:
    """把 gw_usage_daily 的细粒度行按 feature_code 聚合，得到与 Redis 同构的两个字段。

    这是 AC4 的核心：Redis 键是「功能 × 日」的粗粒度，日汇总表是 (日, 组织, 功能, 模型) 的细粒度，
    把后者按 feature_code 求和后，SUM(calls) 与 SUM(prompt_tokens + completion_tokens) 就等于 Redis 的
    calls / tokens。聚合必须在这里显式做，否则多模型场景下会拿单行去比总数而错。
    """
    stmt = (
        select(
            GwUsageDaily.feature_code,
            func.coalesce(func.sum(GwUsageDaily.calls), 0),
            func.coalesce(func.sum(GwUsageDaily.prompt_tokens + GwUsageDaily.completion_tokens), 0),
        )
        .where(
            GwUsageDaily.usage_date == usage_date,
            GwUsageDaily.feature_code.in_(feature_codes),
            GwUsageDaily.deleted_at.is_(None),
        )
        .group_by(GwUsageDaily.feature_code)
    )
    out: dict[str, dict[str, int]] = {}
    for code, calls, tokens in session.execute(stmt):
        out[code] = {FIELD_CALLS: int(calls), FIELD_TOKENS: int(tokens)}
    return out


def diff_counters(
    session: Session,
    redis_client: Redis,
    usage_date: date,
    feature_codes: list[str],
    any_moment: datetime,
) -> list[CounterDiff]:
    """逐功能码比对 calls 与 tokens 两个字段；返回空列表表示聚合等式完全成立。

    any_moment 只用来拼出同一天的 Redis key（key 里只有 yyyymmdd，时刻不影响 key）。
    """
    rollup = rollup_totals_by_feature(session, usage_date, feature_codes)
    diffs: list[CounterDiff] = []
    for code in feature_codes:
        realtime = read_usage_counters(redis_client, code, any_moment)
        daily = rollup.get(code, {FIELD_CALLS: 0, FIELD_TOKENS: 0})
        for field in (FIELD_CALLS, FIELD_TOKENS):
            if realtime[field] != daily[field]:
                diffs.append(
                    CounterDiff(
                        feature_code=code,
                        field=field,
                        redis_value=realtime[field],
                        rollup_value=daily[field],
                    )
                )
    return diffs


def aggregate_equals_realtime(
    session: Session,
    redis_client: Redis,
    usage_date: date,
    feature_code: str,
    any_moment: datetime,
) -> tuple[bool, dict[str, int], dict[str, int]]:
    """显式给出 AC4 的等式两侧，便于日志/正文直接引用：返回 (是否相等, 聚合值, 实时值)。"""
    rollup = rollup_totals_by_feature(session, usage_date, [feature_code]).get(
        feature_code, {FIELD_CALLS: 0, FIELD_TOKENS: 0}
    )
    realtime = read_usage_counters(redis_client, feature_code, any_moment)
    return (rollup == realtime, rollup, realtime)
