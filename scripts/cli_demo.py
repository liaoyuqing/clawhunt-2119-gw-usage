#!/usr/bin/env python
"""在临时库里造一批虚构调用，然后**用 CLI** 连跑两次日汇总，把两次输出落成日志。

这条脚本存在的意义：证明「连跑两次结果不变」不只是测试里的函数调用，
而是运维真的会执行的那条命令（python -m app.cli rollup --date ...）本身幂等。

用法：
    $env:GW_PG_ADMIN_URL = "postgresql+psycopg://<user>:<password>@<host>:<port>/<db>"
    $env:GW_REDIS_URL     = "redis://:<password>@<host>:<port>/<db>"
    python scripts/cli_demo.py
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

from app.metering.record import CallOutcome, record_call  # noqa: E402
from app.models.gw_model import GwModel  # noqa: E402
from app.models.gw_usage_daily import GwUsageDaily  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")
ORG = uuid.UUID("66666666-6666-4666-8666-666666666666")
OUT = REPO_ROOT / "docs" / "checks" / "cli-rollup-twice.log"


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


def main() -> int:
    import redis as redis_lib

    admin_url = os.environ["GW_PG_ADMIN_URL"]
    db_name = "gw2119_clidemo_" + uuid.uuid4().hex[:10]
    admin = create_engine(admin_url, future=True, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    admin.dispose()

    db_url = str(make_url(admin_url).set(database=db_name))
    env = dict(os.environ)
    env["GW_PG_URL"] = db_url
    child_env = dict(env)

    lines = ["# CLI 连跑两次日汇总（真实命令，真实数据库）", ""]
    code = 0
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(REPO_ROOT),
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        lines += [
            "## alembic upgrade head",
            "",
            (proc.stdout + proc.stderr).strip(),
            f"EXIT={proc.returncode}",
            "",
        ]
        if proc.returncode != 0:
            raise SystemExit(proc.stderr)

        client = redis_lib.Redis.from_url(os.environ["GW_REDIS_URL"], decode_responses=False)
        engine = create_engine(db_url, future=True)
        with Session(engine, expire_on_commit=False) as session:
            model = GwModel(
                org_id=ORG,
                model_code="clidemo-2119",
                prompt_fen_per_mtok=3_000,
                completion_fen_per_mtok=9_000,
            )
            session.add(model)
            session.flush()
            model_id = model.id
            session.commit()
            plan = [
                ("clidemo_chat", datetime(2026, 3, 10, 8, 0), 1_500, 400, "succeeded", False),
                ("clidemo_chat", datetime(2026, 3, 10, 21, 30), 900, 250, "failed", True),
                ("clidemo_ocr", datetime(2026, 3, 10, 23, 59), 700, 120, "succeeded", False),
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

        for run_index in (1, 2):
            argv = [sys.executable, "-m", "app.cli", "rollup", "--date", "2026-03-10"]
            proc = subprocess.run(
                argv,
                cwd=str(REPO_ROOT),
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            lines += [
                f"## run {run_index}: python -m app.cli rollup --date 2026-03-10",
                "",
                proc.stdout.strip(),
                f"EXIT={proc.returncode}",
                "",
            ]
            if proc.returncode != 0:
                code = proc.returncode
                lines += [proc.stderr.strip(), ""]
                break

        with Session(engine) as session:
            rows = session.execute(
                select(GwUsageDaily)
                .where(GwUsageDaily.usage_date == date(2026, 3, 10))
                .order_by(GwUsageDaily.feature_code)
            ).scalars().all()
            lines += ["## gw_usage_daily after run 2", ""]
            lines.append("feature_code | calls | success_calls | prompt_tokens | completion_tokens | estimated_calls | cost_fen")
            for row in rows:
                lines.append(
                    " | ".join(
                        str(value)
                        for value in (
                            row.feature_code,
                            row.calls,
                            row.success_calls,
                            row.prompt_tokens,
                            row.completion_tokens,
                            row.estimated_calls,
                            row.cost_fen,
                        )
                    )
                )
            lines += [f"row_count={len(rows)}", ""]
        engine.dispose()

        for key in client.scan_iter(match="gw:usage:clidemo_*", count=500):
            client.delete(key)
    finally:
        drop_database(admin_url, db_name)

    lines.append(f"FINAL_EXIT={code}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[write] docs/checks/cli-rollup-twice.log EXIT={code}")
    return code


if __name__ == "__main__":
    sys.exit(main())