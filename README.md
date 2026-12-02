# 网关用量计量：实时计数 + 按功能/模型的日汇总

模型网关的用量账本。三件事：

1. **实时计数**：每次调用完成后在 Redis 里给 `gw:usage:{feature_code}:{yyyymmdd}` 递增计数（calls / tokens 两组字段），TTL 40 天。
2. **日汇总表** `gw_usage_daily`：按「日期 × 组织 × 功能 × 模型」唯一，每日 01:00 从 `gw_call_logs` 重算前一日并 upsert。
3. **成本整数计算**：按 `gw_models` 的「分 / 百万 token」单价，全程整数运算，合计后向上取整到分，不经过任何模型或外部服务。

日期一律按 `Asia/Shanghai` 划分，代码走 `zoneinfo` 换算，不硬编码 `+8`。日期划分只有一个来源：所有时间入参都要求带时区（tz-aware），naive 时间在两处入口（实时计数、日汇总的「昨天」）都直接拒绝，绝不默认按 UTC 或本地时区猜，避免 00:00–08:00 这段算错一天。

## 技术栈

Python 3.11+ · SQLAlchemy 2 · Alembic · PostgreSQL 16 · Redis 7。
本单不引入 Web 框架：交付物是表模型、迁移、任务与计算函数，供网关进程与调度器直接调用。

## 目录

```
app/
├─ billing/cost.py            成本整数计算（向上取整）
├─ metering/realtime.py       Redis 实时计数（key 规则、TTL、递增、读回）
├─ metering/record.py         调用完成后的一次写入：落流水 + 刷计数
├─ metering/reconcile.py      Redis 计数与日汇总按功能聚合后的等式比对
├─ models/                    gw_usage_daily / gw_call_logs / gw_models 三张表
├─ jobs/daily_rollup.py       日汇总任务（重算 + upsert + 陈旧粒度清理）
├─ cli.py                     `python -m app.cli rollup [--date YYYY-MM-DD]`
└─ config.py                  时区、TTL、单价分母等常量与 Settings
migrations/                   Alembic 迁移（唯一键、索引、可回滚）
scripts/verify.py             一键复跑全部检查并落盘 docs/checks/
scripts/ac_probe.py           四条验收的机器可读状态表
tests/                        pytest 用例（unit / integration）
docs/checks/                  真实运行日志（下面每节都引用了具体文件）
```

## 安装

```bash
python -m pip install -r requirements.txt
```

依赖只有四个运行时库（SQLAlchemy / alembic / psycopg / redis）和一个测试库（pytest）。
没有第三方 AI SDK，没有任何会把调用数据发到境外的依赖。

## 实测环境与本地复现

本仓库的 `docs/checks/*.log` 是在下列环境里真实跑出来的，不是手工誊写：

| 组件 | 实测版本 |
| --- | --- |
| Python | 3.11.9 |
| SQLAlchemy / Alembic | 2.0.36 / 1.14.0 |
| psycopg / redis-py / pytest | 3.2.3 / 8.1.0 / 8.3.4 |
| PostgreSQL | 16.16（Linux x86_64） |
| Redis | 7.2.14 |

单元用例（`-m unit`）不需要任何中间件，装完依赖即可跑。集成用例、`scripts/ac_probe.py`、
`scripts/cli_demo.py` **必须**有一个 PostgreSQL 16 与一个 Redis 7，并导出 `GW_PG_ADMIN_URL`
与 `GW_REDIS_URL`；这两个变量缺失时集成用例自动 skip，日志里也就不会有 AC1/AC4 的实测行。

本地复现步骤：

1. 备好一个 PostgreSQL 16 与一个 Redis 7（本机、容器或内网实例均可；容器可用官方镜像 `postgres:16` / `redis:7`）。
2. 导出 `GW_PG_ADMIN_URL`（一个可建库的管理连接）与 `GW_REDIS_URL`，形态见「环境变量」一节。
3. `python -m pip install -r requirements.txt`。
4. `python scripts/verify.py && python scripts/ac_probe.py && python scripts/cli_demo.py`。

三个脚本输出里不含口令、主机与账号，日志可直接随仓库公开。

## 环境变量

配置与口令一律从环境变量读取，仓库里没有任何连接串或凭据。

| 变量 | 用途 | 示例形态 |
| --- | --- | --- |
| `GW_PG_URL` | 业务库连接串（迁移与任务共用） | `postgresql+psycopg://<user>:<password>@<host>:<port>/<db>` |
| `GW_PG_ADMIN_URL` | 测试专用：一个可建库的管理连接，用例会在其中建临时库、跑迁移、用完删库 | 同上 |
| `GW_REDIS_URL` | Redis 连接串 | `redis://:<password>@<host>:<port>/<db>` |

缺 `GW_PG_URL` 时迁移直接报错退出，不会退回某个默认连接串。
缺 `GW_PG_ADMIN_URL` / `GW_REDIS_URL` 时，集成用例自动 skip，单元用例照常跑。

## 迁移

```bash
python -m alembic upgrade head
python -m alembic downgrade base
```

迁移建三张表：`gw_usage_daily`（本单交付表）、`gw_call_logs` 与 `gw_models`（对接点，见下一节）。
`gw_usage_daily` 除工单列举的 `usage_date`、`org_id`、`feature_code`、`model_id`、`calls`、`success_calls`、
`prompt_tokens`、`completion_tokens`、`estimated_calls`、`cost_fen` 外，还带平台统一业务列
`id`、`site_id`、`created_at`、`created_by`、`updated_at`、`deleted_at`。
唯一键为 `(usage_date, org_id, feature_code, model_id)`，另有 `(usage_date, org_id)` 索引供按组织查账。

## 对接点（上游工单未到位时的处理）

两个表由其他工单负责真实实现，本工程按本单消费到的列建了最小可用版本：

| 对接表 | 本单用到的列 | 真实来源 |
| --- | --- | --- |
| `gw_call_logs` | `org_id`、`feature_code`、`model_id`、`occurred_at`、`status`、`usage_estimated`、`prompt_tokens`、`completion_tokens`、`deleted_at` | 网关调用日志工单 |
| `gw_models` | `id`、`org_id`、`prompt_fen_per_mtok`、`completion_fen_per_mtok`、`deleted_at` | 模型注册/单价工单 |

对接方式：上游实现就位后，只要列名与语义不变，汇总 SQL 与成本函数无需改动；
若上游用不同列名，在 `app/models/` 里改成映射即可，`app/jobs/daily_rollup.py` 的查询集中在一处。
单价缺失时任务直接 `LookupError` 失败，**不会**把成本静默记成 0。

## 成本计算

`app/billing/cost.py` 的 `cost_fen_for_tokens(prompt_tokens, completion_tokens, price)`：

```
分子 = prompt_tokens × prompt 单价 + completion_tokens × completion 单价
成本 = ceil(分子 / 1_000_000)     # 全程整数，无浮点
```

对**合计**分子只做一次向上取整，所以 prompt 与 completion 的小数部分不会被各自进位放大；
0 token 或单价为 0 的调用记 0 分。反例见 `tests/test_cost.py::test_cost_is_additive_over_calls`：
先合并 token 再算会比逐条算少收，所以日汇总是逐条算成本再相加。

## 实时计数

key 规则：`gw:usage:{feature_code}:{yyyymmdd}`（hash），**字段仅 `tokens`、`calls` 两个**（严格按工单）：

| 字段 | 含义 |
| --- | --- |
| `tokens` | token 总数（prompt + completion） |
| `calls` | 调用总数（含失败） |

**粒度**：key 里没有 `org_id`、`model_id`，所以它是「功能 × 业务日」的粗粒度累计；
细粒度（含 `org_id`、`model_id`）只存在于 `gw_usage_daily` 表。两种粒度不矛盾，因为按功能聚合后相等：

```
SUM(gw_usage_daily.calls)                    ==  HGET gw:usage:{feature}:{date}  calls
SUM(prompt_tokens + completion_tokens)       ==  HGET gw:usage:{feature}:{date}  tokens
```

`success_calls` / `prompt_tokens` / `completion_tokens` / `estimated_calls` / `cost_fen` 这些派生量
**一律不进实时键**，只在日汇总表里由日汇总任务从 `gw_call_logs` 重算（`estimated_calls` 即
`usage.estimated=true` 的调用数）。这样实时键的键名与字段都严格等于工单要求，日汇总表承担全部细粒度信息。

每次写入都重设 TTL 为 40 天（`USAGE_KEY_TTL_SECONDS`），`metrics` 侧不需要额外清理任务。

## 日汇总任务

```bash
python -m app.cli rollup              # 重算上海时间的昨天
python -m app.cli rollup --date 2026-03-10
python -m app.cli schedule-note       # 打印建议的 cron 配置
```

调度建议：`0 1 * * *`（Asia/Shanghai）执行上一条命令。工程不引入调度框架，交给部署侧已有的 cron / 任务平台。

任务逻辑（`app/jobs/daily_rollup.py`）：

1. 把业务日期换算成 UTC 左闭右开区间 `[前一日 16:00Z, 当日 16:00Z)`，只取该区间内未软删的流水。
2. 按主键分页取流水（每批 `LOG_BATCH_SIZE` 条），按 `(org_id, feature_code, model_id)` 累加 calls / success_calls / tokens / estimated_calls；分页只是分批取数，业务日窗口条件每一批都写在 SQL 里，窗口外的流水一条也不会进入内存。
3. 每条流水用 `cost_fen_for_tokens` 算成本后累加；单价按 model_id 懒加载并缓存，缺单价直接失败。
4. `INSERT ... ON CONFLICT (uq_gw_usage_daily_dim) DO UPDATE` 只**赋值**不累加，因此重跑结果不变。
5. 重跑时把本日已不在结果集里的粒度删掉，修正过流水后不留幽灵行。

幂等性由第 4、5 两步共同保证：反复执行同一天，行数与每个数值都不变。

## 测试

### 一键复跑

```bash
python scripts/verify.py     # 依次跑 unit / integration / full / negative-control / migration，写 docs/checks/*.log
python scripts/ac_probe.py   # 四条验收的机器可读状态表，写 docs/checks/ac-status.log
```

两个脚本都只从环境变量取连接串，输出里不含口令、主机与账号。

### 分项命令与预期输出

| 命令 | 预期 | 实测日志 |
| --- | --- | --- |
| `python -m pytest tests -q -m unit` | `31 passed, 19 deselected` | `docs/checks/unit.log` |
| `python -m pytest tests -q -m integration` | `6 passed, 44 deselected` | `docs/checks/integration.log` |
| `python -m pytest tests -q` | `50 passed` | `docs/checks/full.log` |
| `python -m pytest tests -q -m unit tests/test_negative_control.py` | `7 passed` | `docs/checks/negative-control.log` |
| `python -m alembic upgrade head` → `downgrade base` → `upgrade head` | 三次 `EXIT=0`，终态含 `gw_usage_daily` | `docs/checks/migration.log` |
| `python scripts/ac_probe.py` | `rows=18 failures=0` | `docs/checks/ac-status.log` |

集成用例每次自建一个带随机后缀的临时库（`gw2119_verify_*` / `gw2119_acprobe_*` / `gw2119_clidemo_*`），
结束时按这个名字精准删除：只对本进程连上的会话 `pg_terminate_backend`，再 `DROP DATABASE IF EXISTS "<名字>"`。
语句**不带 `WITH (FORCE)`**——带 FORCE 会在还有别的连接时替我们把对方踢掉，容易误伤同实例上的其它库；
不带 FORCE 时若有陌生连接连着它，删除会报错而不是越权。库名带随机后缀 + 精准匹配，保证了只动本进程自己建的库。
服务器上已有的任何库与表一条都不读写；Redis 只用 `gw:usage:` 前缀且用例前后各清一次。

### 四条验收与用例对照

| 验收 | 用例 |
| --- | --- |
| AC1 日汇总连跑两次数值不变 | `tests/test_rollup_idempotent.py::test_ac1_rollup_twice_is_idempotent` 等 4 条 |
| AC2 5 组边界输入整数分且向上取整正确 | `tests/test_cost.py::test_ac2_cost_boundary_cases`（5 组参数化） |
| AC3 23:59 与 00:01 分属不同日期 | `tests/test_business_date.py::test_ac3_2359_and_0001_fall_on_different_days` 等 |
| AC4 Redis 计数与日汇总一致 | `tests/test_realtime_consistency.py::test_ac4_aggregated_rollup_equals_realtime_across_two_models`（同一功能两个 model_id，聚合等式 + 明细 2 行 + 实时键 1 个）等 6 条 |

除 pytest 外还有两份「人看的」证据：`docs/checks/ac-status.log`（四条验收逐项的期望值 / 实测值 / 判定）
与 `docs/checks/cli-rollup-twice.log`（真实 CLI 连跑两次的输出与落库结果）。

反向对照（故意让错误实现失败）在 `tests/test_negative_control.py`：
按 UTC 切日、成本向下取整、浮点除法、累加式 upsert 四种错误实现都被明确的断言挡下。

## 未纳入本单的范围

- 不做鉴权、不做 HTTP 接口：本单交付物是计量内核，网关进程内直接调用 `record_call` / `rollup_day`。
- 不做历史数据回填：`gw_usage_daily` 从首次执行起累积，重算只针对指定业务日期。
- 不做单价变更的历史版本：`gw_models` 存当前单价，改价后的历史重算会用新单价（上游单价表若有生效区间，汇总侧改一次查询即可）。