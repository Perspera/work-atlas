# 数据来源与 SQL（对应 SQL/ 目录）

- 数据源：DataDrive MCP（`datadrive`，`ds_id=5`，只读 `query_direct`，单次 ≤ 5000 行，分页用 `OFFSET n ROWS FETCH NEXT m ROWS ONLY`）；16 仓 schema = `wmswh1…wmswh4、wmswh6…wmswh17`。
- 方言：类 Oracle/DB2（`TO_DATE(...)`、`TO_CHAR(...)`、`NVL(...)`、`FETCH FIRST n ROWS ONLY`、`SUBSTR`）。
- 以下 SQL 均已用 wmswh1 / wmswh2 在 2026-12-29~30 只读实测过（数字见各文件头注释）；**只读，不写库**。
- 正式落账（dm_sync）仍走仓库已有 manifest；本目录 SQL 用于口径核对、补数据/新查询、页面验收对账。

## 文件清单

| 文件 | 对应面板 / 数据 | 状态 |
|---|---|---|
| `SQL/01_receipt_putaway_lite.sql` | 今日已收/已上架、本月、每小时/每日、已收 vs 上架、已收货未上架、已收未上架超期、按收货日期×库区 | 已实测（2026-12-30，wmswh1，12-01~12-28 窗口 33,411 行 / 筛 01/04 26,316 行，4.8 秒）。正式版 = `tools/dm_sync/queries/receipt_putaway/query.sql`（口径一致；本 lite 多了 `R.EXTERNASNNO` 外部单号） |
| `SQL/02_unreceived_balance.sql` | 未收 · 按来源库房 / 按订单日期 / 未收超期 | 已实测（wmswh2 7,306 行 2.0 秒；wmswh1 12-27 快照 3,991 行；2026-12-30 现查 568 行） |
| `SQL/03_box_status.sql` | 在途 / 今日已到 / 在途超期未确认 / 已到未收（箱状态快照） | 子集条件已实测（wmswh1 7,150 行 1.0 秒，未含 NVL 修正） |
| `SQL/04_box_unshipped.sql` | 已装箱未发运 / 超期未装载 | 已实测（wmswh1 209 行、wmswh2 322 行，<2 秒） |
| `SQL/05_arrived_not_received_48h.sql` | 已到未收明细（48h） | 已实测（wmswh1 11-01~12-28 12:00 区间 123 行 0.9 秒） |
| `SQL/06_local_aggregations.sqlite.sql` | 页面聚合示例（本地 SQLite：inbound_lines / part_master / dm_unreceived_balance / dm_box_status / dm_box_unshipped） | 示例，列名按 repo 现有表结构；DSH 按实际实现调整 |

## 取数参数

- `{schema}`：仓库 schema（小写，如 `wmswh1`）。
- 窗口参数（01）：`{window_start}` / `{window_end}` 形如 `2026-12-27 19:45:00`；收货 `A.date1` 或上架 `C.date3` 任一落在窗口内即取出（半开：`>= start AND < end`；收货/上架流水各向前多取 360 秒 = 6 分钟缓冲）。
- 02 的 `{entry_from}`：未收起始日；图稿样例为 `2026-12-01`（当月起）；考虑跨月超期，建议做成按仓配置的滚动下限（如近 60 天）或月初重置（见 06）。
- 03 的 `{recent_start}`（在途窗口起）、`{cutoff_48h}`、`{arrival_floor}`（60 天前）按页面数据时点算。
- 04 无参数（整仓快照）。
- 阈值：10 天 / 4 天 / 48 小时 / 15 天 / 2 天，按仓可配（`dm_alert_config`）。

## 数据来源对应表（图稿板块 → 来源）

| 图稿板块 | 来源数据集 / 表 | 关键字段 | SQL |
|---|---|---|---|
| 今日已收、今日已上架、今日上架率、本月已收、每月/每日折线 | 收货上架（`inbound_lines`，来自 receipt_putaway） | recv_date, put_date, qty_recv, qty_put, part_code, order_type, warehouse_code | 01 / 06 ①-② |
| 已收 vs 上架 · 按来源库房 | 同上 + 外部单号前缀（`EXT_NO`；**需补**） | recv_qty, put_qty, 来源库房 | 01 / 06 ③ |
| 已收货未上架 · 按库区 / 按收货日期×库区 / 超期 | 同上 + 推荐库位 → 库区 | suggest_loc, qty_recv, qty_put, recv_date | 01 / 06 ④ |
| 未收 · 按来源库房 / 按订单日期 / 未收超期 | 未收结余快照 `dm_unreceived_balance` | asn_no, sku, asn_type, ext_prefix, entry_dt, qty_open | 02 / 06 ⑤ |
| 在途 / 今日已到 / 在途超期未确认 / 已到未收 / 明天到货车次 | 箱状态快照 `dm_box_status`（+ 人工预计到货时间） | load_id, box_no, load_time, plate_no, confirm_status, arrival_time, sku, qty, qty_received | 03 / 05 / 06 ⑥ |
| 已装箱未发运 / 超期未装载 | 未发运快照 `dm_box_unshipped`（V_BOX_DETAIL） | biz_date, box_no, sku, qty, external_no | 04 / 06 ⑦ |
| 车次 / 单箱补录 / 同车整车单 / 类型 | 箱状态快照（装载单 + 箱数 + 车牌 + 中心仓）派生 | 见 03 §4 | 06（规则） |

## 与仓库现有 manifest 的差异（必须处理，详见 06）

1. `receipt_putaway`：正式 manifest 25 列**无外部单号** → 缺「已收 vs 上架·按来源库房」；在 query.sql 增加 `R.EXTERNASNNO AS 外部单号`（`SQL/01` 已给出可用版本）并落库。
2. `unreceived_balance`：现有 SQL `ENTRYDT >= '2026-11-01' AND <= '{window_end}'`，且未排除 `ASN1%`；图稿口径 12-01 起、排除 `ASN1%`；状态列缺失。
3. `box_status`：现有 SQL 仅 `LOADTIME >= '{window_start}' AND < '{window_end}'`（14 天窗口），漏历史未确认与 >14 天的 48h 已到未收；建议用 `SQL/03` 的子集条件（或窗口放大 + 子集 OR）。
4. `box_unshipped`：与图稿口径一致（装载号 IS NULL）；备件名称/来源库房/金额由本地补。
