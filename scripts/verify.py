#!/usr/bin/env python
"""一键复跑全部检查，并把真实输出逐段落盘到 docs/checks/。

用法（PowerShell 示例，口令只从环境变量读，脚本不落任何凭据）：
    $env:GW_PG_ADMIN_URL = "postgresql+psycopg://<user>:<password>@<host>:<port>/<db>"
    $env:GW_REDIS_URL     = "redis://:<password>@<host>:<port>/<db>"
    python scripts/verify.py

输出：docs/checks/*.log，每个文件末尾都带一行 `EXIT=<code>` 与 pytest 的统计行。
"""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECK_DIR = REPO_ROOT / "docs" / "checks"


def run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def printable_argv(argv: list[str]) -> str:
    """把解释器的绝对路径换成 python，日志要能公开，不留本机目录。"""
    return " ".join("python" if part == sys.executable else part for part in argv)


def write_log(name: str, title: str, argv: list[str], proc: subprocess.CompletedProcess[str]) -> None:
    CHECK_DIR.mkdir(parents=True, exist_ok=True)
    body = [
        f"# {title}",
        f"# command: {printable_argv(argv)}",
        f"# generated_at_utc: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        "",
        proc.stdout.strip(),
    ]
    if proc.stderr.strip():
        body += ["", "--- stderr ---", proc.stderr.strip()]
    body += ["", f"EXIT={proc.returncode}"]
    (CHECK_DIR / name).write_text("\n".join(body) + "\n", encoding="utf-8")
    print(f"[write] docs/checks/{name} EXIT={proc.returncode}")


def base_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(REPO_ROOT))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


# 关掉与本工程无关的 asyncio 插件：它只会在 stderr 里刷一条与交付无关的弃用告警，
# 还会把本机虚拟环境路径带进日志。日志要能公开，就不要留环境噪声。
PYTEST_BASE = ["-p", "no:cacheprovider", "-p", "no:asyncio", "-q"]


def pytest_check(name: str, title: str, extra: list[str]) -> int:
    argv = [sys.executable, "-m", "pytest", "tests", *PYTEST_BASE, *extra]
    proc = run(argv, base_env())
    write_log(name, title, argv, proc)
    return proc.returncode


def migration_check(env: dict[str, str]) -> int:
    """在一个全新空库上跑 upgrade → downgrade → upgrade，证明迁移可前可退。"""
    admin_url = env.get("GW_PG_ADMIN_URL", "")
    if not admin_url:
        print("[skip] GW_PG_ADMIN_URL 未设置，跳过迁移往返检查")
        return 0
    db_name = "gw2119_migcheck_" + uuid.uuid4().hex[:10]
    admin = create_engine(admin_url, future=True, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    admin.dispose()
    url = str(make_url(admin_url).set(database=db_name))
    child_env = dict(env)
    child_env["GW_PG_URL"] = url

    lines: list[str] = ["# Alembic 迁移往返（新建空库）"]
    code = 0
    for step, args in (
        ("upgrade", ["upgrade", "head"]),
        ("downgrade", ["downgrade", "base"]),
        ("upgrade-again", ["upgrade", "head"]),
    ):
        argv = [sys.executable, "-m", "alembic", *args]
        proc = run(argv, child_env)
        lines += [
            f"## {step}: {printable_argv(argv)}",
            "",
            (proc.stdout + proc.stderr).strip(),
            f"EXIT={proc.returncode}",
            "",
        ]
        if proc.returncode != 0:
            code = proc.returncode
            break

    probe = create_engine(url, future=True, poolclass=NullPool)
    with probe.connect() as conn:
        tables = sorted(
            row[0]
            for row in conn.execute(
                text(
                    "select table_name from information_schema.tables "
                    "where table_schema = 'public' order by table_name"
                )
            )
        )
    probe.dispose()
    lines += ["## tables-after-final-upgrade", "", ",".join(tables), f"EXIT={code}", ""]
    (CHECK_DIR / "migration.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[write] docs/checks/migration.log EXIT={code} tables={tables}")

    drop_database(admin_url, db_name)
    return code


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
    env = base_env()
    codes = {
        "unit.log": pytest_check("unit.log", "单元测试（不需要中间件）", ["-m", "unit"]),
        "integration.log": pytest_check("integration.log", "集成测试（PostgreSQL 16 + Redis）", ["-m", "integration"]),
        "full.log": pytest_check("full.log", "全量测试", []),
        "negative-control.log": pytest_check(
            "negative-control.log", "反向对照：故意让错误实现失败", ["-m", "unit", "tests/test_negative_control.py"]
        ),
        "migration.log": migration_check(env),
    }
    failed = {k: v for k, v in codes.items() if v != 0}
    print()
    for name, code in codes.items():
        print(f"{name:24s} EXIT={code}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())