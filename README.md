> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# birding_marsh_rank — 湿地观鸟路线精排与栖息地打散迁徙时效重排

面向湿地野外观鸟者与保护区巡护调度端的纯 Python 3.11 标准库搜索与推荐精排引擎。系统将湿地观鸟请求与涉禽/猛禽/游禽/鸣禽栖息地路线池结合，先后完成上下文解析、在线 Welford 特征归一化、温度缩放精排与 Helmholtz 自由能 OOD 拒识、滑动窗口栖息地打散与最大余额配额守恒、半开 UTC 潮汐迁徙高峰时效重排，以及基于 SQLite WAL 乐观锁策略仓库的配置哈希传播与审计归档。

## 核心架构

1. `birder_ctx_prep`: 观鸟者上下文解析，标准化目标鸟类类群（`waders`、`raptors`、`waterfowl`、`passerines`）、光学器材配置（`spotting_scope`、`binoculars`、`telephoto_lens`）、滩涂步行半径上限与 UTC 观测时间戳。
2. `flock_welford`: 单趟 Welford 在线均值与方差归一化，对鸟群目击密度、阵风稳定度、栈道可达性与滩涂承重度进行防抵消与零方差安全标准化。
3. `trail_fine_ranker`: 平移 LogSumExp / 温度缩放 Softmax 精排（`Decimal` 概率和严格归一），结合 Helmholtz 自由能 OOD 拒识非观鸟查询，并保证动态 Padding 批推理与单条推理数值等价。
4. `habitat_div_mix`: 滑动窗口栖息地与类群打散重排，防止同一栖息地类型连续出现，并采用最大余额法（Hamilton 配额）严格满足目标展示槽位总数守恒。
5. `flyway_win_rerank`: 严格半开 UTC 区间 `[start_utc, end_utc)` 的潮汐与候鸟迁徙高峰窗匹配及指数时间衰减重排，空候选池返回显式状态码。
6. `marsh_pol_store`: SQLite WAL (`BEGIN IMMEDIATE`) 乐观锁策略版本发布与回滚，生成规范 `config_hash` 并同步失效下游精排、时效重排与审计日志缓存。
7. `birding_rank_log`: 绑定 `config_hash` 的湿地观鸟终排单与迁徙窗口审计归档，支持原子化 JSON 导出与只读路径降级兜底。
8. `visit_confirmation`: 从精排终排单投影**可确认到访路线清单**，按共用浅滩 `shoal_id` 的生效配额在 `BEGIN IMMEDIATE` 事务内并发裁定（贪心部分兑现 / 整单原子两种模式），幂等键防回执重试重复占位，保育区段封闭即时清洗待确认清单，并按浅滩核对确认清单与归档占用台账。详见 [docs/VISIT_CONFIRMATION.md](docs/VISIT_CONFIRMATION.md)。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行正常与降级样例演示
PYTHONPATH=src python3 -m birding_marsh_rank.cli demo
PYTHONPATH=src python3 -m birding_marsh_rank.cli degraded

# 启动 HTTP 服务（默认端口 8000，Docker 映射 19216:8000）
PYTHONPATH=src python3 -m birding_marsh_rank.server
```

## HTTP 接口

- `GET /healthz`: 服务健康状态、活跃策略版本与 `config_hash`
- `GET /routes`: 路由清单
- `POST /api/birding/rank`: 执行单条或批处理湿地观鸟路线精排与栖息地打散重排
- `POST /api/birding/policy/publish`: 带乐观锁版本号校验的策略发布
- `POST /api/birding/policy/rollback`: 回滚至历史已发布策略版本
- `GET /api/birding/logs`: 查询已归档观鸟终排审计记录
- `POST /api/birding/visit-lists`: 复用精排入口生成可确认到访路线清单（条目含共用浅滩 `shoal_id` 与保育区段 `section_id`）
- `GET /api/birding/visit/lists`: 查询已生成的到访路线清单；`GET /api/birding/visit/lists/{list_id}` 取单份清单
- `POST /api/birding/visit-confirmations`: 并发安全的清单确认裁定（支持 `Idempotency-Key` 头重试去重，返回 `CONFIRMED`/`PARTIALLY_CONFIRMED`/`REJECTED` 回执）
- `POST /api/birding/visit/quotas` / `GET /api/birding/visit/quotas`: 发布（可调严）/查询生效的共用浅滩配额版本
- `POST /api/birding/visit/closures` / `GET /api/birding/visit/closures`: 发布保育区段临时封闭（自动清洗待确认清单）/查询封闭公告
- `GET /api/birding/visit/reconciliation`: 按共用浅滩核对确认清单与归档占用（`shoal_id`、`as_of_utc` 查询参数）

在 `/api/birding/rank` 请求体中附带 `"include_visit_list": true` 时，精排响应会额外返回 `visit_list`。

## CLI 子命令

- `demo`: 执行正常湿地观鸟与批不变性演示
- `degraded`: 执行非观鸟 OOD 查询、零方差特征、极端 Logit 与空候选池降级演示
- `rank`: 对指定请求 JSON 文件执行精排并输出结构化 JSON
- `publish`: 发布新潮汐权重策略 JSON 文件
- `rollback`: 回滚至指定历史策略版本
- `logs`: 查询审计归档记录
- `visit-demo`: 一键演示共用浅滩清单 → 配额调严 → 并发式确认 → 丢回执重试 → 账实核对 → 区段封闭清洗的完整叙事
- `visit-list`: 对指定观鸟请求 JSON 跑精排并输出可确认到访路线清单
- `visit-confirm`: 对清单/内联条目提交确认裁定（`--idempotency-key` 可指定幂等键；同键重试不重复占位）
- `visit-quota`: 发布生效的共用浅滩配额版本（支持 `expected_version` 乐观锁与调严）
- `visit-closure`: 发布保育区段临时封闭公告并清洗待确认清单
- `visit-reconcile`: 按浅滩核对确认清单与归档占用台账
- `visit-lists`: 列出已存储的到访路线清单
