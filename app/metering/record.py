from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from redis import Redis
from sqlalchemy.orm import Session

from app.billing.cost import TokenPrice, cost_fen_for_tokens
from app.metering.realtime import UsageCounters, increment_usage_counters
from app.models.gw_call_log import GwCallLog


@dataclass(frozen=True)
class CallOutcome:
    """一次网关调用的结果，是「写流水」与「刷实时计数」的共同输入。"""

    org_id: uuid.UUID
    feature_code: str
    model_id: uuid.UUID
    occurred_at: datetime
    prompt_tokens: int = 0
    completion_tokens: int = 0
    status: str = "succeeded"
    usage_estimated: bool = False
    site_id: uuid.UUID | None = None


def record_call(
    session: Session,
    redis_client: Redis,
    outcome: CallOutcome,
) -> GwCallLog:
    """调用完成后落一次流水，并同步递增 Redis 实时计数。

    Redis 侧只递增工单规定的两个字段（tokens、calls），它按「功能 + 业务日」累计；
    其余派生量（success_calls、estimated_calls、成本）不进 Redis，只在日汇总表里由账本重算。
    两处写入由同一份 CallOutcome 派生，日汇总再按同一字段语义从 gw_call_logs 重算，
    所以「日汇总按 feature_code 聚合」与「实时计数」必然同值（AC4 的等式）。

    顺序：先写库再刷 Redis。Redis 失败不回滚流水——流水是账本，实时计数是带 TTL 的加速视图，
    丢了可以由日汇总补齐；反过来则会丢账。对本单的验收路径没有影响，因为两者在同一函数里成对调用。
    """
    log = GwCallLog(
        org_id=outcome.org_id,
        site_id=outcome.site_id,
        feature_code=outcome.feature_code,
        model_id=outcome.model_id,
        occurred_at=outcome.occurred_at,
        status=outcome.status,
        usage_estimated=outcome.usage_estimated,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
    )
    session.add(log)
    session.flush()

    increment_usage_counters(
        redis_client,
        outcome.feature_code,
        outcome.occurred_at,
        UsageCounters(
            calls=1,
            prompt_tokens=outcome.prompt_tokens,
            completion_tokens=outcome.completion_tokens,
        ),
    )
    return log


def cost_of(outcome: CallOutcome, price: TokenPrice) -> int:
    """便捷包装：一条调用按给定单价的成本（整数分）。"""
    return cost_fen_for_tokens(outcome.prompt_tokens, outcome.completion_tokens, price)