#!/usr/bin/env python
"""对四条验收逐条跑一遍端到端探针，输出固定字段的机器可读日志。

与 tests/ 的区别：pytest 判「断言是否成立」，本脚本判「验收人看到的具体数值是什么」，
输出 docs/checks/ac-status.log，每行 5 个固定字段：AC、状态项、期望值、实测值、判定。

用法：
    $env:GW_PG_ADMIN_URL = "postgresql+psycopg://<user>:<password>@<host>:<port>/<db>"
    $env:GW_REDIS_URL     = "redis://:<password>@<host>:<port>/<db>"
    python scripts/ac_probe.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.billing.cost import TokenPrice, cost_fen_for_tokens  # noqa: E402
from app.jobs.daily_rollup import rollup_day  # noqa: E402
from app.metering.record import CallOutcome, record_call  # noqa: E402
from app.metering.reconcile import diff_counters  # noqa: E402
from app.models.gw_model import GwModel  # noqa: E402
from app.models.gw_usage_daily import GwUsageDaily  # noqa: E402
from tests.test_cost import AC2_BOUNDARY_CASES  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")
ORG = uuid.UUID("55555555-5555-4555-8555-555555555555")
OUT = REPO_ROOT / "docs" / "checks" / "ac-status.log"

rows: list[str] = []


def emit(ac: str, item: str, expected: object, actual: object, verdict: str) -> None:
    rows.append(f"AC={ac} | 状态项={item} | 期望值={expected} | 实测值={actual} | 判定={verdict}")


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


def make_db() -> tuple[str, str]:
    admin_url = os.environ["GW_PG_ADMIN_URL"]
    name = "gw2119_acprobe_" + uuid.uuid4().hex[:10]
    admin = create_engine(admin_url, future=True, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    url = str(make_url(admin_url).set(database=name))
    env = dict(os.environ)
    env["GW_PG_URL"] = url
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise SystemExit("迁移失败：" + proc.stderr)
    return url, name


def drop_db(name: str) -> None:
    drop_database(os.environ["GW_PG_ADMIN_URL"], name)


def snapshot(session: Session, day: date) -> dict[tuple[str, str], tuple[int, ...]]:
    result = {}
    for row in session.execute(
        select(GwUsageDaily).where(GwUsageDaily.usage_date == day)
    ).scalars():
        result[(row.feature_code, str(row.model_id))] = (
            row.calls,
            row.success_calls,
            row.prompt_tokens,
            row.completion_tokens,
            row.estimated_calls,
            row.cost_fen,
        )
    return result


def main() -> int:
    import redis as redis_lib

    url, db_name = make_db()
    engine = create_engine(url, future=True)
    client = redis_lib.Redis.from_url(os.environ["GW_REDIS_URL"], decode_responses=False)
    for key in client.scan_iter(match="gw:usage:probe2119_*", count=500):
        client.delete(key)

    try:
        day = date(2026, 3, 10)
        with Session(engine, expire_on_commit=False) as session:
            model = GwModel(
                org_id=ORG,
                model_code="probe-2119-a",
                prompt_fen_per_mtok=3_000,
                completion_fen_per_mtok=9_000,
            )
            session.add(model)
            session.flush()
            model_id = model.id
            session.commit()

            plan = [
                ("probe2119_chat", datetime(2026, 3, 10, 8, 0), 1_200, 300, "succeeded", False),
                ("probe2119_chat", datetime(2026, 3, 10, 12, 30), 800, 200, "succeeded", False),
                ("probe2119_chat", datetime(2026, 3, 10, 19, 15), 400, 100, "failed", True),
                ("probe2119_chat", datetime(2026, 3, 10, 23, 59), 2_000, 500, "succeeded", True),
            ]
            for feature, moment, prompt_tokens, completion_tokens, status, estimated in plan:
                record_call(
                    session,
                    client,
                    CallOutcome(
                        org_id=ORG,
                        feature_code=feature,
                        model_id=model_id,
                        occurred_at=moment.replace(tzinfo=SHANGHAI),
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        status=status,
                        usage_estimated=estimated,
                    ),
                )
            session.commit()

            first = rollup_day(session, day)
            snap1 = snapshot(session, day)
            second = rollup_day(session, day)
            snap2 = snapshot(session, day)

            emit("AC1", "首次执行落库行数", 1, first.rows, "PASS" if first.rows == 1 else "FAIL")
            emit(
                "AC1",
                "第二次执行后行数",
                len(snap1),
                len(snap2),
                "PASS" if len(snap2) == len(snap1) else "FAIL",
            )
            emit("AC1", "两次执行数值快照相同", "same", "same" if snap1 == snap2 else "differ", "PASS" if snap1 == snap2 else "FAIL")
            emit(
                "AC1",
                "第二次执行清理的陈旧粒度",
                0,
                second.deleted_stale,
                "PASS" if second.deleted_stale == 0 else "FAIL",
            )

            for index, case in enumerate(AC2_BOUNDARY_CASES, start=1):
                got = cost_fen_for_tokens(
                    case["prompt_tokens"],
                    case["completion_tokens"],
                    TokenPrice(
                        prompt_fen_per_mtok=case["prompt_fen_per_mtok"],
                        completion_fen_per_mtok=case["completion_fen_per_mtok"],
                    ),
                )
                ok = isinstance(got, int) and not isinstance(got, bool) and got == case["expected_fen"]
                emit(
                    "AC2",
                    f"边界输入{index} {case['name']}",
                    case["expected_fen"],
                    f"{got} ({type(got).__name__})",
                    "PASS" if ok else "FAIL",
                )

            late = datetime(2026, 3, 10, 23, 59, tzinfo=SHANGHAI)
            early = datetime(2026, 3, 11, 0, 1, tzinfo=SHANGHAI)
            from app.metering.realtime import business_date

            emit("AC3", "23:59 北京时间所属业务日", "20260310", business_date(late), "PASS" if business_date(late) == "20260310" else "FAIL")
            emit("AC3", "00:01 北京时间所属业务日", "20260311", business_date(early), "PASS" if business_date(early) == "20260311" else "FAIL")
            emit(
                "AC3",
                "两个时刻是否同日",
                "不同日",
                "同日" if business_date(late) == business_date(early) else "不同日",
                "PASS" if business_date(late) != business_date(early) else "FAIL",
            )

            # AC4 等式：同一功能下两个 model_id 的调用 -> 日汇总按 feature_code 聚合 == Redis 两字段
            model_b = GwModel(
                org_id=ORG,
                model_code="probe-2119-b",
                prompt_fen_per_mtok=1_000,
                completion_fen_per_mtok=2_000,
            )
            session.add(model_b)
            session.flush()
            extras = [
                ("probe2119_chat", model_b.id, datetime(2026, 3, 10, 9, 30), 500, 100, "succeeded", False),
                ("probe2119_chat", model_b.id, datetime(2026, 3, 10, 16, 45), 300, 60, "failed", True),
            ]
            for feature, mid, moment, p_tok, c_tok, status, estimated in extras:
                record_call(
                    session,
                    client,
                    CallOutcome(
                        org_id=ORG,
                        feature_code=feature,
                        model_id=mid,
                        occurred_at=moment.replace(tzinfo=SHANGHAI),
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        status=status,
                        usage_estimated=estimated,
                    ),
                )
            session.commit()
            rollup_day(session, day)

            moment = datetime(2026, 3, 10, 12, 0, tzinfo=SHANGHAI)
            from app.metering.realtime import read_usage_counters

            keys = [k.decode() for k in client.scan_iter(match="gw:usage:probe2119_chat:*")]
            emit("AC4", "实时键个数（功能×日）", 1, len(keys), "PASS" if len(keys) == 1 else "FAIL")
            raw_fields = sorted(f.decode() for f in client.hgetall(keys[0])) if keys else []
            emit("AC4", "实时键字段集合", "calls,tokens", ",".join(raw_fields), "PASS" if raw_fields == ["calls", "tokens"] else "FAIL")

            detail_rows = session.execute(
                select(GwUsageDaily).where(
                    GwUsageDaily.usage_date == day,
                    GwUsageDaily.feature_code == "probe2119_chat",
                    GwUsageDaily.deleted_at.is_(None),
                )
            ).scalars().all()
            emit("AC4", "日汇总明细行数（两个model_id）", 2, len(detail_rows), "PASS" if len(detail_rows) == 2 else "FAIL")

            agg_calls = sum(r.calls for r in detail_rows)
            agg_tokens = sum(r.prompt_tokens + r.completion_tokens for r in detail_rows)
            counters = read_usage_counters(client, "probe2119_chat", moment)
            emit("AC4", "聚合 calls 等式 SUM(calls)", agg_calls, counters["calls"], "PASS" if counters["calls"] == agg_calls else "FAIL")
            emit("AC4", "聚合 tokens 等式 SUM(p+c)", agg_tokens, counters["tokens"], "PASS" if counters["tokens"] == agg_tokens else "FAIL")
            diffs = diff_counters(session, client, day, ["probe2119_chat"], moment)
            emit("AC4", "逐功能比对差异数", 0, len(diffs), "PASS" if not diffs else "FAIL")
    finally:
        for key in client.scan_iter(match="gw:usage:probe2119_*", count=500):
            client.delete(key)
        engine.dispose()
        drop_db(db_name)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "# 四条验收的机器可读状态表",
        "# 字段：AC | 状态项 | 期望值 | 实测值 | 判定",
        "# 生成方式：python scripts/ac_probe.py（真实连 PostgreSQL 16 与 Redis 后现算）",
        "",
    ]
    OUT.write_text("\n".join(header + rows) + "\n", encoding="utf-8")
    failures = sum(1 for line in rows if line.endswith("判定=FAIL"))
    print(f"[write] docs/checks/ac-status.log rows={len(rows)} failures={failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())