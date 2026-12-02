from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import redis as redis_lib
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parents[1]

# 测试库与日志都不带口令：连接串只从环境变量来，脚本里不写死。
# GW_PG_ADMIN_URL 指向一个可建库的管理连接（默认库随意，本工程只借它 CREATE/DROP 临时库）。
PG_ADMIN_URL = os.environ.get("GW_PG_ADMIN_URL", "")
REDIS_URL = os.environ.get("GW_REDIS_URL", "")


def drop_database(admin_url: str, db_name: str) -> None:
    """先断开该库上的会话再删除，不带 WITH (FORCE)。

    临时库名带随机后缀（见建库处），这里只按这个名字精准删除；不带 FORCE 意味着
    若还有别的会话连着它，删除会报错而不是替我们把别人踢掉，宁可失败也不越权。
    """
    import psycopg

    dsn = make_url(admin_url).set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{db_name}"')


def pytest_collection_modifyitems(config, items):
    if PG_ADMIN_URL and REDIS_URL:
        return
    skip = pytest.mark.skip(reason="缺少 GW_PG_ADMIN_URL / GW_REDIS_URL，跳过中间件用例")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def pg_url() -> str:
    """建一个一次性测试库并跑完迁移；结束后整库删除，不碰服务器上已有的任何库。"""
    if not PG_ADMIN_URL:
        pytest.skip("缺少 GW_PG_ADMIN_URL")
    db_name = "gw2119_verify_" + uuid.uuid4().hex[:12]
    admin_engine = create_engine(
        PG_ADMIN_URL, future=True, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    with admin_engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    admin_engine.dispose()

    admin_url = make_url(PG_ADMIN_URL)
    url = str(admin_url.set(database=db_name))
    env = dict(os.environ)
    env["GW_PG_URL"] = url
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                "alembic upgrade head 失败\nSTDOUT:\n" + completed.stdout + "\nSTDERR:\n" + completed.stderr
            )
        yield url
    finally:
        # 先断开本库会话再删除；不带 FORCE，避免误伤同实例上其它库的连接。
        with contextlib.suppress(Exception):
            drop_database(PG_ADMIN_URL, db_name)


@pytest.fixture(scope="session")
def engine(pg_url: str):
    eng = create_engine(pg_url, future=True, pool_pre_ping=True)
    yield eng
    eng.dispose()


@pytest.fixture()
def clean_tables(engine):
    """每个用例前清空业务表，用例之间互不影响。"""
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE TABLE gw_usage_daily, gw_call_logs, gw_models"))
    yield


@pytest.fixture()
def session(engine, clean_tables):
    with Session(engine, expire_on_commit=False) as sess:
        yield sess


@pytest.fixture(scope="session")
def redis_client() -> redis_lib.Redis:
    if not REDIS_URL:
        pytest.skip("缺少 GW_REDIS_URL")
    client = redis_lib.Redis.from_url(REDIS_URL, decode_responses=False)
    client.ping()
    return client


@pytest.fixture()
def clean_redis(redis_client):
    """只清本单用例用到的 key 前缀，避免碰到共享实例上别人的数据。"""
    pattern = "gw:usage:t2119_*"
    for key in redis_client.scan_iter(match=pattern, count=500):
        redis_client.delete(key)
    yield
    for key in redis_client.scan_iter(match=pattern, count=500):
        redis_client.delete(key)


def seed_model(session: Session, org_id: uuid.UUID, code: str, prompt_fen: int, completion_fen: int) -> uuid.UUID:
    """插入一条单价，返回 model_id。"""
    from app.models.gw_model import GwModel

    model = GwModel(
        org_id=org_id,
        model_code=code,
        display_name="虚构模型 " + code,
        prompt_fen_per_mtok=prompt_fen,
        completion_fen_per_mtok=completion_fen,
    )
    session.add(model)
    session.flush()
    return model.id


def count_rows(session: Session, usage_date=None) -> int:
    from app.models.gw_usage_daily import GwUsageDaily

    stmt = select(GwUsageDaily.id)
    if usage_date is not None:
        stmt = stmt.where(GwUsageDaily.usage_date == usage_date)
    return len(session.execute(stmt).scalars().all())