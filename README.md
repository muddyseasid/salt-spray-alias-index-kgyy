> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# salt_spray_index — 汽车盐雾腐蚀试验箱排期增量索引与喷嘴故障撤排回滚引擎

基于 Python 3.11 纯标准库构建的汽车材料实验室盐雾腐蚀试验箱（NSS / AASS / CASS）排期增量索引、喷嘴故障撤排与世代回滚后端服务。

## 核心能力

- **增量流规范化与多别名归并 (`fog_delta_stream`)**：解析槽位增量事件，处理水位线迟到窗口与乱序重排，并通过等价类合并确保多别名箱号（如 `CAB-01-NSS`、`NSS_BAY_A_01`、`CH-NSS-01`）在任意输入顺序下归并到同一规范主箱号。
- **配置世代隔离位图索引 (`corrosion_slot_bitmap`)**：按腐蚀标准、NaCl 浓度、温湿度区间及通道区构建整数位图倒排段，查询读视图严格绑定 `config_hash`。
- **喷嘴故障半开窗撤排 (`nozzle_fault_revoker`)**：维护喷嘴堵塞/沉降失准墓碑记录，严格执行 `[start_ts, end_ts)` 半开区间边界语义，确保相邻故障窗不重不漏。
- **多路异构 RRF 融合检索 (`chamber_window_search`)**：结合标准环境匹配与喷雾均匀度两路异构召回，采用倒数秩融合（RRF）消除单路分数尺度差异，并实时过滤故障撤排窗口。
- **在线特征校准与批不变性 (`spray_fit_calibrator`)**：基于 Welford 单趟在线归约计算沉降速率/气压/温度稳定性，防止高偏移量数值抵消与零方差除零；掩码隔离保证单条与混长短拼批打分严格一致。
- **世代别名归属与撞名仲裁排序单 (`chamber_alias_ownership`)**：按来源增量登记俗称→箱号的世代归属，同一俗称被多箱认领时输出确定性撞名裁决；`safe_hold` 策略下仅依赖撞名俗称的槽位进入 `HELD_COLLISION`，带唯一箱号/专属别名锚点的槽位照常入榜；排序单逐行标明 `generation`/`generation_label`。已发布归属随 SQLite 世代载荷持久化，重启后原样恢复；回滚立即撤销被撤销世代新增的别名；超过水位线窗口的迟到事件在登记归属前隔离，既不改归属也不复活旧槽位。
- **乐观锁世代切换与级联失效 (`chamber_epoch_vault`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 校验单调世代号，拒绝陈旧提交并广播失效位图索引、检索缓存与发布台账三处下游缓存。
- **SHA-256 哈希链台账与原子导出 (`salt_publish_ledger`)**：持久化每次发布、撤排与回滚操作哈希链，支持 `fsync + os.replace` 原子 JSON 导出。
- **检索评测与空集安全 (`spray_search_eval`)**：计算 `Recall@k`、`MRR`、`NDCG@k`，显式区分并安全统计空命中池与全负样本分桶。

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 子命令

```bash
# 运行完整端到端演示（增量摄取 -> 世代发布 -> 检索 -> 故障撤排 -> 回滚）
PYTHONPATH=src python3 -m salt_spray_index.cli demo

# 运行退化与异常边界演示（过时水位线、陈旧世代拒绝、零方差、空集评测）
PYTHONPATH=src python3 -m salt_spray_index.cli degraded

# 发布新世代快照
PYTHONPATH=src python3 -m salt_spray_index.cli publish --expected-epoch 1 --reason "shift-a-sync"

# 写入喷嘴故障撤排窗口
PYTHONPATH=src python3 -m salt_spray_index.cli revoke --chamber CAB-02-NSS --fault CLOGGED_NOZZLE --start 1765003600 --end 1765007200

# 按标准与时段检索可用试验箱
PYTHONPATH=src python3 -m salt_spray_index.cli search --standard NSS --start 1765004000 --end 1765006000 --top-k 5

# 用当前世代的箱号别名归属生成槽位排序单（含撞名仲裁与入榜判定）
PYTHONPATH=src python3 -m salt_spray_index.cli ranking \
  --events-file sample_data/alias_collision_cases.json --collision-policy safe_hold
PYTHONPATH=src python3 -m salt_spray_index.cli alias-ownership
```

### 启动 HTTP API 服务（端口 `19606`）

```bash
# 本地直接启动
PYTHONPATH=src python3 -m salt_spray_index.server --host 0.0.0.0 --port 19606

# 或使用 Docker Compose（容器内监听 8000，宿主机映射 19606）
docker compose up --build -d
curl -s http://127.0.0.1:19606/healthz
curl -s http://127.0.0.1:19606/routes
```

## 目录结构

```text
projects/7106/
├── configs/                # 策略与试验箱种子配置
├── docs/                   # 设计与契约规格文档
├── sample_data/            # 盐雾增量事件、故障撤排与评测查询样例
├── src/salt_spray_index/   # 核心引擎（9 个独立子包 + WAL 存储 + 协调器 + CLI/Server）
└── tests/                  # 分模块单元测试与端到端测试
```

### 槽位排序单与撞名判定

```bash
curl -s -X POST http://127.0.0.1:19606/api/spray/ranking \
  -H 'Content-Type: application/json' \
  -d @sample_data/alias_collision_cases.json
curl -s http://127.0.0.1:19606/api/alias/ownership
```

排序单响应关键字段：`generation`/`generation_label`（世代标记）、`rows`（入榜槽位，含 `rank`、解析到的 `chamber_id`、`alias_match`、`ownership_source`）、`held_slots`（未入榜槽位及 `reason_codes`，如 `ALIAS_COLLISION_CONTESTED`）、`collisions`（撞名裁决：`CONTESTED`/`RESOLVED_INCUMBENT`/`RESOLVED_EVIDENCE`，含确定性 `preferred_chamber_id`）、`ownership`（当前世代别名归属）与 `quarantined`（超窗迟到事件）。撞名策略可由 `collision_policy` 切换：`safe_hold`（默认，未获权威裁决的撞名冻结，仅靠该俗称定位的槽位不入榜）或 `adjudicate`（按来源权威度、佐证数、事件时序与 `representative_rank` 前缀优先级确定性定主）。
