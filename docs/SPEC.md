# 技术规格说明书（SPEC）

## 1. 系统定位与核心链路

`hydraulic_hose_query` 面向矿山机械液压维修场景，解决英制（JIC 37°、BSPP G 系列、SAE 100R）与公制（DIN M 系列、DN 通径、EN 853/856）接头及胶管混写检索查询的词法清洗、耐压换算、同义改写、矿区时间窗拦截、耦合打分与词典版本生效控制问题。

## 2. 模块 DAG 拓扑与边界约束

```text
M1 hose_fitting_lexer ──┐
                        ├──▶ M3 crimp_syngraph ──┐
M2 pressure_class_norm ─┼──▶ M4 burst_safety_gate┼──▶ M7 hose_trace_journal ──┐
                        └──▶ M5 coupling_scorer  │                             ├──▶ M6 hose_dict_deploy
                                                 └─────────────────────────────┘
```

- 所有跨模块调用仅经 `__init__.py`、`contracts.py` 或 `service.py` 公开接口。
- 严格无环依赖（拓扑序：`M1 -> M2 -> M3 -> M4 -> M5 -> M7 -> M6`）。

## 3. 核心算法与版本生效协议

### 3.1 SQLite WAL 乐观锁与版本广播

- 数据库连接强制启用 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA busy_timeout=5000`。
- 词典发布（`deploy_edition`）与回滚（`rollback_to_edition`）通过 `BEGIN IMMEDIATE` 事务执行 `UPDATE hose_dict_state SET revision = ?, ... WHERE slot_name = 'primary' AND revision = ?`。
- 若 `rowcount != 1`，抛出 `RevisionConflictError`（HTTP `409 Conflict`）并回滚事务。
- 提交成功后对规范化词典载荷计算 SHA-256 `config_hash`，并调用 `fanout_invalidation` 同步刷新 `pressure_class_norm`、`crimp_syngraph`、`burst_safety_gate` 与 `hose_trace_journal` 内存缓存。

### 3.2 通径相关耐压与排序分层

- 耐压表按**版本**绑定：词典载荷可携带整张 `pressure_table`，`config_hash` 覆盖其内容；缺省时回落到内置 `SERIES_PRESSURE_TABLE`。
- **单次查询一版**：`process_query` 起始处取 `PressureTableSnapshot`，改写、门禁、排序全部读同一快照；发版/回滚令各模块在同一广播内整表切换（不残留旧表），中途切换不影响进行中的查询。
- **按查询通径解析**：改写与门禁对每个节点读取「查询通径」下的额定耐压（`lookup_mpa` 绝不跨通径回退）。
  - 同系列换通径后额定耐压不足者，在改写扩展阶段被拦下并出具 `DOWNRATE_INTERCEPTION` 凭证；
  - 该版耐压表**缺该查询通径规格**的系列，标记 `dash_spec_missing`，只能作为显式 `CROSS_DASH` 急修线索，绝不作为同径替代；门禁对候选缺规格直接 `BLOCK_BURST_FLOOR`。
- **排序分层**（不改写 Softmax 概率）：候选仅差通径时同径件排前（`SAME_DASH` 先于 `CROSS_DASH`）；仅差耐压时达标件排前（`pressure_ok` 先于不足）。分层只调整名次，LogSumExp/Softmax 概率守恒不变。

### 3.3 HTTP 与 CLI 契约

- HTTP 服务基于标准库 `http.server.ThreadingHTTPServer`，监听 `--host`/`--port`，暴露 `/healthz`、`/routes`、`/api/v1/hose/rewrite`、`/api/v1/hose/dict/deploy`、`/api/v1/hose/dict/rollback`、`/api/v1/hose/audit/recent`。
- `/api/v1/hose/dict/deploy` 可选携带 `pressure_table`，与 `extra_edges`/`extra_windows` 一同并入新版本。
- CLI 提供 `demo`、`degraded`、`rewrite`、`deploy-dict` 四个子命令，均以 UTF-8 JSON 输出结构化执行凭证。
