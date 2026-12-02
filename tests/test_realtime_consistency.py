from __future__ import annotations

import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import USAGE_KEY_TTL_SECONDS
from app.jobs.daily_rollup import rollup_day
from app.metering.realtime import (
    DETAIL_FIELDS,
    FIELDS,
    counters_key,
    key_ttl,
    read_usage_counters,
)
from app.metering.record import CallOutcome, record_call
from app.metering.reconcile import diff_counters
from tests.conftest import seed_model

SHANGHAI = ZoneInfo("Asia/Shanghai")
ORG = uuid.UUID("22222222-2222-4222-8222-222222222222")
DAY = date(2026, 3, 10)


def test_ac4_realtime_counters_match_rollup_on_same_batch(session, redis_client, clean_redis):
    """AC4：同一批虚构调用，Redis 实时计数与日汇总逐字段一致。"""
    model_a = seed_model(session, ORG, "t2119-ac4-a", prompt_fen=2_000, completion_fen=4_000)
    model_b = seed_model(session, ORG, "t2119-ac4-b", prompt_fen=1_000, completion_fen=1_500)
    session.commit()

    plan = [
        ("t2119_ac4_chat", model_a, datetime(2026, 3, 10, 9, 0, 0), 1_000, 250, "succeeded", False),
        ("t2119_ac4_chat", model_a, datetime(2026, 3, 10, 10, 30, 0), 2_500, 600, "succeeded", False),
        ("t2119_ac4_chat", model_b, datetime(2026, 3, 10, 14, 0, 0), 700, 90, "failed", True),
        ("t2119_ac4_chat", model_b, datetime(2026, 3, 10, 23, 59, 0), 3_300, 800, "succeeded", True),
        ("t2119_ac4_summary", model_b, datetime(2026, 3, 10, 7, 20, 0), 4_000, 900, "succeeded", False),
    ]
    for feature, model_id, local_moment, prompt_tokens, completion_tokens, status, estimated in plan:
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code=feature,
                model_id=model_id,
                occurred_at=local_moment.replace(tzinfo=SHANGHAI),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                status=status,
                usage_estimated=estimated,
            ),
        )
    session.commit()

    features = ["t2119_ac4_chat", "t2119_ac4_summary"]
    realtime_chat = read_usage_counters(redis_client, "t2119_ac4_chat", datetime(2026, 3, 10, 12, 0, tzinfo=SHANGHAI))
    assert realtime_chat == {
        # 工单要求的两个字段
        "calls": 4,
        "tokens": 9_240,
        # 明细列，用于逐列对账
        "success_calls": 3,
        "prompt_tokens": 7_500,
        "completion_tokens": 1_740,
        "estimated_calls": 2,
    }
    assert realtime_chat["tokens"] == realtime_chat["prompt_tokens"] + realtime_chat["completion_tokens"]

    rollup_day(session, DAY)
    diffs = diff_counters(
        session, redis_client, DAY, features, datetime(2026, 3, 10, 12, 0, tzinfo=SHANGHAI)
    )
    assert diffs == [], "逐字段比对不应有任何差异：" + repr(diffs)


def test_ac4_every_field_is_actually_compared(session, redis_client, clean_redis):
    """反向对照：故意把 Redis 的一个字段改错，比对必须报出恰好 1 处差异。

    没有这条，上面「diff 为空」也可能只是比对函数什么都没比。
    """
    model_id = seed_model(session, ORG, "t2119-ac4-c", prompt_fen=1_000, completion_fen=1_000)
    session.commit()
    record_call(
        session,
        redis_client,
        CallOutcome(
            org_id=ORG,
            feature_code="t2119_ac4_neg",
            model_id=model_id,
            occurred_at=datetime(2026, 3, 10, 11, 0, 0, tzinfo=SHANGHAI),
            prompt_tokens=500,
            completion_tokens=500,
        ),
    )
    session.commit()
    rollup_day(session, DAY)

    clean = diff_counters(
        session, redis_client, DAY, ["t2119_ac4_neg"], datetime(2026, 3, 10, 11, 0, tzinfo=SHANGHAI)
    )
    assert clean == []

    tampered_key = counters_key("t2119_ac4_neg", datetime(2026, 3, 10, 11, 0, tzinfo=SHANGHAI))
    redis_client.hincrby(tampered_key, "prompt_tokens", 1)
    dirty = diff_counters(
        session, redis_client, DAY, ["t2119_ac4_neg"], datetime(2026, 3, 10, 11, 0, tzinfo=SHANGHAI)
    )
    assert len(dirty) == 1
    assert dirty[0].field == "prompt_tokens"
    assert dirty[0].redis_value == dirty[0].rollup_value + 1


def test_ac4_estimated_calls_are_counted_separately(session, redis_client, clean_redis):
    """estimated_calls 单独一列：估算调用仍计入 calls，但同时被标记出来。"""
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
                occurred_at=datetime(2026, 3, 10, 15, 0, 0, tzinfo=SHANGHAI),
                prompt_tokens=10,
                completion_tokens=10,
                usage_estimated=estimated,
            ),
        )
    session.commit()
    rollup_day(session, DAY)

    from sqlalchemy import select

    from app.models.gw_usage_daily import GwUsageDaily

    row = session.execute(
        select(GwUsageDaily).where(GwUsageDaily.feature_code == "t2119_ac4_est")
    ).scalar_one()
    assert row.calls == 3
    assert row.success_calls == 3
    assert row.estimated_calls == 2
    assert diff_counters(
        session, redis_client, DAY, ["t2119_ac4_est"], datetime(2026, 3, 10, 15, 0, tzinfo=SHANGHAI)
    ) == []


def test_ac4_partial_success_rollup_matches_counters(session, redis_client, clean_redis):
    """混合成功/失败时 success_calls 仍与实时计数一致（失败也计 calls）。"""
    model_id = seed_model(session, ORG, "t2119-ac4-e", prompt_fen=800, completion_fen=1_600)
    session.commit()
    statuses = ["succeeded", "failed", "succeeded", "timeout", "succeeded"]
    for status in statuses:
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code="t2119_ac4_mix",
                model_id=model_id,
                occurred_at=datetime(2026, 3, 10, 18, 0, 0, tzinfo=SHANGHAI),
                prompt_tokens=120,
                completion_tokens=30,
                status=status,
            ),
        )
    session.commit()
    rollup_day(session, DAY)

    counters = read_usage_counters(
        redis_client, "t2119_ac4_mix", datetime(2026, 3, 10, 18, 0, tzinfo=SHANGHAI)
    )
    assert counters["calls"] == 5
    assert counters["success_calls"] == 3
    assert diff_counters(
        session, redis_client, DAY, ["t2119_ac4_mix"], datetime(2026, 3, 10, 18, 0, tzinfo=SHANGHAI)
    ) == []


def test_usage_key_ttl_is_forty_days(redis_client, clean_redis):
    """TTL 40 天：写入后 key 的剩余时间落在 40 天窗口内（允许执行耗时的几秒误差）。"""
    moment = datetime(2026, 3, 10, 9, 0, tzinfo=SHANGHAI)
    from app.metering.realtime import UsageCounters, increment_usage_counters

    key = increment_usage_counters(
        redis_client, "t2119_ttl", moment, UsageCounters(calls=1, success_calls=1, prompt_tokens=1)
    )
    ttl = key_ttl(redis_client, key)
    assert key == "gw:usage:t2119_ttl:20260310"
    assert USAGE_KEY_TTL_SECONDS - 10 <= ttl <= USAGE_KEY_TTL_SECONDS


def test_counter_fields_cover_rollup_columns():
    """Redis 计数字段包含工单要求的 tokens / calls，且明细列与日汇总列一一对应。"""
    assert {"tokens", "calls"} <= set(FIELDS)
    assert set(DETAIL_FIELDS) == {
        "calls",
        "success_calls",
        "prompt_tokens",
        "completion_tokens",
        "estimated_calls",
    }
    assert set(FIELDS) == set(DETAIL_FIELDS) | {"tokens"}
