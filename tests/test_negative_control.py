from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.billing.cost import TokenPrice, ceil_div, cost_fen_for_tokens
from app.config import TOKENS_PER_PRICE_UNIT
from app.metering.realtime import business_date
from tests.test_cost import AC2_BOUNDARY_CASES, price

SHANGHAI = ZoneInfo("Asia/Shanghai")


def naive_utc_date(moment: datetime) -> str:
    """反面对照用的错误实现：直接按 UTC 取日期，不复算到上海时区。

    这不是生产代码，只用来证明「AC3 的断言真的能分辨对错实现」。
    """
    return moment.astimezone(timezone.utc).strftime("%Y%m%d")


def floor_cost(prompt_tokens: int, completion_tokens: int, unit: TokenPrice) -> int:
    """反面对照用的错误实现：向下取整成本（少收钱）。"""
    numerator = prompt_tokens * unit.prompt_fen_per_mtok + completion_tokens * unit.completion_fen_per_mtok
    return numerator // TOKENS_PER_PRICE_UNIT


@pytest.mark.unit
def test_negative_ac3_utc_implementation_would_fail_the_same_assertion():
    """把 AC3 的断言套到「按 UTC 切日」的错误实现上，必须变红。

    若这条用例里错误实现也能通过，说明 AC3 的断言写得太弱（比如两个时刻本来就跨 UTC 日）。
    """
    late = datetime(2026, 3, 10, 23, 59, 0, tzinfo=SHANGHAI)
    early = datetime(2026, 3, 11, 0, 1, 0, tzinfo=SHANGHAI)

    # 正确实现：两个时刻不同日
    assert business_date(late) != business_date(early)
    # 错误实现：同一 UTC 日，断言必须不成立
    assert naive_utc_date(late) == naive_utc_date(early)
    assert naive_utc_date(late) == naive_utc_date(early) == "20260310"


@pytest.mark.unit
def test_negative_cost_floor_would_fail_ac2_cases():
    """把 AC2 的 5 组期望值套到「向下取整」的错误实现上，必须至少有一组变红。"""
    mismatches = []
    for case in AC2_BOUNDARY_CASES:
        unit = price(case["prompt_fen_per_mtok"], case["completion_fen_per_mtok"])
        wrong = floor_cost(case["prompt_tokens"], case["completion_tokens"], unit)
        if wrong != case["expected_fen"]:
            mismatches.append(case["name"])
    assert mismatches, "若向下取整合也能全过，说明 AC2 的 5 组输入没有覆盖进位边界"
    assert "tiny_tokens_rounds_up_to_one_fen" in mismatches
    assert "just_over_a_whole_fen_rounds_up" in mismatches


@pytest.mark.unit
def test_negative_cost_floor_differs_only_on_non_exact_multiples():
    """补充说明：整除的那组在错误实现下也会通过，所以 5 组里必须含非整除组。"""
    exact = [c for c in AC2_BOUNDARY_CASES if c["name"] == "exact_multiple_no_rounding"][0]
    unit = price(exact["prompt_fen_per_mtok"], exact["completion_fen_per_mtok"])
    assert floor_cost(exact["prompt_tokens"], exact["completion_tokens"], unit) == exact["expected_fen"]


@pytest.mark.unit
def test_negative_plain_division_would_lose_integer_precision():
    """反面对照：用浮点除法实现时，超大 token 数会静默丢精度，整数分行不通。"""
    huge = 9_007_199_254_740_993  # 2**53 + 1，超出 IEEE754 双精度可精确表示范围
    unit = price(1, 1)
    integer_result = cost_fen_for_tokens(huge, 0, unit)
    float_result = int(huge / TOKENS_PER_PRICE_UNIT)
    assert integer_result == 9_007_199_255
    assert float_result == 9_007_199_254  # 浮点路径少 1 分，账单会错
    assert integer_result != float_result


@pytest.mark.unit
def test_negative_accumulating_upsert_would_break_idempotency():
    """反面对照：把 UPSERT 写成「累加」而不是「赋值」时，连跑两次数值会翻倍。

    这里用纯 Python 模拟汇总行的两种写法，证明 AC1 的「两次快照相等」确实能抓到累加式实现。
    """
    calls_once = {"calls": 6, "cost_fen": 42}

    def assign_twice() -> dict[str, int]:
        row: dict[str, int] = {}
        for _ in range(2):
            for key, value in calls_once.items():
                row[key] = value
        return row

    def accumulate_twice() -> dict[str, int]:
        row: dict[str, int] = {}
        for _ in range(2):
            for key, value in calls_once.items():
                row[key] = row.get(key, 0) + value
        return row

    assert assign_twice() == calls_once
    assert accumulate_twice() != calls_once
    assert accumulate_twice()["calls"] == 12


@pytest.mark.unit
def test_negative_day_bounds_with_fixed_offset_would_misjudge_dst_zones():
    """反面对照：把「+8 小时」硬编码当上海时间，在夏令时地区会算错一天的边界。

    上海没有夏令时，所以这条用纽约做对照，证明「必须走 zoneinfo 换算」不是洁癖。
    """
    from datetime import timedelta

    ny = ZoneInfo("America/New_York")
    summer = datetime(2026, 7, 1, 12, 0, 0, tzinfo=ny)
    winter = datetime(2026, 1, 1, 12, 0, 0, tzinfo=ny)

    assert summer.utcoffset() != winter.utcoffset()
    fixed = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=-4)))
    assert summer.utcoffset() == timedelta(hours=-4)
    assert winter.utcoffset() == timedelta(hours=-5)


@pytest.mark.unit
def test_negative_ceil_div_zero_denominator_guard_is_reachable():
    """反面对照：去掉分母校验后，错误处理路径就再也测不到，这里确认它仍可达。"""
    with pytest.raises(Exception) as excinfo:
        try:
            ceil_div(1, 0)
        except ZeroDivisionError as exc:  # 若实现改成直接整除，会落到这里
            raise AssertionError("分母为 0 时没有先做显式校验") from exc
    assert "分母必须为正整数" in str(excinfo.value)
