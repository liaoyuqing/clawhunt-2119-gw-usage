from __future__ import annotations

from sqlalchemy import BigInteger, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, BusinessColumnsMixin


class GwModel(Base, BusinessColumnsMixin):
    """模型单价表（对接点）。

    真实实现由网关的「模型注册」工单提供；本单只消费两列单价，故按约定列建最小表并随迁移一起创建，
    便于脱离上游独立验证。单价单位：分 / 百万 token，整数。
    """

    __tablename__ = "gw_models"
    __table_args__ = (UniqueConstraint("org_id", "model_code", name="uq_gw_models_org_code"),)

    model_code: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_fen_per_mtok: Mapped[int] = mapped_column(BigInteger, nullable=False)
    completion_fen_per_mtok: Mapped[int] = mapped_column(BigInteger, nullable=False)
