# 任务说明（给 DSH）：按设计图稿 v11 改造「入库总览」页面

- 日期：2026-12-30
- 交付方：Claude（本目录 01–06 + SQL/）
- 承接方：DSH
- 性质：页面改版交接。**不要改生产、不要部署、不要提交/推送**；仓库当前已有 M6 初版实现，以本包为准对齐。

## 0. 一句话

按 `01_页面设计图稿_v11.html`（2026-12-29 定稿，最终版）把「入库总览」页面做成**同样的板块、同样的列、同样的文案与阈值、同样的交互**；数据口径、来源与 SQL 见 `03_数据口径与来源.md` / `04_数据来源与SQL.md` / `SQL/`；样例数字用于对账的见 `05_样例数据与对账_2026-12-27.md`。图稿里的数字是 **2026-12-27 19:45 广州单仓快照**（页面顶部示意「全部可见仓（1 / 16 已接入）」），只用来说明格式与口径；多仓上线后同位置展示当前可见仓汇总，仓库切换走现有权限（`warehouses.effective_warehouse_codes` / `scope_clause`）。

## 1. 先看什么（按顺序）

1. `01_页面设计图稿_v11.html` —— 唯一视觉/交互标准（直接浏览器打开）。
2. `02_页面结构与交互说明.md` —— 从上到下每个板块、每张表的列、图表规则、交互与状态。
3. `03_数据口径与来源.md` —— 每个板块/指标的口径、来源表、映射、阈值、公式。
4. `04_数据来源与SQL.md` + `SQL/*.sql` —— 取数 SQL（DataDrive 只读，已实测）与本地聚合示例（SQLite）。
5. `05_样例数据与对账_2026-12-27.md` —— 图稿上每个卡/表/图的数字（对账用）。
6. `06_与现有实现_数据的对照和差距.md` —— **必读**：现有 M6 初版与本图稿的差异、当前 SQL/快照表缺什么（如 外部单号、未收箱、预计到货时间、状态列）。
7. 现有代码（只读参考，不要推翻能用的部分）：
   - `backend/domain/inbound_overview.py`、`backend/domain/inbound_flow.py`、`api/inbound_mixin.py`
   - `frontend/src/pages/inbound.tsx`、`frontend/src/app/pages.ts`
   - `backend/core/snapshots.py`（`dm_unreceived_balance` / `dm_box_status` / `dm_box_unshipped` / `dm_alert_config` DDL 与版本）
   - `tools/dm_sync/queries/{receipt_putaway,ship_tracking,unreceived_balance,box_status,box_unshipped}/{manifest.json,query.sql}`
   - `tools/tests/test_inbound_overview.py`、`test_inbound_flow.py`、`web` 侧相关
   - `docs/16仓取数方案_2026-12-29/11_16仓取数实施方案_施工版_2026-12-29.md`（16 仓取数/快照的施工约定，表名/阈值命名一致）

## 2. 要交付什么

1. **页面改造**：`frontend/src/pages/inbound.tsx`（及必要组件/样式）按 `01` 重排；顶栏保留现有「仓库：全部可见仓 / 单仓切换」与「数据时点」。
2. **接口**：`/api/inbound/overview` 等（现有 `api/inbound_mixin.py` 可扩）按 `02` 的板块返回数据：今日/本月 KPI、5 张预警卡（含规则文案）、5 个预警明细（在途超期/超期未装载/已到未收/未收超期/已收未上架超期）、在途/今日已到/未发运/未收/已收vs上架/已收货未上架/分时与每日/环形图/柱状图/明细下钻；按仓缓存、批量返回（16 仓下不要每 widget 一个慢查询）。
3. **数据/取数补齐**（按 `06` 的差距表）：`receipt_putaway` 补外部单号；`box_status` 子集条件；`unreceived_balance` 起始日与 ASN1 排除；未收明细「状态」列；未收箱/未收装载单（如能做）；「预计到货时间 / 明天到货车次」的人工维护（无 ETA 字段）。
4. **阈值按仓配置**：`dm_alert_config` 5 个 key 与默认值（图稿即默认：10 天 / 4 天 / 48 小时 / 15 天 / 2 天，见 `03 §8`）；页面文案按阈值渲染。
5. **测试与验收**：`tools/tests/test_inbound_overview.py` 等新增/更新断言（对照 `05` 的样例数或新时点数据）；生产/测试环境截图逐块对照 `01`；在回复里给出改动文件清单 + 未做/待确认项。
6. **不要做的事**：不要改 16 仓取数主流程/调度；不要动结算 finalize/cleanup；不要用真实库做破坏性测试；不要给图稿中不存在的板块（结算/人效）硬塞进页面。

## 3. 红线（沿用仓库 AGENTS.md）

- 不部署、不推送、不提交、不重启生产、不写生产库，除非用户明确要求对应操作。
- 不打印/复制凭据值；`tools/dm_sync/logs`、`.tmp`、`.scratch` 不入提交。
- 不要 `git reset --hard` / `git clean` / 全量 stash / `git checkout -- .`；工作树有大量未提交改动，只改任务相关文件。
- 不要用真实 `data/dashboard.db` 做破坏性测试（只读 URI 可以；压测用副本/临时库）。
- 临时文件放 `.tmp`/`.scratch` 并清理；生产入口/主机信息不进仓库文档。
- 图稿里「数据时点 2026-12-27 19:45」「1 / 16 已接入」是示意态；不要写死日期或仓库数。
