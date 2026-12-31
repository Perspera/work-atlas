# 任务说明（给 DSH）：出 16 仓取数实施方案

- 日期：2026-12-29
- 交付方：Claude（方案稿 01–03 与本目录）
- 承接方：DSH
- 性质：先出方案；**不要改生产、不要部署、不要提交/推送**。

## 0. 一句话

请基于本目录三份材料，产出一份可执行的《16 仓取数实施方案》（代码级：改哪些文件/表/配置、调度编排、灰度与回滚、验收），并把需要用户拍板的点单独列出。用户已确认的取数节奏：**发运每仓必须每 5 分钟；入库 15–20 分钟一轮可接受**（方案稿按 20 分钟 4 组起步，稳定后再提 15 分钟）。

## 1. 必读（按顺序）

1. `01_16仓取数与线上库承载方案_方案稿.md` —— 已定的取数方式、调度编排、容量测算、承载判定、前置改造清单、验收标准、只读盘点清单。
2. `02_线上只读盘点清单.md` —— 若你在线上有权限：先按它做只读盘点，结果填回第 4 节的表；没有权限就跳过并在方案里注明「待盘点」。
3. `03_数据依据与统计口径.md` —— 本方案引用的全部实测数字、SQL 探针、16 仓 schema 清单（另见 `warehouses_16仓清单.json`）。
4. 仓库内相关代码（只读参考，不要改）：
   - `tools/dm_sync/config.py`（`DEFAULT_CHUNK_SIZE=200`、`MAX_CHUNK_ROWS=5000`、`DEFAULT_WORKERS=2`、`MAX_WORKERS=4`、`DATADRIVE_PAGE_SIZE=5000`、`STABLE_FETCH_SLICE_SECONDS`）
   - `tools/dm_sync/runner.py`（`run_sync` / `run_task` / `fetch_rows`：分片上传循环在第 ~437–470 行）
   - `tools/dm_sync/scheduler.py`、`backend/dm_sync/scheduler_config.py`（现在是**单仓** `cfg["warehouse"]` 字符串，`warehouse` 校验、`scheduler-runtime` 接口）
   - `tools/dm_sync/warehouses.json`、`tools/dm_sync/queries/{receipt_putaway,ship_tracking}/manifest.json`
   - `backend/dm_incremental.py`、`backend/dm_ledger.py`、`backend/dm_sync/{ledger,timewindow,token}.py`
   - `backend/core/warehouses.py`（`scope_clause`）、`backend/core/db.py`（`inbound_lines` 已有 `warehouse_code` 与 `(warehouse_code, line_key)` 唯一索引）
   - `docs/性能/页面变慢根因与16仓性能方案_2026-12-26.md`（P0 已部署、P1 未做；16 仓 SLO）
   - `docs/m1/M1_全仓dry-run结果_2026-12-24.md`、`docs/m1/M1_新默认窗口基准_2026-12-24.md`
   - `tools/dm_sync/logs/scheduler.log`（12-26~12-28 实测耗时；12-29 起本机 `config_unavailable` 是本机令牌 401，与生产无关）

## 2. 已定、不要翻的结论

- 通道：DataDrive 只读 SQL（ds_id=5，16 个 schema）→ dm_sync 拉取 → 云端账本 → 本地 SQLite；页面只读本地库，**不直连 DataDrive**。
- 16 仓 = 同一 ds_id=5 的 16 个 schema（wmswh1…4、6…17）；一仓一任务；run_id/账本/权限按 `warehouse_code`。
- 发运 `ship_tracking`：**每仓每 5 分钟**，滚动窗口（广州 10 天，其他 2 天；现线上临时 3 天）。
- 入库：**20 分钟一轮（4 组错峰，每 5 分钟 tick 跑 1 组 4 仓）**，含收货上架（已有）+ 3 个新快照数据集（未收结余 / 箱状态 / 已装箱未发运）；稳定后可提 15 分钟（3 组）。
- 事件型（发运/收货）用滚动窗口重放 + 幂等 upsert；状态型用「未完结子集快照 + 整仓替换」，不涨历史。
- KPI/图表/5 类预警不在取数时算，由本地表 SQL + 按仓缓存出；阈值按仓可配。
- 方案稿判定：**现状直接开 16 仓承载不住**；按方案前置改完并压测后「紧平衡可行」，任一 SLO 不达标 → 启动 PostgreSQL 16 迁移立项（12-26 方案 B）。

## 3. 你的实施方案需要覆盖

1. **改动清单**：按文件列出（多仓调度配置结构与校验、runner/scheduler 多仓编排与错峰、分片大小调整、P1-1 按仓版本/缓存/SSE 定向失效、apply 瘦身/长尾、3 个新数据集 manifest + 快照表 DDL + 预警规则/阈值配置、归档表主键、备份策略）。
2. **调度编排**：5 分钟 tick 的任务表（发运 16 仓 + 入库 1/4 组）——启动时刻错峰、workers、超时/熔断、失败重试与幂等、单仓失败隔离。
3. **数据模型**：新表的列、主键/唯一键（含 warehouse_code）、索引、整仓替换事务、与现有 `inbound_lines` / `part_master` 的关系；快照放主库还是独立 SQLite 文件给出建议。
4. **新数据集 SQL 设计**：未收结余、箱状态（在途/今日已到/超期未确认/已到未收）、已装箱未发运——条件、窗口、字段、去重键、与页面每个面板/KPI 的对应；`03_数据依据...` 里有可复用的探针 SQL（wmswh2 实测 2.0s / 2.8s）。
5. **一次性回补**：15 仓 12-01 起按 10 天分片（`max_window_days=10`）、顺序/并发、时段、磁盘监控与中断续跑。
6. **灰度与回滚**：2–4 仓先开 → 观察 → 全开；按仓停用回退步骤。
7. **验收与压测**：引用 01 的第 4 节 SLO；16 仓压测怎么做（测试库构造、200 并发回放）。
8. **待拍板项**：明确列出（例如：快照表是否独立文件、备份保留策略、workers 取值、是否先只做 20 分钟再提 15 分钟、DM 侧并发确认）。

## 4. 红线（沿用仓库 AGENTS.md）

- 不部署、不推送、不提交、不重启生产、不写生产库，除非用户明确要求对应操作。
- 不打印/复制凭据值；`tools/dm_sync/logs`、`.tmp`、`.scratch` 不入提交。
- 不要 `git reset --hard` / `git clean` / 全量 stash / `git checkout -- .`；工作树有大量未提交改动，只改任务相关文件。
- 不要用真实 `data/dashboard.db` 做破坏性测试（只读 URI 可以；压测用副本/临时库）。
- 临时文件放 `.tmp`/`.scratch` 并清理；生产入口/主机信息不进仓库文档。

## 5. 输出

- 建议写到本目录：`04_DSH_16仓取数实施方案.md`（或你按仓库惯例放 `docs/` 下并在回复里给路径）。
- 如做了线上只读盘点，把 02 第 4 节的表填好（可另存 `05_线上只读盘点结果_YYYYMMDD.md`）。
- 最后在回复里给：方案文件路径 + 3–5 条最关键结论 + 需要用户拍板的点。
