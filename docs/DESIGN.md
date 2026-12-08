# 汽车盐雾腐蚀试验箱排期增量索引与喷嘴故障撤排回滚系统设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向材料实验室盐雾试验排期检索的纯 Python 3.11 标准库增量索引与原子回滚引擎，将多别名槽位事件流、位图倒排段、半开故障撤排窗、RRF 多路融合、Welford 在线均匀度校准以及 SQLite WAL 世代切换结合为高一致性排期系统。
- 目标场景：材料测试排程员在盐雾箱（NSS / AASS / CASS）并发更新与突发喷嘴堵塞/沉降漂移撤排期间，检索满足工艺指标与时间窗口的可用箱位，并在误撤或故障恢复时安全执行世代回滚。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `fog_delta_stream` | 增量事件解析、迟到水位线判定与多别名等价类归并 | `POST /api/spray/ingest` | `src/salt_spray_index/fog_delta_stream/` | `tests/test_fog_delta_stream.py` |
| `corrosion_slot_bitmap` | 盐雾标准、浓度、温湿区间与通道位图索引段及 `config_hash` 读视图 | `CLI publish` | `src/salt_spray_index/corrosion_slot_bitmap/` | `tests/test_corrosion_slot_bitmap.py` |
| `nozzle_fault_revoker` | 喷嘴故障墓碑管理与严格半开 `[start, end)` 禁用窗口运算 | `POST /api/spray/revoke` | `src/salt_spray_index/nozzle_fault_revoker/` | `tests/test_nozzle_fault_revoker.py` |
| `chamber_window_search` | 标准匹配与喷雾均匀度两路 RRF 秩融合及半开窗过滤 | `POST /api/spray/search` / `CLI search` | `src/salt_spray_index/chamber_window_search/` | `tests/test_chamber_window_search.py` |
| `spray_fit_calibrator` | Welford 单趟在线归约防除零与单条/混长拼批不变性校准 | `CLI search` | `src/salt_spray_index/spray_fit_calibrator/` | `tests/test_spray_fit_calibrator.py` |
| `chamber_epoch_vault` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁世代切换回滚与下游缓存失效 | `POST /api/spray/publish` / `POST /api/spray/rollback` | `src/salt_spray_index/chamber_epoch_vault/` | `tests/test_chamber_epoch_vault.py` |
| `salt_publish_ledger` | SHA-256 哈希链发布审计、`config_hash` 绑定与原子 JSON 导出 | `GET /api/ledger/chain` | `src/salt_spray_index/salt_publish_ledger/` | `tests/test_salt_publish_ledger.py` |
| `spray_search_eval` | 离线 `Recall@k`、`MRR`、`NDCG@k` 计算与空集/全负样本桶安全判定 | `POST /api/eval/metrics` | `src/salt_spray_index/spray_search_eval/` | `tests/test_spray_search_eval.py` |
| `chamber_alias_ownership` | 世代化箱号别名归属登记、俗称撞名确定性仲裁与带世代标记的槽位排序单（含重启恢复/回滚失效/超窗隔离） | `POST /api/spray/ranking` / `GET /api/alias/ownership` / `CLI ranking` | `src/salt_spray_index/chamber_alias_ownership/`（兼容别名包 `alias_ownership/`、`slot_ranking_sheet/`、`slot_ranking/`） | `tests/test_chamber_alias_ownership.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同箱多别名乱序输入 | 并查合并不当导致代表元随输入顺序变化 | 按预定义前缀优先级与字典序确定规范代表元，增量归并按 `(event_ts, seq_no, event_id)` 排序 | `src/salt_spray_index/fog_delta_stream/service.py` | `tests/test_fog_delta_stream.py` |
| 相邻喷嘴故障停机窗边界重叠 | 双端闭合导致边界时刻重复封锁或漏算时长 | 强制 `start_ts < end_ts` 半开区间 `[start_ts, end_ts)`，重叠判定 `a_start < b_end and b_start < a_end` | `src/salt_spray_index/nozzle_fault_revoker/service.py` | `tests/test_nozzle_fault_revoker.py` |
| 并发发布或回滚覆盖高世代 | 后写覆盖当前新世代造成状态回退错乱 | SQLite WAL `BEGIN IMMEDIATE` 事务内校验 `expected_epoch == current_epoch`，不匹配立即拒绝 | `src/salt_spray_index/chamber_wal_store.py` | `tests/test_chamber_epoch_vault.py` |
| 高基准偏移与零方差传感序列 | 平方差公式相减产生负方差或全常数序列除零崩溃 | 采用 Welford 单趟在线递推并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/salt_spray_index/spray_fit_calibrator/service.py` | `tests/test_spray_fit_calibrator.py` |
| 混长短传感器序列动态拼批打分 | 补零位置渗入批均值方差导致拼批得分偏离单条结果 | 逐样本独立掩码归约，仅聚合 `valid_mask == True` 的有效采样点 | `src/salt_spray_index/spray_fit_calibrator/service.py` | `tests/test_spray_fit_calibrator.py` |
| 异构召回通道分数尺度悬殊 | 原始分直接相加致使高量纲通道垄断排序 | 采用 RRF 倒数秩融合，任意单路分数乘常数倍不改变融合名次 | `src/salt_spray_index/chamber_window_search/service.py` | `tests/test_chamber_window_search.py` |
| 世代切换或回滚后旧缓存命中 | 下游继续返回失效位图段或旧配置检索结果 | 提交成功后更新 `config_hash` 并级联失效位图、检索与台账三处缓存 | `src/salt_spray_index/chamber_epoch_vault/service.py` | `tests/test_chamber_epoch_vault.py` |
| 空命中池或全负样本评测桶 | `0/0` 除零异常或隐匿无效全负样本查询 | 显式输出 `EMPTY_HIT_POOL`、`EMPTY_RELEVANT_SET`、`ALL_NEGATIVE_BUCKET` 状态与计数 | `src/salt_spray_index/spray_search_eval/service.py` | `tests/test_spray_search_eval.py` |
| 同一俗称被两台箱认领（撞名） | 等价类并查集会把两箱误并为一，排序单把某箱槽位排到另一箱名下 | 撞名别名不参与 DSU 合并；仲裁器按在任发布归属→声明规则→证据/时序/前缀优先级产出 `CONTESTED`/定主裁决；排序单对仅依赖撞名俗称的槽位判 `HELD_COLLISION`，带唯一锚点的槽位照常入榜 | `src/salt_spray_index/chamber_alias_ownership/service.py` | `tests/test_chamber_alias_ownership.py` |
| 服务中断重启后别名归属丢失 | 内存认领表重建后可能按输入顺序重新归属，已发布别名被来源流改写 | 每次发布把 `AliasOwnershipRecord` 写入 SQLite WAL 世代载荷 `alias_ownership`，协调器启动从活动世代快照恢复；独立服务另有归属快照表与 head 指针 | `src/salt_spray_index/chamber_wal_store.py`、`chamber_alias_ownership/store.py` | `tests/test_chamber_alias_ownership.py` |
| 回滚后被撤销世代新增别名仍生效 | 别名表只增不减，回滚槽位后新俗称继续解析到被撤销箱号 | 回滚原子替换为目标世代归属快照，仅见于被撤销世代的别名进入 `invalidated_aliases` 并立即不可解析；回滚产生单调新世代号并作为排序单标记 | `src/salt_spray_index/spray_coordinator.py`、`chamber_alias_ownership/service.py` | `tests/test_chamber_alias_ownership.py` |
| 超过窗口的迟到事件改写归属/复活旧槽 | 迟到 UPSERT 越过水位线直接覆盖归属与已关闭槽位 | 以 `watermark_ts - late_window_sec` 为硬下限，超窗事件在认领与槽位归约之前隔离为 `LATE_EVENT_BEYOND_WINDOW`；窗口内迟到仍受理并打标 | `src/salt_spray_index/chamber_alias_ownership/service.py`、`fog_delta_stream/service.py` | `tests/test_chamber_alias_ownership.py`、`tests/test_fog_delta_stream.py` |

## 4. 核心一致性与工程不变式
- **世代单调与乐观并发不变量**：每次成功发布或回滚均在 `BEGIN IMMEDIATE` 事务内推进单调递增的 `epoch_id` 并刷新 `config_hash`，任何携带过期 `expected_epoch` 的写入均返回冲突错误且不改变持久化状态。
- **跨模块配置指纹一致不变量**：`corrosion_slot_bitmap`、`chamber_window_search` 与 `salt_publish_ledger` 的内存缓存均显式绑定 `config_hash`，世代切换或回滚后旧指纹查询立即失效重建。
- **半开区间可加与顺序无关不变量**：任意相邻半开停机窗 `[t0, t1)` 与 `[t1, t2)` 交集为空，合并后总时长严格等于区间并集长度；多别名合并结果与输入排列无关。
- **批不变性与哈希链防篡改不变量**：单条序列与混长短补零拼批在非掩码位置产生的适应度评分偏差低于 `1e-12`；台账任意记录字段被篡改均可被哈希链校验精确定位。
- **别名归属世代绑定与撞名安全不变量**：排序单每行携带当前世代号与 `GEN-n` 标记，归属解析只承认当前世代已发布快照与本次增量的确定性仲裁结果；撞名 `CONTESTED` 别名不写入权威归属，任何仅经该别名定位的槽位不得入榜；重启恢复与回滚后的活动归属必须分别等于活动世代载荷与目标世代载荷，超窗迟到事件对归属表和槽位集合零影响。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方网络包、外置消息队列或硬件 PLC 总线驱动。
- 当前版本面向单个实验室调度实例的本地 SQLite WAL 持久化与单进程多线程 HTTP API 服务，不包含跨机房分布式共识协议。
