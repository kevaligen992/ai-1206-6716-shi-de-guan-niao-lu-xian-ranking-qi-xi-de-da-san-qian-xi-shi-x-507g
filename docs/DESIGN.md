# 湿地观鸟路线精排与栖息地打散迁徙时效重排 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向湿地野外观鸟检索场景的纯 Python 3.11 标准库精排与重排后端引擎，串联上下文标准化、在线 Welford 特征归约、校准自由能拒识精排、栖息地打散配额守恒、半开潮汐时效重排、SQLite WAL 版本化策略传播，以及基于共用浅滩配额与幂等回执的可确认到访路线清单裁定、保育区段封闭清洗和账实核对。
- 目标场景：湿地野外观鸟者与保护区巡护调度人员根据目标鸟类类群（涉禽、猛禽、水鸟、林栖鸣禽）、光学器材配置与滩涂可达半径，在潮汐涨落与候鸟过境时段内获得栖息地均衡、时效贴合的观鸟路线终排单。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `birder_ctx_prep` | 观鸟者类群、光学器材、UTC 时间与滩涂半径过滤 | `BirderContextService` | `src/birding_marsh_rank/birder_ctx_prep/ctx_normalizer.py` | `tests/test_birder_ctx_prep.py` |
| `flock_welford` | 鸟群密度、阵风稳定度、栈道可达性与滩涂承重 Welford 归约 | `FlockWelfordService` | `src/birding_marsh_rank/flock_welford/welford_scaler.py` | `tests/test_flock_welford.py` |
| `marsh_pol_store` | SQLite WAL 乐观锁策略发布/回滚与 `config_hash` 传播 | `POST /api/birding/policy/publish` / `CLI publish` | `src/birding_marsh_rank/marsh_pol_store/policy_ledger.py` | `tests/test_marsh_pol_store.py` |
| `trail_fine_ranker` | 平移 LogSumExp 校准精排、Helmholtz OOD 拒识与批不变性 | `POST /api/birding/rank` / `CLI rank` | `src/birding_marsh_rank/trail_fine_ranker/energy_scorer.py` | `tests/test_trail_fine_ranker.py` |
| `habitat_div_mix` | 滑动窗口栖息地打散与最大余额（Hamilton）配额守恒 | `HabitatDiversityService` | `src/birding_marsh_rank/habitat_div_mix/quota_mixer.py` | `tests/test_habitat_div_mix.py` |
| `flyway_win_rerank` | 严格半开 UTC `[start, end)` 潮汐迁徙窗匹配与指数新鲜度衰减 | `FlywayWindowRerankService` | `src/birding_marsh_rank/flyway_win_rerank/tidal_decay.py` | `tests/test_flyway_win_rerank.py` |
| `birding_rank_log` | `config_hash` 绑定终排单审计归档与原子化 JSON 导出 | `GET /api/birding/logs` / `CLI logs` | `src/birding_marsh_rank/birding_rank_log/slate_archive.py` | `tests/test_birding_rank_log.py` |
| `visit_confirmation` | 精排终排单投影可确认到访清单、共用浅滩生效配额并发裁定、幂等回执、保育封闭清洗与账实核对 | `POST /api/birding/visit-lists` / `POST /api/birding/visit-confirmations` / `GET /api/birding/visit/reconciliation` / `CLI visit-list`·`visit-confirm`·`visit-quota`·`visit-closure`·`visit-reconcile` | `src/birding_marsh_rank/visit_confirmation/`（`contracts.py`、`list_builder.py`、`adjudicator.py`、`ledger.py`、`service.py`） | `tests/test_visit_confirmation.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 极端高置信或大偏移 Logits 评分 | `exp(x)` 上溢 `inf`、下溢 `0/0` 及浮点求和概率不归一 | 采用减去最大缩放 Logit 的平移 LogSumExp，并使用 `Decimal` 量化残差吸收保证概率和恒等于 `1` | `src/birding_marsh_rank/trail_fine_ranker/energy_scorer.py` | `tests/test_trail_fine_ranker.py::TestTrailFineRanker::test_shifted_logsumexp_extreme_logits` |
| 大常数偏移或零方差鸟群特征 | 传统二阶矩方差减法产生负方差 `NaN` 或零方差除零崩溃 | 单趟在线 Welford 更新与 Chan 并行归并，标准差采用 `sqrt(var + eps)` 且零方差维度归零输出 | `src/birding_marsh_rank/flock_welford/welford_scaler.py` | `tests/test_flock_welford.py::TestFlockWelford::test_large_offset_and_zero_variance_safety` |
| 非观鸟查询与未校准高置信 | 分布外文本（如室内商业体）在窄候选池下触发高 Softmax 置信误放行 | 结合领域词表对齐度与 Helmholtz 自由能阈值双重拦截并产出 `OOD_REJECTED` | `src/birding_marsh_rank/trail_fine_ranker/energy_scorer.py` | `tests/test_trail_fine_ranker.py::TestTrailFineRanker::test_ood_non_birding_query_rejected` |
| 动态批补齐推理偏差 | 变长路线池补齐成矩形批次后，补齐占位符或跨样本统计污染有效路线分数 | 批推理严格按单样本独立统计并传播显式 `is_padded` 掩码，确保与单条推理等价 | `src/birding_marsh_rank/trail_fine_ranker/service.py` | `tests/test_trail_fine_ranker.py::TestTrailFineRanker::test_batch_invariance_with_padding` |
| 栖息地配额取整尾差与连屏 | 比例乘以槽位数各自取整导致总槽位丢失，或高分同栖息地连续霸屏 | 最大余额法（Hamilton）按小数余数降序补齐并严格守恒 `sum == target_slots`，配合滑动窗口错峰 | `src/birding_marsh_rank/habitat_div_mix/quota_mixer.py` | `tests/test_habitat_div_mix.py::TestHabitatDivMix::test_hamilton_quota_conservation` |
| 潮汐时段跨时区与端点重叠 | `Z` 与 `+08:00` 时区混写或 `[start, end]` 闭区间在交界点重复命中 | 全量强制转 UTC 并以 `[start_utc, end_utc)` 严格半开区间判定，拒绝起止倒挂区间 | `src/birding_marsh_rank/flyway_win_rerank/tidal_decay.py` | `tests/test_flyway_win_rerank.py::TestFlywayWinRerank::test_half_open_boundary_and_timezone_normalization` |
| 并发策略更新与下游陈旧缓存 | 过期版本号覆盖新策略，或策略换版后下游仍命中旧配置缓存 | `BEGIN IMMEDIATE` 校验 `expected_version`，非递归 DAG 环检测并刷新 `config_hash` 同步失效三处下游缓存 | `src/birding_marsh_rank/core/marsh_wal_store.py` | `tests/test_marsh_pol_store.py::TestMarshPolStore::test_optimistic_lock_and_config_hash_invalidation` |
| 打散后高分路线共用同一片浅滩 | 栖息地打散只保证栖息地/连屏约束，同区多条路线仍争抢同一浅滩名额 | 清单条目解析 `shoal_id`（显式字段优先，否则按 `shoal_group_map`/`zone_id` 归并），配额按浅滩版本化生效，确认事务内按剩余名额逐条/整单裁定 | `src/birding_marsh_rank/visit_confirmation/adjudicator.py`、`ledger.py` | `tests/test_visit_confirmation.py::TestQuotaAdjudication` |
| 多单并发确认与配额调严 | 并发 check-then-act 超卖；调严后仍按旧配额放行 | 单个 `BEGIN IMMEDIATE` + 进程 RLock 串行化「读配额/占用→裁定→写回执与台账」，新占用不得超过生效配额剩余；配额版本乐观锁发布，确认记录 `quota_version` | `src/birding_marsh_rank/visit_confirmation/ledger.py::VisitConfirmationLedger::commit_confirmation` | `tests/test_visit_confirmation.py::TestIdempotencyAndConcurrency::test_concurrent_distinct_confirmations_never_exceed_quota` |
| 回执丢失后同一请求重试 | 客户端重试导致重复占位 | `idempotency_key` 主键 + 稳定意图 `request_hash`：同键同意图返回原回执且零新增台账；同键异意图 409；跨进程主键竞争回读已提交回执 | `src/birding_marsh_rank/visit_confirmation/service.py`、`ledger.py` | `tests/test_visit_confirmation.py::TestIdempotencyAndConcurrency::test_retry_same_request_returns_receipt_without_double_occupancy` |
| 保育区段临时封闭 | 待确认清单仍携带封闭区段，访客照单前往受阻 | 封闭公告半开时间窗匹配；发布即事务清洗所有待确认清单（移除条目+登记 `excluded_items`+重算投影），确认事务内二次校验 | `src/birding_marsh_rank/visit_confirmation/ledger.py::sanitize_pending_lists` | `tests/test_visit_confirmation.py::TestConservationClosure` |
| 确认清单与归档占用不一致 | 回执、台账、导出可能漂移，无法对账 | 按浅滩双口径汇总回执确认占用与台账 `SUM(occupancy_delta)`，产出 `matched` 与 `OCCUPANCY_MISMATCH`/`RECEIPT_LEDGER_MISMATCH`，支持原子导出核对报告 | `src/birding_marsh_rank/visit_confirmation/ledger.py::collect_reconciliation`、`service.py::reconcile` | `tests/test_visit_confirmation.py::TestReconciliation` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：策略每次发布严格递增版本号并在 SQLite WAL `BEGIN IMMEDIATE` 事务中检验 `expected_version`；发布或回滚生成规范 SHA-256 `config_hash` 后立即更新 `PolicyCacheRegistry`，使 `trail_fine_ranker`、`flyway_win_rerank` 与 `birding_rank_log` 中所有非当前哈希的缓存项同步失效。
- **概率与配额守恒**：精排概率向量经 `Decimal`（精度 `1e-9`）定量并吸收最大项残差，保证有效候选和严格等于 `1.000000000`；栖息地配额通过 Hamilton 最大余额法分配，确保各栖息地整槽配额之和严格等于 `target_slots`。
- **到访占用一致性**：每次确认在 `BEGIN IMMEDIATE` 事务内以当前生效浅滩配额与台账已占用为基准裁定，新确认占用之和不超过各浅滩剩余名额；同一幂等键的重试只返回原回执、不重复写入 `visit_occupancy_ledger`；封闭区段不得出现在清洗后的待确认清单或新确认结果中；对账报告的确认清单口径与归档台账口径逐浅滩相等。
- **只读与退化容错**：当数据库路径或导出目录位于不可写位置时，`MarshWalStore` 自动降级为内存事务模式并返回结构化只读导出状态码，不向调用方抛出未捕获 I/O 异常。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方科学计算库、外部权重下载或外部数据库进程。
- 当前版本面向湿地观鸟路线精排与潮汐时效重排业务链路，不包含实时气象雷达遥感栅格拉取与地图瓦片渲染服务。
