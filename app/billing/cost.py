from __future__ import annotations

from dataclasses import dataclass

from app.config import TOKENS_PER_PRICE_UNIT


class CostInputError(ValueError):
    """入参不是整数 token 数或单价为负时抛出（不做静默纠正）。"""


def ceil_div(numerator: int, denominator: int) -> int:
    """整数向上取整除法：ceil(numerator / denominator)，全程不出现浮点。

    使用 -(a // -b) 而不是 math.ceil(a / b)，后者会先把除法变成 float，
    token 数超过 2^53 后会静默丢精度。
    """
    if denominator <= 0:
        raise CostInputError("分母必须为正整数")
    return -((-numerator) // denominator)


@dataclass(frozen=True)
class TokenPrice:
    """单价：分 / 百万 token（整数）。与 gw_models 的两列一一对应。"""

    prompt_fen_per_mtok: int
    completion_fen_per_mtok: int

    def __post_init__(self) -> None:
        for name, value in (
            ("prompt_fen_per_mtok", self.prompt_fen_per_mtok),
            ("completion_fen_per_mtok", self.completion_fen_per_mtok),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise CostInputError(f"{name} 必须是整数分")
            if value < 0:
                raise CostInputError(f"{name} 不能为负")


def _require_token_count(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CostInputError(f"{name} 必须是整数 token 数")
    if value < 0:
        raise CostInputError(f"{name} 不能为负")
    return value


def cost_fen_for_tokens(prompt_tokens: int, completion_tokens: int, price: TokenPrice) -> int:
    """按「分 / 百万 token」单价算出一条调用的成本（整数分，向上取整）。

    算法：分子 = prompt_tokens * prompt 单价 + completion_tokens * completion 单价，
    分母固定为 1_000_000；对**合计**分子做一次向上取整，因此 prompt 与 completion 的小数部分
    不会被各自进位重复放大。过程只用整数乘加与整除，不调用任何浮点或 AI 接口。

    向上取整的业务含义：不足 1 分也记 1 分（0 token 的调用记 0 分），账单不会少收。
    """
    p = _require_token_count("prompt_tokens", prompt_tokens)
    c = _require_token_count("completion_tokens", completion_tokens)
    if p == 0 and c == 0:
        return 0
    numerator = p * price.prompt_fen_per_mtok + c * price.completion_fen_per_mtok
    if numerator == 0:
        return 0
    return ceil_div(numerator, TOKENS_PER_PRICE_UNIT)
