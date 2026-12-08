# 盐雾试验箱增量索引引擎接口与算法契约规格

## 1. 数据结构与输入契约

### 1.1 增量事件 (`FogDeltaEvent`)
- `event_id`: `str`，非空事件标识
- `seq_no`: `int`，非负单调序号（用于乱序决胜）
- `event_ts`: `int`，UTC 秒级 Unix 时间戳
- `op`: `{"UPSERT_SLOT", "UPDATE_UNIFORMITY", "CLOSE_SLOT", "ALIAS_MERGE"}`
- `chamber_id`: `str`，试验箱原始编号或别名（去首尾空白并转大写规范化）
- `aliases`: `list[str]`，可选附带别名列表
- `standard`: `{"NSS", "AASS", "CASS"}`
- `nacl_pct`: `float`，盐水质量分数百分比，有效范围 `(0.0, 26.0]`
- `temp_c`: `float`，箱内试验温度（°C），有效范围 `[10.0, 80.0]`
- `humidity_pct`: `float`，箱内相对湿度（%RH），有效范围 `[50.0, 100.0]`
- `avail_start`, `avail_end`: `int`，槽位半开可用时间窗 `[avail_start, avail_end)`，必须满足 `avail_start < avail_end`
- `fallout_series`, `pressure_series`, `temp_series`: `list[float]`，传感器采样序列

### 1.2 喷嘴故障墓碑 (`NozzleFaultTombstone`)
- `revoke_id`: `str`，撤排凭证编号
- `chamber_id`: `str`，可为规范箱号或别名（入库前归并为规范箱号）
- `fault_code`: `{"CLOGGED_NOZZLE", "FALLOUT_DRIFT", "PRESSURE_DROP", "HEATER_FAULT"}`
- `start_ts`, `end_ts`: `int`，严格半开禁用区间 `[start_ts, end_ts)`，满足 `start_ts < end_ts`

## 2. 核心数学公式与数值容限

### 2.1 Welford 单趟在线均值与方差
给定有效采样序列 $\{x_1, \dots, x_n\}$（仅包含 `valid_mask[i] == True` 的位置）：
$$\mu_k = \mu_{k-1} + \frac{x_k - \mu_{k-1}}{k}, \quad M_{2,k} = M_{2,k-1} + (x_k - \mu_{k-1})(x_k - \mu_k)$$
总体方差 $\sigma^2 = \frac{M_{2,n}}{n}$（当 $n \le 1$ 时 $\sigma^2 = 0.0$），标准差 $\sigma = \sqrt{\max(0.0, \sigma^2) + \varepsilon}$，其中 $\varepsilon = 10^{-9}$。

### 2.2 喷雾均匀度与适配度校准得分
- 沉降偏差惩罚：$d_{\text{fallout}} = \frac{|\mu_{\text{fallout}} - \mu_{\text{target}}|}{\tau_{\text{fallout}}}$
- 波动变异惩罚：结合沉降、气压与箱温的 Welford 标准差计算稳定性得分：
  $$S_{\text{fit}} = \frac{1}{1 + d_{\text{fallout}} + 0.5 \cdot \sigma_{\text{fallout}} + 0.05 \cdot \sigma_{\text{pressure}} + 0.2 \cdot \sigma_{\text{temp}}}$$
- **数值容限**：在基准偏移高达 $10^6$ 且方差小至 $10^{-8}$ 的输入下，相对 `decimal.Decimal` 高精度参考实现绝对误差 $< 10^{-9}$；单条推理与混长短补零拼批推理结果绝对误差 $< 10^{-12}$。

### 2.3 RRF 多路异构秩融合
设候选集经标准环境通道（`standard_env`）与喷雾均匀度通道（`spray_uniformity`）分别排序后得到各自排名 $r_c(d) \in \{1, 2, \dots\}$：
$$\text{RRF}(d) = \sum_{c} \frac{w_c}{k + r_c(d)}, \quad k = 60$$
并列时按规范 `(chamber_id, slot_id)` 升序打破平局。任意单路原始打分整体乘以正数倍 $\alpha > 0$ 不改变 $\text{RRF}(d)$ 与最终排序。

### 2.4 离线检索评测指标
- `Recall@k` = $|\text{Pred}_{:k} \cap \text{Rel}| / |\text{Rel}|$
- `MRR` = $1 / r_{\text{first}}$（无命中时为 `0.0`）
- `NDCG@k` = $\text{DCG}@k / \text{IDCG}@k$，其中 $\text{DCG}@k = \sum_{i=1}^{\min(k, |\text{Pred}|)} \frac{\mathbb{I}(\text{Pred}_i \in \text{Rel})}{\log_2(i + 1)}$
- **空集与全负样本语义**：
  - `EMPTY_RELEVANT_SET`：`relevant_ids` 为空时返回 `None` 并计入空相关集计数，不参与宏平均分母。
  - `EMPTY_HIT_POOL`：`predicted_ids` 为空且 `relevant_ids` 非空时指标计 `0.0` 并递增 `empty_hit_pool_count`。
  - `ALL_NEGATIVE_BUCKET`：`predicted_ids` 与 `relevant_ids` 均非空但交集为空时指标计 `0.0` 并递增 `all_negative_bucket_count`。

## 3. HTTP API 与 CLI 路由契约

| 路由 | 方法 | 功能说明 | 错误码 |
|---|---|---|---|
| `/healthz` | `GET` | 服务存活与 SQLite WAL 就绪检查 | `500` |
| `/routes` | `GET` | 返回全部已注册路由与当前 `epoch_id`/`config_hash` | `500` |
| `/api/epoch/state` | `GET` | 查询当前生效世代、配置哈希及下游缓存状态 | `500` |
| `/api/ledger/chain` | `GET` | 读取并校验 SHA-256 哈希链审计台账 | `500` |
| `/api/spray/ingest` | `POST` | 摄取增量槽位事件并返回归并结果与迟到隔离统计 | `400` |
| `/api/spray/publish` | `POST` | 带 `expected_epoch` 乐观锁发布新世代快照 | `400` / `409` |
| `/api/spray/revoke` | `POST` | 写入喷嘴故障半开 `[start_ts, end_ts)` 撤排墓碑 | `400` / `409` |
| `/api/spray/rollback` | `POST` | 原子回滚到指定历史世代并级联失效下游缓存 | `400` / `409` |
| `/api/spray/search` | `POST` | 多路 RRF 检索可用盐雾箱并过滤故障半开窗 | `400` |
| `/api/eval/metrics` | `POST` | 计算离线检索指标并输出空集/全负样本分桶统计 | `400` |
