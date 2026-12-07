# 湿地观鸟路线精排系统 接口与数值契约规范

## 1. 核心数据契约与精度规则

### 1.1 上下文与时间规范 (`birder_ctx_prep`)
- 目标类群枚举：`waders`、`raptors`、`waterfowl`、`passerines`。
- 光学器材枚举：`spotting_scope`、`binoculars`、`telephoto_lens`。
- 栖息地类型枚举：`mudflat`、`reedbed`、`open_lagoon`、`saltmarsh`、`mangrove`。
- 时间戳要求：所有输入时间字段（`observation_utc`、`last_sighting_utc`）必须显式携带时区偏移（`Z` 或 `±HH:MM`），缺省偏移抛出 `NAIVE_TIMESTAMP`；内部统一转换为 UTC `YYYY-MM-DDTHH:MM:SZ`。

### 1.2 在线特征归约 (`flock_welford`)
- 特征集合：`flock_density`、`wind_gust_stability`、`trail_accessibility`、`mudflat_firmness`。
- 单趟 Welford 更新公式：
  - $\delta_n = x_n - \mu_{n-1}$
  - $\mu_n = \mu_{n-1} + \delta_n / n$
  - $M_{2,n} = M_{2,n-1} + \delta_n (x_n - \mu_n)$
  - $\sigma_{\text{safe}} = \sqrt{\max(0, M_{2,n} / n) + \varepsilon}$，默认 $\varepsilon = 10^{-12}$。
- 零方差保护：当 $\max(0, M_{2,n} / n) \le \varepsilon$ 时标记 `is_zero_variance = true`，输出标准化分量为 `0.0`。

### 1.3 校准精排与批不变性 (`trail_fine_ranker`)
- 缩放平移 LogSumExp：给定有效掩码 $M_i \in \{0, 1\}$、温度 $T > 0$ 与原始分值 $z_i$：
  - $s_i = z_i / T$，$m = \max_{M_i=1} s_i$
  - $\text{LogSumExp} = m + \ln \sum_{M_i=1} \exp(s_i - m)$
  - $p_i = \frac{\exp(s_i - m)}{\sum_{M_j=1} \exp(s_j - m)}$
- `Decimal` 守恒：所有有效 $p_i$ 按 `0.000000001`（`ROUND_HALF_UP`）量化，并将差值 $\Delta = 1.000000000 - \sum p_i$ 补偿至最大概率项，保障总和严格为 `1.000000000`。
- 数值误差容限：
  - 极端输入（$\pm 500$）相对高精度参考基准绝对误差 $< 10^{-6}$。
  - 批不变性：`batch=1` 逐条推理与 `batch=N`（含 `is_padded=True` 补齐槽位）推理对应有效路线得分与概率绝对误差 $< 10^{-9}$。
- OOD 拒识：计算 Helmholtz 自由能 $E = -T \cdot \text{LogSumExp}(z / T)$；当领域词表对齐度低于 `min_birding_alignment` 或高自由能伴随低对齐度时，返回 `status = "OOD_REJECTED"`、`ood_rejected = true`、`reason_code = "OOD_NON_BIRDING_QUERY"`。

### 1.4 栖息地配额与滑动窗口打散 (`habitat_div_mix`)
- Hamilton 最大余额配额：以 `Decimal` 计算精确配额 $q_h = s_h \times K$，取下界整数 $\lfloor q_h \rfloor$ 后按小数余数降序分配剩余 $K - \sum \lfloor q_h \rfloor$ 槽位，严格满足 $\sum_h Q_h = K$。
- 滑动窗口约束：以 `diversity_window_size` 控制最近已选栖息地集合，优先选取既未触发连续同栖息地且尚有配额的路线；候选耗尽时记录 `diversity_relaxed_slots`。

### 1.5 半开潮汐窗口与时间衰减 (`flyway_win_rerank`)
- 潮汐与迁徙高峰窗口均采用严格半开区间 $[t_{\text{start}}, t_{\text{end}})$，满足 $t_{\text{start}} \le t_{\text{obs}} < t_{\text{end}}$ 时判定命中；若 $t_{\text{end}} \le t_{\text{start}}$ 抛出 `INVALID_HALF_OPEN_INTERVAL`。
- 新鲜度衰减：$\text{decay} = \max(0.1, \min(1.0, 0.5^{\Delta t_{\min} / h_{1/2}}))$。

## 2. 状态传播与错误码契约

### 2.1 配置哈希传播与 DAG 校验
- 策略载荷经规范排序 JSON 计算 SHA-256 摘要作为 `config_hash`。
- `marsh_pol_store` 执行发布或回滚时在 `BEGIN IMMEDIATE` 事务内校对 `expected_version`，随后调用 `PolicyCacheRegistry.publish_config_hash` 清除 `trail_fine_ranker`、`flyway_win_rerank`、`birding_rank_log` 的旧哈希缓存。
- 阶段依赖图通过非递归栈标记检测循环，存在环路时抛出 `STAGE_DAG_CYCLE`。

### 2.2 标准化错误码表
| 错误码 | 触发条件 | HTTP 状态码 |
|---|---|---|
| `STALE_POLICY_VERSION` | `expected_version` 与当前活跃版本号不匹配 | `400` |
| `UNKNOWN_POLICY_VERSION` | 回滚目标版本号不存在 | `400` |
| `HABITAT_QUOTA_SUM_ERROR` | 栖息地配额比例之和不等于 `1.0` | `400` |
| `STAGE_DAG_CYCLE` | 阶段依赖图存在循环依赖 | `400` |
| `INVALID_HALF_OPEN_INTERVAL` | 潮汐/迁徙区间起止时间倒挂或相等 | `400` |
| `NAIVE_TIMESTAMP` / `INVALID_TIMESTAMP` | 时间戳缺失时区或格式非法 | `400` |
| `NON_FINITE_FEATURE_VALUE` / `NON_FINITE_LOGIT` | 输入特征或 Logit 含 `NaN`/`Inf` | `400` |
| `EXPORT_IO_DEGRADED` | 原子 JSON 导出目标不可写时降级返回码 | `200`（带降级状态） |
