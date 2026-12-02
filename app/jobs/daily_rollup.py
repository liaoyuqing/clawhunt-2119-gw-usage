from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.billing.cost import TokenPrice, cost_fen_for_tokens
from app.config import BUSINESS_TZ, ROLLUP_ACTOR, _env_int
from app.models.gw_call_log import GwCallLog
from app.models.gw_model import GwModel
from app.models.gw_usage_daily import GwUsageDaily

SUCCESS_STATUS = "succeeded"


def business_day_bounds_utc(day: date) -> tuple[datetime, datetime]:
    """把「Asia/Shanghai 的某一天」换算成 UTC 的左闭右开区间。

    显式用 zoneinfo 换算，而不是把「中国时间 = UTC+8」硬编码进 SQL：
    后者在任何一个有夏令时的时区上都会错一天，换算逻辑要跟着时区库走。
    """
    start_local = datetime.combine(day, time(0, 0, 0), tzinfo=BUSINESS_TZ)
    end_local = start_local + timedelta(days=1)
    return (start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc))


def previous_business_date(now: datetime | None = None) -> date:
    """01:00 跑任务时，要重算的是「上海时间的昨天」。

    日期划分只认 Asia/Shanghai 一个来源，因此这里**拒绝 naive 时间**：不带时区的时间
    无法判断它是哪个时区的墙上时间，若默认当成 UTC 就会在 00:00–08:00（上海）这段把
    日期算错一天。调用方要么不传（内部用 tz-aware 的当前时刻），要么传显式带时区的值。
    """
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("now 必须带时区（tz-aware），否则无法按 Asia/Shanghai 划分业务日期")
    return (moment.astimezone(BUSINESS_TZ) - timedelta(days=1)).date()


@dataclass(frozen=True)
class Dimension:
    """汇总粒度：日期 × 组织 × 功能 × 模型。"""

    org_id: uuid.UUID
    feature_code: str
    model_id: uuid.UUID


@dataclass
class DimensionTotals:
    """单个粒度的累加器；全部字段整数，成本逐条调用算完再相加。"""

    calls: int = 0
    success_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_calls: int = 0
    cost_fen: int = 0


@dataclass(frozen=True)
class RollupResult:
    """一次重算的结果，供 CLI 输出与测试断言使用。"""

    usage_date: date
    rows: int
    responsive_calls: int
    upserted: int
    deleted_stale: int
    dims: tuple[Dimension, ...] = field(default_factory=tuple)


class PriceBook:
    """按 model_id 懒加载单价，只查一次库；缺单价直接报错，不按 0 计费。"""

    def __init__(self, session: Session) -> None:
        self._session = session
        self._cache: dict[uuid.UUID, TokenPrice] = {}

    def get(self, model_id: uuid.UUID) -> TokenPrice:
        cached = self._cache.get(model_id)
        if cached is not None:
            return cached
        row = self._session.execute(
            select(GwModel.prompt_fen_per_mtok, GwModel.completion_fen_per_mtok)
            .where(GwModel.id == model_id, GwModel.deleted_at.is_(None))
            .limit(1)
        ).first()
        if row is None:
            raise LookupError(f"gw_models 缺少 model_id={model_id} 的有效单价，拒绝静默按 0 计费")
        price = TokenPrice(
            prompt_fen_per_mtok=int(row.prompt_fen_per_mtok),
            completion_fen_per_mtok=int(row.completion_fen_per_mtok),
        )
        self._cache[model_id] = price
        return price


# 每批从库里取多少条流水；默认 2000，可由 GW_LOG_BATCH_SIZE 覆盖（大库可调大，小内存环境可调小）。
LOG_BATCH_SIZE = _env_int("GW_LOG_BATCH_SIZE", 2000)


def _log_query(usage_date: date, after_id=None, limit: int | None = None):
    """取某个业务日区间内的调用流水，按主键升序分页。

    关键点：业务日边界（Asia/Shanghai 的 00:00，换算成 UTC 的 16:00Z）**始终写在 SQL 的
    WHERE 里**，每取一批都重新带上，不做「先把整表读进内存再过滤」这种事——窗口外的流水
    一条都不会进入内存，也不会被算进这一天。
    """
    start_utc, end_utc = business_day_bounds_utc(usage_date)
    stmt = (
        select(
            GwCallLog.id,
            GwCallLog.org_id,
            GwCallLog.feature_code,
            GwCallLog.model_id,
            GwCallLog.status,
            GwCallLog.usage_estimated,
            GwCallLog.prompt_tokens,
            GwCallLog.completion_tokens,
        )
        .where(
            GwCallLog.occurred_at >= start_utc,
            GwCallLog.occurred_at < end_utc,
            GwCallLog.deleted_at.is_(None),
        )
        .order_by(GwCallLog.id)
    )
    if after_id is not None:
        stmt = stmt.where(GwCallLog.id > after_id)
    if limit is not None:
        stmt = stmt.limit(limit)
    return stmt


def collect_totals(session: Session, usage_date: date) -> dict[Dimension, DimensionTotals]:
    """从 gw_call_logs 单遍重算指定业务日期的全部粒度。

    每条流水：calls 记 1、status=succeeded 记 success_calls、usage_estimated 记 estimated_calls，
    两个 token 列直接累加；成本用与单价函数完全相同的 cost_fen_for_tokens 逐条算再累加，
    所以「日汇总 cost_fen」恒等于「逐条调用成本之和」，不会因为先累加 token 再一次性进位而少收。
    """
    totals: dict[Dimension, DimensionTotals] = {}
    prices = PriceBook(session)

    after_id = None
    while True:
        rows = session.execute(_log_query(usage_date, after_id, LOG_BATCH_SIZE)).all()
        if not rows:
            break
        for row in rows:
            after_id = row.id
            dim = Dimension(
                org_id=row.org_id,
                feature_code=row.feature_code,
                model_id=row.model_id,
            )
            bucket = totals.get(dim)
            if bucket is None:
                bucket = DimensionTotals()
                totals[dim] = bucket
            bucket.calls += 1
            if row.status == SUCCESS_STATUS:
                bucket.success_calls += 1
            if row.usage_estimated:
                bucket.estimated_calls += 1
            prompt_tokens = int(row.prompt_tokens)
            completion_tokens = int(row.completion_tokens)
            bucket.prompt_tokens += prompt_tokens
            bucket.completion_tokens += completion_tokens
            bucket.cost_fen += cost_fen_for_tokens(
                prompt_tokens, completion_tokens, prices.get(row.model_id)
            )

    return totals


def upsert_totals(
    session: Session,
    usage_date: date,
    totals: dict[Dimension, DimensionTotals],
) -> tuple[int, int]:
    """把算好的粒度写入 gw_usage_daily：先按唯一键 upsert，再删掉本日已不存在的旧粒度。

    幂等性来自两处：①ON CONFLICT DO UPDATE 只「赋值」不「累加」，同一份流水算几遍都是同一组数；
    ②尾部清理把本日不在结果集里的历史行删掉，修正过流水后旧粒度不会留成幽灵行。
    两条合起来才能保证「连跑两次行数与数值不变」。
    """
    if not totals:
        stale_only = session.execute(
            delete(GwUsageDaily).where(GwUsageDaily.usage_date == usage_date)
        ).rowcount
        return (0, int(stale_only or 0))

    payload = []
    for dim, agg in totals.items():
        payload.append(
            {
                "usage_date": usage_date,
                "org_id": dim.org_id,
                "site_id": None,
                "feature_code": dim.feature_code,
                "model_id": dim.model_id,
                "calls": agg.calls,
                "success_calls": agg.success_calls,
                "prompt_tokens": agg.prompt_tokens,
                "completion_tokens": agg.completion_tokens,
                "estimated_calls": agg.estimated_calls,
                "cost_fen": agg.cost_fen,
                "created_by": ROLLUP_ACTOR,
            }
        )

    stmt = pg_insert(GwUsageDaily).values(payload)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_gw_usage_daily_dim",
        set_={
            "calls": stmt.excluded.calls,
            "success_calls": stmt.excluded.success_calls,
            "prompt_tokens": stmt.excluded.prompt_tokens,
            "completion_tokens": stmt.excluded.completion_tokens,
            "estimated_calls": stmt.excluded.estimated_calls,
            "cost_fen": stmt.excluded.cost_fen,
            "site_id": stmt.excluded.site_id,
            "created_by": stmt.excluded.created_by,
            # 这条是唯一键会撞上软删行的唯一情形：重算同一维度时把软删标记解除，
            # 让「重算」= 恢复该行而不是插入第二行（否则会触发唯一键冲突）。
            "deleted_at": None,
        },
    )
    session.execute(stmt)

    # 尾部清理：本日存在但本次结果集里已没有的粒度，说明流水被修正/软删了。
    # 安全边界：只清理本任务（ROLLUP_ACTOR）自己写下的行，绝不碰别的写入方或软删行，
    # 避免「重算任务」变成对全表的破坏性 DELETE。
    keep = {(d.org_id, d.feature_code, d.model_id) for d in totals}
    existing = session.execute(
        select(
            GwUsageDaily.id,
            GwUsageDaily.org_id,
            GwUsageDaily.feature_code,
            GwUsageDaily.model_id,
        ).where(
            GwUsageDaily.usage_date == usage_date,
            GwUsageDaily.deleted_at.is_(None),
            GwUsageDaily.created_by == ROLLUP_ACTOR,
        )
    ).all()
    stale_ids = [
        row_id
        for row_id, org_id, feature_code, model_id in existing
        if (org_id, feature_code, model_id) not in keep
    ]
    deleted = 0
    if stale_ids:
        deleted = int(
            session.execute(delete(GwUsageDaily).where(GwUsageDaily.id.in_(stale_ids))).rowcount
            or 0
        )
    return (len(payload), deleted)


def rollup_day(session: Session, usage_date: date) -> RollupResult:
    """重算一天并落库；返回行数与调用量，便于任务日志与断言。"""
    totals = collect_totals(session, usage_date)
    upserted, deleted = upsert_totals(session, usage_date, totals)
    calls = sum(agg.calls for agg in totals.values())
    result = RollupResult(
        usage_date=usage_date,
        rows=len(totals),
        responsive_calls=calls,
        upserted=upserted,
        deleted_stale=deleted,
        dims=tuple(sorted(totals, key=lambda d: (d.feature_code, str(d.model_id)))),
    )
    session.commit()
    return result