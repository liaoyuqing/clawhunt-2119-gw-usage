from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app.config import BUSINESS_TZ
from app.jobs.daily_rollup import business_day_bounds_utc, previous_business_date
from app.metering.realtime import business_date, counters_key

SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.mark.unit
def test_business_tz_is_shanghai():
    """两条验收都建立在「日期按 Asia/Shanghai 划分」上，先把时区本身钉住。"""
    assert BUSINESS_TZ.key == "Asia/Shanghai"


@pytest.mark.unit
def test_ac3_2359_and_0001_fall_on_different_days():
    """AC3：北京时间 23:59 与 00:01 分属不同业务日期。

    注意这两个时刻的 UTC 日期是同一天（15:59Z / 16:01Z），
    所以这条用例真的能区分「按北京时间切」与「按 UTC 切」两种实现。
    """
    late = datetime(2026, 3, 10, 23, 59, 0, tzinfo=SHANGHAI)
    early = datetime(2026, 3, 11, 0, 1, 0, tzinfo=SHANGHAI)

    assert late.astimezone(timezone.utc).date() == early.astimezone(timezone.utc).date()

    assert business_date(late) == "20260310"
    assert business_date(early) == "20260311"
    assert business_date(late) != business_date(early)


@pytest.mark.unit
def test_ac3_counters_keys_differ_for_the_two_moments():
    """AC3 的实时计数侧：两个时刻落在不同 key 上，不会互相累加。"""
    late = datetime(2026, 3, 10, 23, 59, 0, tzinfo=SHANGHAI)
    early = datetime(2026, 3, 11, 0, 1, 0, tzinfo=SHANGHAI)
    assert counters_key("t2119_chat", late) == "gw:usage:t2119_chat:20260310"
    assert counters_key("t2119_chat", early) == "gw:usage:t2119_chat:20260311"


@pytest.mark.unit
def test_ac3_utc_input_is_converted_not_trusted():
    """同一时刻用 UTC 表达也必须落到同一个上海日期（换算而非取字面日期）。"""
    moment_sh = datetime(2026, 3, 10, 23, 59, 0, tzinfo=SHANGHAI)
    moment_utc = moment_sh.astimezone(timezone.utc)
    assert moment_utc.date() == date(2026, 3, 10)
    assert moment_utc.hour == 15
    assert business_date(moment_utc) == business_date(moment_sh) == "20260310"


@pytest.mark.unit
def test_naive_datetime_is_rejected():
    """反向对照：不带时区的时间无法确定业务日期，必须报错而不是默认当本地时间。"""
    with pytest.raises(ValueError):
        business_date(datetime(2026, 3, 10, 23, 59, 0))


@pytest.mark.unit
def test_day_bounds_are_half_open_and_utc():
    """日区间：[当日 00:00 上海, 次日 00:00 上海) 换算成 UTC 的左闭右开区间。"""
    start, end = business_day_bounds_utc(date(2026, 3, 10))
    assert start == datetime(2026, 3, 9, 16, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 3, 10, 16, 0, tzinfo=timezone.utc)
    assert end - start == timedelta(days=1)


@pytest.mark.unit
def test_bounds_include_2359_and_exclude_next_0001():
    """AC3 的区间侧：23:59 落在第一天区间内，00:01 落在第一天区间外。"""
    start, end = business_day_bounds_utc(date(2026, 3, 10))
    late = datetime(2026, 3, 10, 23, 59, 0, tzinfo=SHANGHAI).astimezone(timezone.utc)
    early = datetime(2026, 3, 11, 0, 1, 0, tzinfo=SHANGHAI).astimezone(timezone.utc)
    assert start <= late < end
    assert not (start <= early < end)


@pytest.mark.unit
def test_previous_business_date_at_one_am():
    """01:00 任务要重算上海时间的昨天；这里用 01:00 整点与 00:59 各验一次边界。"""
    at_0100 = datetime(2026, 3, 11, 1, 0, 0, tzinfo=SHANGHAI)
    assert previous_business_date(at_0100) == date(2026, 3, 10)

    at_0059 = datetime(2026, 3, 11, 0, 59, 0, tzinfo=SHANGHAI)
    assert previous_business_date(at_0059) == date(2026, 3, 10)

    at_utc_1700 = datetime(2026, 3, 10, 17, 0, 0, tzinfo=timezone.utc)
    assert previous_business_date(at_utc_1700) == date(2026, 3, 10)


@pytest.mark.unit
def test_previous_business_date_rejects_naive_datetime():
    """与计数侧同一把尺子：naive 时间直接拒绝，绝不默认按 UTC 猜业务日期。"""
    with pytest.raises(ValueError):
        previous_business_date(datetime(2026, 3, 10, 17, 0, 0))


@pytest.mark.unit
def test_log_paging_keeps_same_sql_window_every_batch():
    """按主键分页只是分批取数：业务日窗口条件每批都在 SQL 里，换批不换窗口。

    用 SQLite 上的同名表结构验证语句形状（不依赖 PostgreSQL），确认：
    ①每批 WHERE 都含 occurred_at >= start 与 < end 两个边界；②翻页只追加主键条件。
    """
    from datetime import date as _date

    from sqlalchemy.dialects import postgresql

    from app.models.gw_call_log import GwCallLog
    from app.jobs.daily_rollup import _log_query

    day = _date(2026, 3, 10)
    first_sql = str(_log_query(day, None, 100).compile(dialect=postgresql.dialect()))
    next_sql = str(
        _log_query(day, __import__("uuid").uuid4(), 100).compile(dialect=postgresql.dialect())
    )
    for sql in (first_sql, next_sql):
        assert "occurred_at >=" in sql and "occurred_at <" in sql
        assert "deleted_at IS NULL" in sql
        assert "LIMIT" in sql
    assert "id >" not in first_sql
    assert "id >" in next_sql
    assert GwCallLog.__tablename__ == "gw_call_logs"
