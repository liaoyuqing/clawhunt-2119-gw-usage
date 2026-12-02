from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import BigInteger, Date, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, BusinessColumnsMixin


class GwUsageDaily(Base, BusinessColumnsMixin):
    """按「日期 × 组织 × 功能 × 模型」粒度的日汇总（本单交付表）。

    usage_date 是 Asia/Shanghai 的业务日期；唯一键 (usage_date, org_id, feature_code, model_id)
    保证日汇总任务可重复执行而不产生重复行。
    """

    __tablename__ = "gw_usage_daily"
    __table_args__ = (
        UniqueConstraint(
            "usage_date",
            "org_id",
            "feature_code",
            "model_id",
            name="uq_gw_usage_daily_dim",
        ),
        Index("ix_gw_usage_daily_date_org", "usage_date", "org_id"),
    )

    usage_date: Mapped[date] = mapped_column(Date, nullable=False)
    feature_code: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    estimated_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_fen: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
