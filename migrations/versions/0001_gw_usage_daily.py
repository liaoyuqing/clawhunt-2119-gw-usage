"""gw_usage_daily: daily usage rollup table

本迁移同时建两张「对接点」表：gw_models（单价源）与 gw_call_logs（流水源）。
上游工单到位后这两张表由各自工单负责演进，本单只读，不写业务数据。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_gw_usage_daily"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "gw_models",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("model_code", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(128), nullable=True),
        sa.Column("prompt_fen_per_mtok", sa.BigInteger(), nullable=False),
        sa.Column("completion_fen_per_mtok", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("org_id", "model_code", name="uq_gw_models_org_code"),
    )

    op.create_table(
        "gw_call_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("feature_code", sa.String(64), nullable=False),
        sa.Column("model_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("usage_estimated", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_gw_call_logs_occurred_at", "gw_call_logs", ["occurred_at"])
    op.create_index(
        "ix_gw_call_logs_dim",
        "gw_call_logs",
        ["org_id", "feature_code", "model_id"],
    )

    op.create_table(
        "gw_usage_daily",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("feature_code", sa.String(64), nullable=False),
        sa.Column("model_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("success_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prompt_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("estimated_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_fen", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "usage_date",
            "org_id",
            "feature_code",
            "model_id",
            name="uq_gw_usage_daily_dim",
        ),
    )
    op.create_index(
        "ix_gw_usage_daily_date_org",
        "gw_usage_daily",
        ["usage_date", "org_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_gw_usage_daily_date_org", table_name="gw_usage_daily")
    op.drop_table("gw_usage_daily")
    op.drop_index("ix_gw_call_logs_dim", table_name="gw_call_logs")
    op.drop_index("ix_gw_call_logs_occurred_at", table_name="gw_call_logs")
    op.drop_table("gw_call_logs")
    op.drop_table("gw_models")
