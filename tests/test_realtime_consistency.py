from __future__ import annotations

import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import USAGE_KEY_TTL_SECONDS
from app.jobs.daily_rollup import rollup_day
from app.metering.realtime import FIELDS, counters_key, key_ttl, read_usage_counters
from app.metering.record import CallOutcome, record_call
from app.metering.reconcile import aggregate_equals_realtime, diff_counters
from app.models.gw_usage_daily import GwUsageDaily
from sqlalchemy import func, select

from tests.conftest import seed_model

SHANGHAI = ZoneInfo("Asia/Shanghai")
ORG = uuid.UUID("22222222-2222-4222-8222-222222222222")
DAY = date(2026, 3, 10)


def _seed_two_models(session):
    model_a = seed_model(session, ORG, "t2119-ac4-a", prompt_fen=2_000, completion_fen=4_000)
    model_b = seed_model(session, ORG, "t2119-ac4-b", prompt_fen=1_000, completion_fen=1_500)
    session.commit()
    return model_a, model_b


def test_ac4_aggregated_rollup_equals_realtime_across_two_models(session, redis_client, clean_redis):
    """AC4：同一功能下两个不同 model_id 的调用，日汇总按 feature_code 聚合后与 Redis 相等。

    等式（工单只用 feature+日 的粗粒度键，日汇总表是含 model_id 的细粒度）：
        SUM(gw_usage_daily.calls)  ==  HGET gw:usage:{feature}:{date} calls
        SUM(prompt_tokens + completion_tokens) == HGET ... tokens
    """
    model_a, model_b = _seed_two_models(session)
    plan = [
        ("t2119_ac4_chat", model_a, datetime(2026, 3, 10, 9, 0, 0), 1_000, 250, "succeeded"),
        ("t2119_ac4_chat", model_a, datetime(2026, 3, 10, 10, 30, 0), 2_500, 600, "succeeded"),
        ("t2119_ac4_chat", model_b, datetime(2026, 3, 10, 14, 0, 0), 700, 90, "failed"),
        ("t2119_ac4_chat", model_b, datetime(2026, 3, 10, 23, 59, 0), 3_300, 800, "succeeded"),
    ]
    for feature, model_id, moment, prompt_tokens, completion_tokens, status in plan:
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code=feature,
                model_id=model_id,
                occurred_at=moment.replace(tzinfo=SHANGHAI),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                status=status,
            ),
        )
    session.commit()

    moment = datetime(2026, 3, 10, 12, 0, tzinfo=SHANGHAI)
    # 实时键只有 1 个（功能 × 日），且只存两个字段
    keys = list(redis_client.scan_iter(match="gw:usage:t2119_ac4_chat:*"))
    assert len(keys) == 1
    assert keys[0].decode() == "gw:usage:t2119_ac4_chat:20260310"
    raw = redis_client.hgetall(keys[0])
    assert {k.decode() for k in raw} == {"tokens", "calls"}

    realtime = read_usage_counters(redis_client, "t2119_ac4_chat", moment)
    assert realtime == {"calls": 4, "tokens": 9_240}

    rollup_day(session, DAY)
    # 细粒度行数 == 2（两个 model_id），证明聚合不是「只有一行碰巧相等」
    detail_rows = session.execute(
        select(func.count()).select_from(GwUsageDaily).where(
            GwUsageDaily.usage_date == DAY,
            GwUsageDaily.feature_code == "t2119_ac4_chat",
            GwUsageDaily.deleted_at.is_(None),
        )
    ).scalar_one()
    assert detail_rows == 2

    equal, agg, rt = aggregate_equals_realtime(
        session, redis_client, DAY, "t2119_ac4_chat", moment
    )
    assert agg == {"calls": 4, "tokens": 9_240}
    assert rt == agg
    assert equal is True
    assert diff_counters(session, redis_client, DAY, ["t2119_ac4_chat"], moment) == []


def test_ac4_multi_model_aggregation_is_not_single_row(session, redis_client, clean_redis):
    """反向对照的对照：两行各 1 次调用时，聚合 calls=2；任何单行都只有 1，必不等于 2。"""
    model_a, model_b = _seed_two_models(session)
    for model_id in (model_a, model_b):
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code="t2119_ac4_two",
                model_id=model_id,
                occurred_at=datetime(2026, 3, 10, 10, 0, tzinfo=SHANGHAI),
                prompt_tokens=100,
                completion_tokens=50,
            ),
        )
    session.commit()
    rollup_day(session, DAY)
    moment = datetime(2026, 3, 10, 10, 0, tzinfo=SHANGHAI)
    equal, agg, rt = aggregate_equals_realtime(session, redis_client, DAY, "t2119_ac4_two", moment)
    assert agg == {"calls": 2, "tokens": 300}
    assert rt == agg and equal is True
    single = session.execute(
        select(GwUsageDaily.calls).where(
            GwUsageDaily.usage_date == DAY,
            GwUsageDaily.feature_code == "t2119_ac4_two",
        )
    ).scalars().all()
    assert sorted(single) == [1, 1]
    assert max(single) != agg["calls"]


def test_ac4_diff_detects_tampering(session, redis_client, clean_redis):
    """反向对照：把 Redis 的 calls 改错 1，比对必须报出恰好 1 处差异。"""
    model_id = seed_model(session, ORG, "t2119-ac4-c", prompt_fen=1_000, completion_fen=1_000)
    session.commit()
    record_call(
        session,
        redis_client,
        CallOutcome(
            org_id=ORG,
            feature_code="t2119_ac4_neg",
            model_id=model_id,
            occurred_at=datetime(2026, 3, 10, 11, 0, tzinfo=SHANGHAI),
            prompt_tokens=500,
            completion_tokens=500,
        ),
    )
    session.commit()
    rollup_day(session, DAY)
    moment = datetime(2026, 3, 10, 11, 0, tzinfo=SHANGHAI)
    assert diff_counters(session, redis_client, DAY, ["t2119_ac4_neg"], moment) == []

    redis_client.hincrby(counters_key("t2119_ac4_neg", moment), "calls", 1)
    dirty = diff_counters(session, redis_client, DAY, ["t2119_ac4_neg"], moment)
    assert len(dirty) == 1
    assert dirty[0].field == "calls"
    assert dirty[0].redis_value == dirty[0].rollup_value + 1


def test_ac4_estimated_calls_only_in_daily_table(session, redis_client, clean_redis):
    """estimated_calls 不进实时键：Redis hash 只有 tokens/calls，估算数只在日汇总列。"""
    model_id = seed_model(session, ORG, "t2119-ac4-d", prompt_fen=1_000, completion_fen=1_000)
    session.commit()
    for estimated in (True, False, True):
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code="t2119_ac4_est",
                model_id=model_id,
                occurred_at=datetime(2026, 3, 10, 15, 0, tzinfo=SHANGHAI),
                prompt_tokens=10,
                completion_tokens=10,
                usage_estimated=estimated,
            ),
        )
    session.commit()

    moment = datetime(2026, 3, 10, 15, 0, tzinfo=SHANGHAI)
    raw = redis_client.hgetall(counters_key("t2119_ac4_est", moment))
    assert {k.decode() for k in raw} == {"tokens", "calls"}
    assert "estimated_calls" not in {k.decode() for k in raw}

    rollup_day(session, DAY)
    row = session.execute(
        select(GwUsageDaily).where(GwUsageDaily.feature_code == "t2119_ac4_est")
    ).scalar_one()
    assert row.calls == 3
    assert row.success_calls == 3
    assert row.estimated_calls == 2
    assert diff_counters(session, redis_client, DAY, ["t2119_ac4_est"], moment) == []


def test_ac4_partial_success_still_matches(session, redis_client, clean_redis):
    """混合成功/失败：失败也计 calls，聚合后 calls/tokens 仍与实时计数一致。"""
    model_id = seed_model(session, ORG, "t2119-ac4-e", prompt_fen=800, completion_fen=1_600)
    session.commit()
    for status in ["succeeded", "failed", "succeeded", "timeout", "succeeded"]:
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code="t2119_ac4_mix",
                model_id=model_id,
                occurred_at=datetime(2026, 3, 10, 18, 0, tzinfo=SHANGHAI),
                prompt_tokens=120,
                completion_tokens=30,
                status=status,
            ),
        )
    session.commit()
    rollup_day(session, DAY)
    moment = datetime(2026, 3, 10, 18, 0, tzinfo=SHANGHAI)
    counters = read_usage_counters(redis_client, "t2119_ac4_mix", moment)
    assert counters == {"calls": 5, "tokens": 750}
    assert diff_counters(session, redis_client, DAY, ["t2119_ac4_mix"], moment) == []


def test_usage_key_ttl_is_forty_days(redis_client, clean_redis):
    """TTL 40 天：写入后 key 剩余时间落在 40 天窗口内（允许执行耗时的几秒误差）。"""
    from app.metering.realtime import UsageCounters, increment_usage_counters

    moment = datetime(2026, 3, 10, 9, 0, tzinfo=SHANGHAI)
    key = increment_usage_counters(
        redis_client, "t2119_ttl", moment, UsageCounters(calls=1, prompt_tokens=1)
    )
    ttl = key_ttl(redis_client, key)
    assert key == "gw:usage:t2119_ttl:20260310"
    assert USAGE_KEY_TTL_SECONDS - 10 <= ttl <= USAGE_KEY_TTL_SECONDS


def test_counter_fields_are_exactly_tokens_and_calls():
    """实时键对外承诺的字段恰好是工单要求的 tokens 与 calls，没有多塞。"""
    assert set(FIELDS) == {"tokens", "calls"}


def test_counters_key_rejects_colon():
    """键拼接防歧义：feature_code 含冒号或为空都必须报错，不能拼出 gw:usage:a:b:20260310 这种多段键。"""
    moment = datetime(2026, 3, 10, 9, 0, tzinfo=SHANGHAI)
    with pytest.raises(ValueError):
        counters_key("bad:feature", moment)
    with pytest.raises(ValueError):
        counters_key("", moment)
    # 正常 feature_code 仍可正常拼键
    assert counters_key("ok_feature", moment) == "gw:usage:ok_feature:20260310"
