# 到访路线清单确认与共用浅滩配额裁定 (`visit_confirmation`)

> 本文档描述在既有湿地观鸟精排链路之上新增的「可确认到访路线清单」子系统。
> 实现位于 `src/birding_marsh_rank/visit_confirmation/`，通过 `MarshRankingPipeline.visit_service`
> 统一装配，并暴露 CLI 与 HTTP 入口。全部能力仅依赖 Python 3.11 标准库与既有 SQLite WAL 存储。

## 1. 业务问题与不变式

精排 + 栖息地打散后的高分终排单仍可能让多条路线落入**同一片浅滩**（`shoal_id`）。
例如随仓样例 `sample_data/estuary_trails_normal.json` 的 6 条终排路线中，
`trail-outer-sandspit-01`、`trail-west-siltbank-06`、`trail-east-salicornia-03`
三条分属 mudflat / saltmarsh 两个栖息地槽位，却共用 `outer-mudflat-sector` 浅滩。

子系统把终排单投影为一份可确认的**到访路线清单**，并保证：

1. **清单可确认**：清单条目携带 `shoal_id`（占用配额的共用浅滩）与 `section_id`（保育区段），
   顺序沿用精排终排名次。
2. **配额守恒**：每次确认在单个 `BEGIN IMMEDIATE` 事务内读取**当前生效配额版本**与归档占用，
   新确认占用严格不超过 `配额 − 已归档占用` 的剩余名额；并发确认由 SQLite 写锁 + 进程锁串行化，
   不会超卖。
3. **重试幂等**：同一 `idempotency_key`（或 `Idempotency-Key` 头、或请求自身的稳定 `request_id`）
   的回执丢失重试返回同一张回执，不重复写入占用台账；同键不同意图返回 `IDEMPOTENCY_KEY_MISMATCH`（HTTP 409）。
4. **封闭区段清零**：保育区段临时封闭发布后，仍处于待确认状态的清单会被即时清洗，
   移除触及封闭区段的条目并写入 `excluded_items`（`SECTION_CLOSED`）；确认事务内还会再做一次
   封闭校验作为纵深防御。已确认（含部分确认）的历史清单不被追溯改写。
5. **账实核对**：`visit-reconcile` / `GET /api/birding/visit/reconciliation` 按浅滩汇总
   「确认清单回执中的占用」与「占用台账归档行」，输出 `matched` 与差异明细。

## 2. 资源标识解析

每条清单条目同时拥有两个资源坐标：

- `shoal_id`：配额与占用的计费资源（一片共用浅滩）。解析优先级：
  原始请求 trail 的 `shoal_id` / `shoal` / `shoal_ref` / `mudflat_shoal_id` / `flat_id`
  → 生效配额载荷中的 `shoal_group_map`（区段/zone → 浅滩归并）→ 回退为 `section_id`/`zone_id`。
- `section_id`：保育区段（封闭公告的作用域）。解析优先级：
  原始请求 trail 的 `section_id` / `conservation_section_id` / `sector_id` → 精排结果的 `zone_id`。

因此既有样例无需改造即可演示共用浅滩：三条 `zone_id=outer-mudflat-sector` 的路线自动归并到
同一 `shoal_id=outer-mudflat-sector`；新样例 `sample_data/visit_shared_shoal_request.json`
则显式给出 `shoal_id=shoal-east-tidal-flat` 与 `sec-east-flat-core` / `sec-east-flat-buffer`
两个保育区段。

时间一律要求显式时区偏移并归一为 UTC `YYYY-MM-DDTHH:MM:SZ`；封闭窗口与潮汐窗口一样采用
严格半开区间 `[closed_from_utc, reopen_at_utc)`。

## 3. 清单生命周期

```
rank_single(...)  ──► build_list_from_rank(...)  ──► visit_route_lists (READY_FOR_CONFIRMATION)
                                                         │
              publish_closure(section)                   │ confirm(...)
              清洗所有待确认清单                          ▼
        READY_FOR_CONFIRMATION ──► ADJUSTED_BY_CLOSURE   回执 decision:
                                                         CONFIRMED / PARTIALLY_CONFIRMED / REJECTED
```

- 清单 ID 由 `request_id + config_hash + observation_utc + 终排 trail_ids` 的规范摘要决定，
  同一精排结果重复出清单得到同一 `list_id`（upsert）。
- 清单 JSON 同时持久化到 SQLite `visit_route_lists.list_json`，并在配置了 `export_dir` 时
  原子导出 `visit_lists/<list_id>.json`。
- 确认时可引用 `list_id`（使用清单内条目与名次顺序），也可直接提交内联 `items`。
  `party_size`（默认 1）会乘到每条目的占用名额上；条目自身的 `occupancy` 优先作为基础名额。

## 4. 配额版本与裁定模式

### 4.1 生效配额

`visit_quota_versions` / `visit_quota_state` 保存版本化、规范 SHA-256 哈希绑定的浅滩配额集，
支持 `expected_version` 乐观锁（缺省则直接追加新版本）。发布调严配额即产生新版本，
之后的确认一律按**新版本**计算剩余；回执与台账行记录 `quota_version` / `quota_config_hash`。

配额载荷支持三种写法：

```json
{ "expected_version": 1, "quotas": { "shoal-a": 2 }, "default_quota": 8 }
```

```json
{ "expected_version": 1, "quota_set": { "quota_set_id": "...", "quotas": { "shoal-a": 2 } } }
```

```json
{ "quota_rows": [ { "shoal_id": "shoal-a", "quota": 3, "visit_date": "2026-12-07" } ] }
```

管线启动时以 `configs/shoal_visit_quota.json` 播种 v1；直接构造 `VisitConfirmationService(store)`
且无种子文件时使用 `default_quota=10` 的内置基线，保证开箱可运行。

调严到低于历史已占用时，`remaining_quota` 可能为负：此时**新**确认全部被拒，
核对报告如实展示 `quota - archived_occupancy`，不篡改历史占用。

### 4.2 两种裁定模式

- `mode="greedy"`（默认）：按清单名次/请求顺序逐条裁定。封闭条目以 `SECTION_CLOSED` 拒绝；
  占用超过该浅滩当前剩余时以 `QUOTA_REMAINING_EXHAUSTED` 拒绝；可容纳则立即计入事务内 `used`。
  最终 `decision` 为 `CONFIRMED`（全部 admitted）、`PARTIALLY_CONFIRMED`（部分）或 `REJECTED`（零条）。
  这对应「系统裁定哪些清单条目还能兑现」，最大化可成行访客。
- `mode="atomic"`（或 `require_full_list=true`）：先聚合每个浅滩的整单需求并校验封闭，
  任一浅滩不足或任一条目触及封闭区段则整单拒绝、零占用，拒绝原因分别为
  `SHOAL_QUOTA_EXCEEDED` / `SECTION_CLOSED`；全部满足才一次性写入。

### 4.3 并发与幂等实现

`VisitConfirmationLedger.commit_confirmation` 在
`MarshWalStore.immediate_transaction()`（进程级 `RLock` + `BEGIN IMMEDIATE`）内完成：

1. 按 `idempotency_key` 查 `visit_confirmation_requests`：命中且 `request_hash` 相同 →
   直接返回原回执（`replayed=true`，无任何写入）；哈希不同 → 409。
2. 读取活跃配额版本、全部封闭公告（按 `as_of_utc` 过滤）、
   `visit_occupancy_ledger` 按浅滩汇总的已提交占用。
3. 纯函数 `adjudicator.adjudicate(...)` 产出 admitted/rejected 行与裁定后配额快照。
4. 同事务写入幂等请求行、确认回执行、每条 admitted 行的占用台账，并回写清单状态。

跨进程同键竞争由主键约束兜底：`sqlite3.IntegrityError` 后回读已提交回执返回。
重试指纹只覆盖稳定意图（身份、模式、`party_size`、条目 `(order,trail,shoal,section,occupancy)`）；
仅当调用方显式给出 `visit_utc` 时才纳入指纹，避免默认「当前时间」使相同重试被误判为不同请求。

## 5. 封闭公告与待确认清单清洗

`POST /api/birding/visit/closures`（或 CLI `visit-closure`）接受单条公告、
`{"closures": [...]}` 或裸数组。字段：`section_id`（必填，亦接受 `conservation_section_id`/`zone_id`）、
`closure_id`（缺省生成）、`reason`、`closed_from_utc`（缺省当前 UTC）、`reopen_at_utc`（可空，
必须严格晚于起点）、`status=ACTIVE|LIFTED`。

提交后服务在同一存储上开启事务，扫描所有 `READY_FOR_CONFIRMATION` / `ADJUSTED_BY_CLOSURE` 清单，
把命中活跃封闭索引的条目移入 `excluded_items`（附 `closure_id` 与原因），重算 `shoal_projection`
并置状态为 `ADJUSTED_BY_CLOSURE`；响应回传 `sanitized_list_ids` 与 `removed_item_count`。

## 6. 核对（Reconciliation）

`VisitConfirmationService.reconcile(shoal_id=None, as_of_utc=None)` 与
`GET /api/birding/visit/reconciliation` 输出每个浅滩：

| 字段 | 来源 |
|---|---|
| `confirmed_list_occupancy` | 全部回执 `confirmed_items[*].occupancy` 按浅滩汇总 |
| `archived_occupancy` | `visit_occupancy_ledger.occupancy_delta` 按浅滩 `SUM` |
| `quota` / `remaining_quota` | 当前生效配额版本 |
| `matched` | 两者相等 |

全局 `discrepancies` 还包含 `RECEIPT_LEDGER_MISMATCH`（单张回执确认数与台账行数/占用不一致）
与 `OCCUPANCY_MISMATCH`（浅滩维度账实不符）。配置导出目录时报告原子导出为
`visit_reconciliation/reconciliation-<hash>.json`（`EXPORT_IO_DEGRADED` 时只读降级，不抛未捕获 I/O）。

## 7. 对外入口

### HTTP（标准库 `ThreadingHTTPServer`，与既有接口同构）

| 方法 | 路径（含兼容别名） | 说明 |
|---|---|---|
| `POST` | `/api/birding/visit-lists`（`/api/birding/visit/lists`、`/api/birding/route-lists`） | 请求体同 `/api/birding/rank`，跑完整精排链并返回可确认清单 |
| `GET` | `/api/birding/visit/lists` | 已存清单摘要（`status`/`limit` 查询参数） |
| `GET` | `/api/birding/visit/lists/{list_id}` | 单份清单完整 JSON；不存在 404 `VISIT_LIST_NOT_FOUND` |
| `POST` | `/api/birding/visit-confirmations`（`/api/birding/visit/confirmations`、`/api/birding/visit/confirm`、`/api/birding/route-confirmations`） | 裁定确认；支持 `Idempotency-Key` 头 |
| `POST` | `/api/birding/visit/quotas`（`/api/birding/visit-quota`、`/api/birding/shoal-quotas`） | 发布生效浅滩配额版本 |
| `GET` | `/api/birding/visit/quotas` | 当前生效配额 |
| `POST` | `/api/birding/visit/closures`（`/api/birding/visit-closure`、`/api/birding/section-closures`） | 发布封闭公告并清洗待确认清单 |
| `GET` | `/api/birding/visit/closures` | 封闭公告列表 |
| `GET` | `/api/birding/visit/reconciliation`（`/api/birding/visit/reconcile`） | 账实核对，可选 `shoal_id`、`as_of_utc` |

### CLI

```sh
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-demo
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-list     --input sample_data/estuary_trails_normal.json
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-quota   --input sample_data/visit_quota_patch.json
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-confirm --input sample_data/visit_confirmation_example.json
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-closure  --input sample_data/visit_closure_notice.json
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-reconcile [--shoal-id ID] [--as-of-utc TS]
PYTHONPATH=src python3 -m birding_marsh_rank.cli visit-lists [--status STATUS] [--limit N]
```

别名子命令：`route-list`、`route-confirm`、`shoal-quota`、`closure`、`reconcile`、`route-lists`
等（见 `cli.py::_VISIT_CLI_COMMAND_ALIASES`）。

### Python API

```python
from birding_marsh_rank.cli import MarshRankingPipeline

pipeline = MarshRankingPipeline(db_path="/tmp/marsh.sqlite3", export_dir="/tmp/exports")
visit_list = pipeline.create_visit_list(request_payload)          # 精排入口 -> 清单
receipt     = pipeline.confirm_visit(confirmation_payload)        # 幂等裁定
pipeline.publish_visit_quota(quota_payload)                        # 调严配额
pipeline.publish_section_closure(closure_payload)                  # 封闭 + 清洗
report      = pipeline.reconcile_visit_occupancy(shoal_id="...")   # 核对
```

也可直接使用 `birding_marsh_rank.visit_confirmation.VisitConfirmationService(store, export_dir, quota_seed_path)`；
`birding_marsh_rank.visit_confirm`、`route_confirmation`、`route_confirm`、`visit_list`、
`shoal_quota`、`visit_route_confirm` 等包为同一实现的兼容别名。

在既有 `POST /api/birding/rank` 或 `pipeline.rank_single(payload)` 的请求中附带
`"include_visit_list": true`（或 `build_visit_list` / `confirmable_visit_list` / `visit_list` 真值），
响应会额外包含 `visit_list` 字段，实现「精排入口直接出清单」。

## 8. 错误码

| 错误码 | 触发条件 | HTTP |
|---|---|---|
| `MISSING_SHOAL_QUOTAS` / `INVALID_SHOAL_QUOTA` / `INVALID_DEFAULT_QUOTA` | 配额载荷缺失或名额非非负整数 | 400 |
| `STALE_SHOAL_QUOTA_VERSION` | `expected_version` 与当前活跃配额版本不符 | 400 |
| `VISIT_QUOTA_UNINITIALIZED` | 确认时无任何生效配额版本 | 400 |
| `MISSING_SECTION_ID` / `INVALID_CLOSURE_WINDOW` / `INVALID_CLOSURE_STATUS` | 封闭公告字段非法或窗口倒挂 | 400 |
| `CLOSURE_NOT_FOUND` / `VISIT_LIST_NOT_FOUND` | 提升封闭或读取清单目标不存在 | 404 |
| `MISSING_CONFIRMATION_ITEMS` / `EMPTY_CONFIRMATION_ITEMS` / `INVALID_CONFIRMATION_MODE` / `INVALID_PARTY_SIZE` / `INVALID_OCCUPANCY` | 确认请求结构非法 | 400 |
| `IDEMPOTENCY_KEY_MISMATCH` | 同一幂等键提交了不同确认意图 | 409 |
| `CONFIRMATION_CONFLICT` | 跨进程主键竞争后未回读到回执 | 500（兜底） |
| `QUOTA_REMAINING_EXHAUSTED` / `SHOAL_QUOTA_EXCEEDED` / `SECTION_CLOSED` | 裁定结果中的条目拒绝原因（回执内，非接口错误） | 200（回执 `decision=REJECTED/PARTIALLY_CONFIRMED`） |

## 9. 验证

- `tests/test_visit_confirmation.py`：22 个用例覆盖清单生成与共用浅滩分组、贪心/原子裁定、
  调严配额、线程并发不变式、同键并发重试一次占位、键冲突、封闭过滤/清洗/时间窗、
  账实核对与漂移检测、HTTP 全链路（含 `Idempotency-Key` 重试与 409/404）、
  CLI `visit-demo` 与跨进程样例流（含别名命令）。
- 全量 `pytest -q` / `unittest discover`：70 个用例全部通过（原 48 + 新增 22）。
- `python -m birding_marsh_rank.cli visit-demo` 可在临时库上复现完整叙事。
