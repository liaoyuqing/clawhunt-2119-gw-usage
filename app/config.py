from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    """环境变量缺失或非法时抛出。"""


# 业务时区：工单要求所有「哪天」的划分统一按 Asia/Shanghai。
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")


def _env_int(name: str, default: int) -> int:
    """从环境变量读非负整数；缺省用默认值，非法值直接报错而不是静默取默认。

    运维常量（TTL、批大小）不写死：不同环境的 Redis 容量与库的 IO 能力不同，
    允许部署侧用环境变量覆盖，同时保留工单要求的默认值。
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"环境变量 {name} 必须是整数，实际是 {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"环境变量 {name} 必须为正整数，实际是 {value}")
    return value


# 实时计数 key 的存活时间：默认 40 天（工单要求），可由 GW_USAGE_KEY_TTL_SECONDS 覆盖。
USAGE_KEY_TTL_SECONDS = _env_int("GW_USAGE_KEY_TTL_SECONDS", 40 * 24 * 60 * 60)

# 日汇总任务写入 created_by 的固定标记；重算清理时只删这个标记下的行。
ROLLUP_ACTOR = "system:gw-usage-rollup"

# 成本单价的分母：单价单位是「分 / 百万 token」。
TOKENS_PER_PRICE_UNIT = 1_000_000


@dataclass(frozen=True)
class Settings:
    pg_url: str
    redis_url: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        source = os.environ if env is None else env
        pg_url = (source.get("GW_PG_URL") or "").strip()
        redis_url = (source.get("GW_REDIS_URL") or "").strip()
        missing = [name for name, value in (("GW_PG_URL", pg_url), ("GW_REDIS_URL", redis_url)) if not value]
        if missing:
            raise ConfigError("缺少环境变量: " + ", ".join(missing))
        return cls(pg_url=pg_url, redis_url=redis_url)
