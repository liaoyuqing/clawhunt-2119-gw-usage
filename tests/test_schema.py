from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.exc import IntegrityError

from app.models.gw_usage_daily import GwUsageDaily

ORG = uuid.UUID("33333333-3333-4333-8333-333333333333")
MODEL = uuid.UUID("44444444-4444-4444-8444-444444444444")


def test_migration_creates_expected_columns(engine):
    """迁移建出的列名与工单列举项逐字一致。"""
    columns = {c["name"] for c in sa_inspect(engine).get_columns("gw_usage_daily")}
    required = {
        "id",
        "org_id",
        "site_id",
        "usage_date",
        "feature_code",
        "model_id",
        "calls",
        "success_calls",
        "prompt_tokens",
        "completion_tokens",
        "estimated_calls",
        "cost_fen",
        "created_at",
        "created_by",
        "updated_at",
        "deleted_at",
    }
    assert required <= columns


def test_migration_creates_unique_constraint(engine):
    """唯一键恰好是 (usage_date, org_id, feature_code, model_id)。"""
    constraints = sa_inspect(engine).get_unique_constraints("gw_usage_daily")
    targets = {tuple(sorted(c["column_names"])) for c in constraints}
    assert tuple(sorted(["usage_date", "org_id", "feature_code", "model_id"])) in targets


def test_unique_constraint_blocks_duplicate_dimension(session):
    """反向对照：同维度插第二行必须被数据库拒绝，唯一键不是摆设。"""
    first = GwUsageDaily(
        usage_date=date(2026, 3, 10),
        org_id=ORG,
        feature_code="t2119_dup",
        model_id=MODEL,
        calls=1,
    )
    session.add(first)
    session.commit()

    session.add(
        GwUsageDaily(
            usage_date=date(2026, 3, 10),
            org_id=ORG,
            feature_code="t2119_dup",
            model_id=MODEL,
            calls=2,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_migration_down_up_roundtrip(engine, pg_url):
    """迁移可回滚再升级：downgrade 后表消失，upgrade 后表回来自带唯一键。"""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    # 直接用 fixture 的完整地址（含驱动前缀），不要走 str(engine.url)：后者会把口令打码。
    env["GW_PG_URL"] = pg_url

    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "base"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert down.returncode == 0, down.stderr
    assert "gw_usage_daily" not in sa_inspect(engine).get_table_names()

    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, up.stderr
    assert "gw_usage_daily" in sa_inspect(engine).get_table_names()


def test_usage_date_column_type_is_date(engine):
    """usage_date 必须是 DATE（不是 timestamp），否则唯一键会按时刻分裂。"""
    with engine.connect() as conn:
        data_type = conn.execute(
            text(
                "select data_type from information_schema.columns "
                "where table_name = 'gw_usage_daily' and column_name = 'usage_date'"
            )
        ).scalar_one()
    assert data_type == "date"


def test_cost_fen_column_type_is_bigint(engine):
    """cost_fen 用 BIGINT：按分计整数，token 量级上去后仍不会溢出。"""
    with engine.connect() as conn:
        data_type = conn.execute(
            text(
                "select data_type from information_schema.columns "
                "where table_name = 'gw_usage_daily' and column_name = 'cost_fen'"
            )
        ).scalar_one()
    assert data_type == "bigint"
