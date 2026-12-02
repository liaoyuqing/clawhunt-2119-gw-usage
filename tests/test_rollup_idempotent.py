from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.jobs.daily_rollup import collect_totals, rollup_day
from app.metering.record import CallOutcome, record_call
from app.models.gw_usage_daily import GwUsageDaily
from tests.conftest import count_rows, seed_model

SHANGHAI = ZoneInfo("Asia/Shanghai")
ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")


def snapshot(session, usage_date: date) -> dict[tuple[str, str], tuple[int, ...]]:
    """把某天的汇总行抽成「维度 → 数值元组」，用于前后逐值比较。"""
    rows = session.execute(
        select(GwUsageDaily).where(GwUsageDaily.usage_date == usage_date)
    ).scalars().all()
    return {
        (row.feature_code, str(row.model_id)): (
            row.calls,
            row.success_calls,
            row.prompt_tokens,
            row.completion_tokens,
            row.estimated_calls,
            row.cost_fen,
        )
        for row in rows
    }


def seed_fixture_calls(session, redis_client) -> date:
    """造一批虚构调用：两个功能码 × 两个模型 × 成功/失败/估算三种情况。

    时间全部落在上海时间 2026-03-10 这一天内，且故意有一个 23:59 与一个 00:01（后者属次日，
    由 AC3 单独覆盖，这里只保证「当天的都被收进来、次日的都没被收进来」）。
    """
    day = date(2026, 3, 10)
    chat_model = seed_model(session, ORG, "t2119-chat-a", prompt_fen=3_000, completion_fen=9_000)
    summary_model = seed_model(session, ORG, "t2119-summary-b", prompt_fen=1_500, completion_fen=6_000)
    session.commit()

    plan = [
        ("t2119_chat", chat_model, datetime(2026, 3, 10, 8, 0, 0), 1_200, 300, "succeeded", False),
        ("t2119_chat", chat_model, datetime(2026, 3, 10, 12, 30, 0), 800, 200, "succeeded", False),
        ("t2119_chat", chat_model, datetime(2026, 3, 10, 19, 15, 0), 400, 100, "failed", True),
        ("t2119_chat", summary_model, datetime(2026, 3, 10, 9, 45, 0), 5_000, 700, "succeeded", False),
        ("t2119_summary", summary_model, datetime(2026, 3, 10, 23, 59, 0), 2_000, 500, "succeeded", True),
        ("t2119_summary", summary_model, datetime(2026, 3, 10, 0, 5, 0), 300, 50, "succeeded", False),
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
    return day


@pytest.mark.integration
def test_ac1_rollup_twice_is_idempotent(session, redis_client, clean_redis):
    """AC1：日汇总任务连续执行两次，gw_usage_daily 行数与数值不变。"""
    day = seed_fixture_calls(session, redis_client)
    before_rows = count_rows(session, day)
    assert before_rows == 0

    first = rollup_day(session, day)
    rows_after_first = count_rows(session, day)
    first_snapshot = snapshot(session, day)

    second = rollup_day(session, day)
    rows_after_second = count_rows(session, day)
    second_snapshot = snapshot(session, day)

    assert rows_after_first == first.rows == 3
    assert rows_after_second == rows_after_first
    assert second.rows == first.rows
    assert first_snapshot == second_snapshot
    assert first.deleted_stale == 0
    assert second.deleted_stale == 0


@pytest.mark.integration
def test_ac1_third_run_also_stable(session, redis_client, clean_redis):
    """连跑第三次也一样：幂等不是「第二次恰好对上」。"""
    day = seed_fixture_calls(session, redis_client)
    rollup_day(session, day)
    first_snapshot = snapshot(session, day)
    for _ in range(2):
        rollup_day(session, day)
    assert snapshot(session, day) == first_snapshot
    assert count_rows(session, day) == len(first_snapshot)


@pytest.mark.integration
def test_ac1_rerun_after_log_correction_updates_in_place(session, redis_client, clean_redis):
    """流水被修正后重跑：同一行被改写而非新增，行数不变、数值跟随修正。

    这条是幂等的反向说明：幂等不等于「永不变化」，而是「同一输入必然同一输出」。
    """
    day = seed_fixture_calls(session, redis_client)
    rollup_day(session, day)
    before = snapshot(session, day)

    from app.models.gw_call_log import GwCallLog

    log = session.execute(select(GwCallLog).limit(1)).scalar_one()
    log.prompt_tokens = log.prompt_tokens + 1_000_000
    session.commit()

    rollup_day(session, day)
    after = snapshot(session, day)
    key = (log.feature_code, str(log.model_id))
    assert set(after) == set(before)
    assert after[key][2] == before[key][2] + 1_000_000
    assert after[key][5] > before[key][5]


@pytest.mark.integration
def test_ac1_stale_dimension_is_removed_on_rerun(session, redis_client, clean_redis):
    """流水被软删后重跑：该粒度整行消失，不留幽灵行（行数下降但仍是幂等的同一结果）。"""
    day = seed_fixture_calls(session, redis_client)
    rollup_day(session, day)
    baseline = snapshot(session, day)

    from app.models.gw_call_log import GwCallLog

    doomed = session.execute(
        select(GwCallLog).where(GwCallLog.feature_code == "t2119_summary")
    ).scalars().all()
    for row in doomed:
        row.deleted_at = datetime.now(SHANGHAI)
    session.commit()

    result = rollup_day(session, day)
    after = snapshot(session, day)
    assert result.deleted_stale == 1
    assert "t2119_summary" not in {code for code, _ in after}
    assert len(after) == len(baseline) - 1

    rollup_day(session, day)
    assert snapshot(session, day) == after


@pytest.mark.integration
def test_collect_totals_is_pure_and_repeatable(session, redis_client, clean_redis):
    """只算不落库的 collect_totals 连调两次结果相同（幂等的根因在计算层）。"""
    day = seed_fixture_calls(session, redis_client)
    first = collect_totals(session, day)
    second = collect_totals(session, day)
    assert {k: vars(v) for k, v in first.items()} == {k: vars(v) for k, v in second.items()}
    assert sum(v.calls for v in first.values()) == 6


@pytest.mark.integration
def test_next_day_calls_are_not_in_this_day_rollup(session, redis_client, clean_redis):
    """AC3 的库侧对照：次日 00:01 的调用不进前一日汇总，只进次日。"""
    day = date(2026, 3, 10)
    model_id = seed_model(session, ORG, "t2119-tz-c", prompt_fen=1_000, completion_fen=1_000)
    session.commit()
    for moment in (datetime(2026, 3, 10, 23, 59, 0), datetime(2026, 3, 11, 0, 1, 0)):
        record_call(
            session,
            redis_client,
            CallOutcome(
                org_id=ORG,
                feature_code="t2119_tz",
                model_id=model_id,
                occurred_at=moment.replace(tzinfo=SHANGHAI),
                prompt_tokens=100,
                completion_tokens=100,
            ),
        )
    session.commit()

    rollup_day(session, day)
    rollup_day(session, day + timedelta(days=1))

    today_rows = snapshot(session, day)
    next_rows = snapshot(session, day + timedelta(days=1))
    assert len(today_rows) == 1
    assert len(next_rows) == 1
    assert list(today_rows.values())[0][0] == 1
    assert list(next_rows.values())[0][0] == 1
