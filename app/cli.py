from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime

from app.config import Settings
from app.db import build_engine, build_session_factory
from app.jobs.daily_rollup import previous_business_date, rollup_day


def _parse_date(value: str | None) -> date:
    if value:
        return datetime.strptime(value, "%Y-%m-%d").date()
    return previous_business_date()


def cmd_rollup(args: argparse.Namespace) -> int:
    """手动/定时触发日汇总：默认重算上海时间的昨天。"""
    settings = Settings.from_env()
    engine = build_engine(settings)
    factory = build_session_factory(engine)
    usage_date = _parse_date(args.date)
    try:
        with factory() as session:
            result = rollup_day(session, usage_date)
    finally:
        engine.dispose()
    payload = {
        "usage_date": result.usage_date.isoformat(),
        "rows": result.rows,
        "responsive_calls": result.responsive_calls,
        "upserted": result.upserted,
        "deleted_stale": result.deleted_stale,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def cmd_schedule_note(_: argparse.Namespace) -> int:
    """打印建议的调度配置，供运维照抄到现有调度器，不在本单引入新框架。"""
    print("schedule: cron 0 1 * * *（Asia/Shanghai）")
    print("command: python -m app.cli rollup")
    print("note: 任务可重复执行，重跑同一天结果不变")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app.cli", description="网关用量计量任务")
    sub = parser.add_subparsers(dest="command", required=True)
    rollup = sub.add_parser("rollup", help="重算某业务日期的汇总")
    rollup.add_argument("--date", help="业务日期 YYYY-MM-DD，缺省为重算上海时间的昨天")
    rollup.set_defaults(func=cmd_rollup)
    note = sub.add_parser("schedule-note", help="打印调度配置说明")
    note.set_defaults(func=cmd_schedule_note)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
