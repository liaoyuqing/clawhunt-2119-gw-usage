from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Index, String
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, BusinessColumnsMixin


class GwCallLog(Base, BusinessColumnsMixin):
    """调用流水（对接点）。

    真实表由网关调用日志工单提供；本单只读它做日汇总，故按本单消费到的列建最小表，
    列名与语义固定，便于上游替换实现时不必改汇总 SQL。
    """

    __tablename__ = "gw_call_logs"
    __table_args__ = (
        Index("ix_gw_call_logs_occurred_at", "occurred_at"),
        Index("ix_gw_call_logs_dim", "org_id", "feature_code", "model_id"),
    )

    feature_code: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="succeeded")
    usage_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
