from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from redis import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.metering.realtime import (
    DETAIL_FIELDS,
    FIELD_COMPLETION_TOKENS,
    FIELD_PROMPT_TOKENS,
    FIELD_TOKENS,
    read_usage_counters,
)
from app.models.gw_usage_daily import GwUsageDaily


@dataclass(frozen=True)
class CounterDiff:
    """一处不一致：某个功能在某天的某个字段，Redis 与日汇总对不上。"""

    feature_code: str
    field: str
    redis_value: int
    rollup_value: int


def rollup_totals_by_feature(session: Session, usage_date: date, feature_codes: list[str]) -> dict[str, dict[str, int]]:
    """把日汇总按功能码合并成与 Redis 同构的字段表，便于逐字段比对。"""
    stmt = (
        select(
            GwUsageDaily.feature_code,
            func.coalesce(func.sum(GwUsageDaily.calls), 0),
            func.coalesce(func.sum(GwUsageDaily.success_calls), 0),
            func.coalesce(func.sum(GwUsageDaily.prompt_tokens), 0),
            func.coalesce(func.sum(GwUsageDaily.completion_tokens), 0),
            func.coalesce(func.sum(GwUsageDaily.estimated_calls), 0),
        )
        .where(
            GwUsageDaily.usage_date == usage_date,
            GwUsageDaily.feature_code.in_(feature_codes),
            GwUsageDaily.deleted_at.is_(None),
        )
        .group_by(GwUsageDaily.feature_code)
    )
    out: dict[str, dict[str, int]] = {}
    for code, calls, success, prompt, completion, estimated in session.execute(stmt):
        out[code] = {
            "calls": int(calls),
            "success_calls": int(success),
            "prompt_tokens": int(prompt),
            "completion_tokens": int(completion),
            "estimated_calls": int(estimated),
        }
    return out


def diff_counters(
    session: Session,
    redis_client: Redis,
    usage_date: date,
    feature_codes: list[str],
    any_moment: datetime,
) -> list[CounterDiff]:
    """逐功能码逐字段比对；返回空列表表示完全一致。

    any_moment 只用来拼出同一天的 Redis key（key 里只有 yyyymmdd，时刻不影响 key）。
    """
    rollup = rollup_totals_by_feature(session, usage_date, feature_codes)
    diffs: list[CounterDiff] = []
    for code in feature_codes:
        realtime = read_usage_counters(redis_client, code, any_moment)
        daily = rollup.get(code, {field: 0 for field in DETAIL_FIELDS})
        # tokens 是对外承诺的合并字段，在日汇总侧由两个 token 列相加得到。
        daily = dict(daily)
        daily[FIELD_TOKENS] = daily[FIELD_PROMPT_TOKENS] + daily[FIELD_COMPLETION_TOKENS]
        for field in (*DETAIL_FIELDS, FIELD_TOKENS):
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
