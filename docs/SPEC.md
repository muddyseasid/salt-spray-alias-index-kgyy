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
| `/api/spray/ranking` | `POST` / `GET` | 以当前世代别名归属生成带世代标记的槽位排序单，输出撞名裁决与入榜/暂扣判定 | `400` |
| `/api/alias/ownership` | `GET` | 查询当前世代别名归属表、世代快照与撞名裁决 | `500` |
| `/api/eval/metrics` | `POST` | 计算离线检索指标并输出空集/全负样本分桶统计 | `400` |

### 3.1 世代别名归属与槽位排序单契约 (`chamber_alias_ownership`)

**别名声明与认领 (`AliasClaim`)**
- 所有别名/箱号 token 经 `normalize_chamber_token` 规范化（去首尾空白、大写、空白转 `_`；中文俗称原样保留）。
- 每条来源事件对其 `chamber_id` 与 `aliases` 中出现的每个名称各产生一条认领：`AliasClaim(alias, chamber_id, source, event_id, event_ts, seq_no)`；`source` 取事件 `source`/`source_id`/`origin`，缺省为 `stream_claim`；`alias_rules` 以 `declared_rule` 权威来源登记，且为规范主箱号补一条自映射。
- **迟到窗口**：水位线 `watermark_ts` 与窗口 `late_window_sec` 给出下限 `floor_ts = watermark_ts - late_window_sec`；`event_ts < floor_ts` 的事件在任何归属变更之前进入 `OwnershipRejection(reason_code="LATE_EVENT_BEYOND_WINDOW")`，不产生认领、不进入槽位归约；`floor_ts <= event_ts < watermark_ts` 为窗口内迟到，照常受理并计数 `late_within_window_count`。

**撞名仲裁 (`CollisionDecision`)**
- 同一规范化别名被两个及以上不同规范箱号认领即构成撞名。认领方规范箱号先经“已发布归属 → 无歧义声明规则映射”归并（同一规则引入的别名与以该别名上报的事件视为同一箱的佐证，不构成撞名）。
- 证据排序键（升序取首）：来源权威层级（声明/种子规则 3，流认领 1，已发布在任者 4）、不同来源数降序、认领数降序、最早事件 `(event_ts, seq_no)` 升序、`representative_rank(chamber_id)`（前缀优先级 + 字典序）。
- 裁决状态：
  - `RESOLVED_INCUMBENT`：别名已在当前已发布世代归属中，在任箱号保留原归属，新挑战认领被驳回（重启后同样恢复）。
  - `RESOLVED_DECLARED_RULE` / `RESOLVED_EVIDENCE`：`collision_policy="adjudicate"` 时按上述键确定性定主，`winner_chamber_id` 为胜出箱。
  - `CONTESTED`：默认 `collision_policy="safe_hold"` 下的全新撞名，`winner_chamber_id=null`，但输出确定性 `preferred_chamber_id` 供人工/下游参考；该别名不写入权威归属。

**入榜判定 (`SlotRankingSheet`)**
- 每个槽位收集身份 token 序列 `[chamber_id, *aliases]`，依次查当前世代归属与撞名裁决：
  - 任一 token 解析到的归属箱号不止一个 → `EXCLUDED_IDENTITY_CONFLICT`，不入榜；
  - 存在 `CONTESTED` token 且没有任何无歧义归属锚点 → `HELD_COLLISION`（`reason_codes=["ALIAS_COLLISION_CONTESTED"]`，携带 `colliding_aliases` 与 `preferred_chamber_id`）；
  - 存在唯一归属锚点（含“撞名俗称 + 唯一规范箱号/专属别名”可救援情形）→ `LISTED`，行内 `chamber_id` 取唯一归属箱、`alias_match` 取决定性 token、`ownership_source` 标注来源；
  - 无任何归属知识且未撞名 → 以自报 token 入榜，`ownership_source="self_declared"`；
  - `status=CLOSED` → `EXCLUDED_CLOSED_SLOT`；`standard` 过滤不符 → `EXCLUDED_STANDARD_MISMATCH`；与 `[start_ts,end_ts)` 查询窗无半开重叠（`avail_end > start and avail_start < end`）→ `EXCLUDED_OUTSIDE_QUERY_WINDOW`。
- 排序：默认 `order_by="avail_start"`，键 `(avail_start, chamber_id, slot_id)`；另支持 `chamber_slot` 与 `fit_score`（`-fit_score, avail_start, chamber_id, slot_id`）；`rank` 从 1 连续编号，`top_k` 截断计入 `stats.truncated_by_top_k`。
- 响应同时给出 `generation` 与 `epoch_id`（同一当前世代号）、`generation_label="GEN-{n}"`、`rows`（= `ranked_slots`/`entries`/`rankings`）、`held_slots`（= `excluded_slots`）、`collisions`（= `alias_collisions`，含 `affected_held_slot_keys`）、`ownership`（= `alias_ownership`）、`quarantined` 与 `stats`。

**持久化与世代回滚不变量**
- 协调器每次发布把仲裁后的 `AliasOwnershipRecord` 列表写入 SQLite WAL 世代载荷 `alias_ownership`（旧载荷缺省由 `alias_map` 派生）；进程重启后 `SprayIndexCoordinator` 从活动世代载荷 `load_snapshot_dict` 恢复，已发布别名回到原归属。
- 回滚到目标世代时，活动归属原子替换为目标世代快照：仅存在于被撤销世代的别名立即从活动归属消失（`RollbackOwnershipResult.invalidated_aliases`），其新增别名不再能解析箱号或让相关槽位入榜；回滚产生的单调新世代号作为排序单 `generation` 标记，归属内容来自目标世代。
- 独立使用 `ChamberAliasOwnershipService(db_path=...)` 时另有 `alias_ownership_snapshots` / `alias_ownership_head` 两张 SQLite 表提供同等的发布快照、重启恢复与回滚能力。
