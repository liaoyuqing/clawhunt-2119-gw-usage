from __future__ import annotations

import pytest

from app.billing.cost import CostInputError, TokenPrice, ceil_div, cost_fen_for_tokens


def price(prompt_fen: int, completion_fen: int) -> TokenPrice:
    return TokenPrice(prompt_fen_per_mtok=prompt_fen, completion_fen_per_mtok=completion_fen)


# AC2 要求「5 组边界输入」。这里固定 5 组，覆盖：不足 1 分、恰好整除、差 1 到整分、
# 双列为 0、超大 token 数（超出 float 精度范围）。每组的期望值都用整数算式手算得出。
AC2_BOUNDARY_CASES = [
    {
        "name": "tiny_tokens_rounds_up_to_one_fen",
        "prompt_tokens": 1,
        "completion_tokens": 0,
        "prompt_fen_per_mtok": 300_000,
        "completion_fen_per_mtok": 600_000,
        "expected_fen": 1,
    },
    {
        "name": "exact_multiple_no_rounding",
        "prompt_tokens": 1_000_000,
        "completion_tokens": 0,
        "prompt_fen_per_mtok": 800,
        "completion_fen_per_mtok": 1_600,
        "expected_fen": 800,
    },
    {
        # 1,000,001 token × 1500 分/百万 = 1,500,001,500 分·token / 1e6 = 1500.0015 分
        # 向上取整得 1501；若实现向下取整会得 1500，账单少 1 分。
        "name": "just_over_a_whole_fen_rounds_up",
        "prompt_tokens": 999_999,
        "completion_tokens": 2,
        "prompt_fen_per_mtok": 1_500,
        "completion_fen_per_mtok": 1_500,
        "expected_fen": 1_501,
    },
    {
        "name": "zero_tokens_cost_zero",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "prompt_fen_per_mtok": 12_345,
        "completion_fen_per_mtok": 67_890,
        "expected_fen": 0,
    },
    {
        "name": "huge_tokens_stay_integer",
        "prompt_tokens": 9_007_199_254_740_993,
        "completion_tokens": 0,
        "prompt_fen_per_mtok": 1,
        "completion_fen_per_mtok": 1,
        "expected_fen": 9_007_199_255,
    },
]


@pytest.mark.unit
@pytest.mark.parametrize("case", AC2_BOUNDARY_CASES, ids=[c["name"] for c in AC2_BOUNDARY_CASES])
def test_ac2_cost_boundary_cases(case):
    """AC2：5 组边界输入的结果是整数分，且向上取整正确。"""
    result = cost_fen_for_tokens(
        case["prompt_tokens"],
        case["completion_tokens"],
        price(case["prompt_fen_per_mtok"], case["completion_fen_per_mtok"]),
    )
    assert isinstance(result, int), "成本必须是 int，不能是 float"
    assert not isinstance(result, bool)
    assert result == case["expected_fen"]


@pytest.mark.unit
def test_ac2_case_count_is_five():
    """把「5 组」这个验收数量本身也钉住，防止有人删到 3 组还声称满足 AC2。"""
    assert len(AC2_BOUNDARY_CASES) == 5


@pytest.mark.unit
def test_ceil_div_matches_reference_for_positive_range():
    """向上取整在正数区间与 math.ceil 的参考实现逐值一致（仅用于对拍，实现不依赖浮点）。"""
    import math

    for numerator in range(0, 25):
        for denominator in (1, 3, 7, 1_000_000):
            assert ceil_div(numerator, denominator) == math.ceil(numerator / denominator)


@pytest.mark.unit
def test_ceil_div_rejects_non_positive_denominator():
    """反向对照：分母为 0 或负数必须显式失败，不能返回 0 或抛 ZeroDivisionError 混过去。"""
    with pytest.raises(CostInputError):
        ceil_div(10, 0)
    with pytest.raises(CostInputError):
        ceil_div(10, -3)


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"prompt_tokens": -1, "completion_tokens": 0},
        {"prompt_tokens": 1.5, "completion_tokens": 0},
        {"prompt_tokens": 0, "completion_tokens": -2},
        {"prompt_tokens": True, "completion_tokens": 0},
    ],
)
@pytest.mark.unit
def test_cost_rejects_bad_token_inputs(bad_kwargs):
    """反向对照：负数 / 浮点 / bool token 数一律报错，不静默截断成整数。"""
    with pytest.raises(CostInputError):
        cost_fen_for_tokens(price=price(1_000, 2_000), **bad_kwargs)


@pytest.mark.unit
def test_price_rejects_negative_unit_price():
    """反向对照：单价为负要报错，避免出现「调用越多账单越小」。"""
    with pytest.raises(CostInputError):
        TokenPrice(prompt_fen_per_mtok=-1, completion_fen_per_mtok=0)


@pytest.mark.unit
def test_cost_is_additive_over_calls():
    """逐条算完再相加 == 先合并 token 再算一次（仅在合并不进位时成立）。

    这条用例用来解释日汇总为什么按「逐条调用成本相加」实现：
    先合并再算会在每个维度上少收最多 1 分，账单会偏小。
    """
    unit = price(3_000, 6_000)
    batches = [
        (10, 5),
        (1, 1),
        (0, 3),
    ]
    per_call = sum(cost_fen_for_tokens(p, c, unit) for p, c in batches)
    merged = cost_fen_for_tokens(
        sum(p for p, _ in batches), sum(c for _, c in batches), unit
    )
    assert per_call == 3
    assert merged == 1
    assert per_call > merged  # 先合并会少收，故汇总必须逐条相加
