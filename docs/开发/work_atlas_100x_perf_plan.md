# Work-Atlas 全栈 100× 性能优化架构与落地路线图

> **文档定位**：基于当前 `Perspera/work-atlas` 代码库架构（`ThreadingHTTPServer` + SQLite WAL 65 表 + React 19 / Vite 6），系统性拆解从“10 秒级页面加载、秒级重查询”跃升至“**百毫秒内首屏可交互、10ms 级热接口、10×–50× 离线吞吐**”的端到端工程方案。

---

## 1. 为什么单靠缓存到不了 100×：全链路性能瓶颈画像

在已完成 Phase 1–3（SWR 后台独立连接、batch 快慢拆组、SSE 首屏防误刷、4 个复合索引）的基础上，系统仍存在 6 类结构性天花板，任何单一优化都无法突破全局木桶效应：

| 瓶颈层级 | 现状实测/代码证据 | 核心限制机制 | 100× 突破杠杆 |
| :--- | :--- | :--- | :--- |
| **计算与数据模型** | `rules.lines_sql` / `widgets.py` / `inbound_board.py` / `metrics.py` 实时扫描 `ship_lines`、`inbound_lines`、`pms_line` 并做 4 表 `LEFT JOIN` + `GROUP BY` | 复杂度随数据行数 $O(N)$ 线性恶化，冷算动辄 1s–11s | **预聚合汇总立方体（Rollup Cube）+ 历史日冻结快照**（20×–100×） |
| **SQLite 引擎与作用域** | `backend/core/warehouses.py` 每次 HTTP 请求头尾对全部 `READ_SCOPE_TABLES` 执行 `DROP VIEW` + `CREATE TEMP VIEW`；`db.py` 未配 `cache_size` / `mmap_size` | 每次请求失效 SQLite 预处理语句缓存；默认 2MB 页缓存导致频繁磁盘随机读 | **按 Scope 复用只读连接池 + 显式条件替代 `TEMP VIEW` + 128MB 页缓存 + 512MB mmap**（5×–15×） |
| **HTTP 运行时与传输** | `backend/server.py` 使用标准库 `ThreadingHTTPServer`；**无 Gzip/Brotli 压缩**；静态文件每次从磁盘读；标准库 `json.dumps` | 单进程 GIL 争抢、`keep-alive` 65s 挂占线程、未压缩 JSON/JS 浪费 75%+ 带宽 | **Gzip/Brotli + 静态资源内存预压缩 + `orjson` + Nginx/Uvicorn 多 Worker**（3×–10×） |
| **缓存与失效粒度** | 部分缓存仍挂全局 `data_version`；缓存仅在单进程内存中，服务重启即全量冷启动 | 某单仓落账波及全网缓存；重启后首波用户触发冷算雪崩 | **按 `(warehouse_code, domain)` 精细版本 + L2 持久化缓存 + 落账事件主动预热**（5×–15×） |
| **前端包体积与渲染** | `frontend/src/App.tsx` 中 **`React.lazy` 数量为 0**，20+ 页面（含 2077 行 `admin.tsx`、1645 行 `RunPage.tsx`、1254 行 `metrics.tsx`）全量打入首包；大表格无虚拟滚动 | 首屏下载/解析大量无关页面代码；千行 DOM 表格筛选卡顿掉帧 | **全路由懒加载 + 虚拟滚动 + `/api/bootstrap` 合并首屏握手 + Query 持久化**（5×–10×） |
| **同步、排产与导出** | `ingest.py` / `pms_ingest.py` 大文件解析与单锁写入；`planning/` 纯 Python 计算；同步导出阻塞请求线程 | 大文件导入与排产吃满单核 GIL 并争抢 SQLite 单写锁 | **`python-calamine` 极速解析 + 分片事务 + 向量化/多进程排产 + 异步流式导出**（10×–30×） |

### 端到端 100× 量化验收目标

| 核心指标 | 优化前基线 | Phase 1–3 后预期 | **100× 方案终态目标** | 相对基线提升倍数 |
| :--- | :--- | :--- | :--- | :--- |
| 首页 `POST /api/widgets/batch`（28 组件）P95 | ~11,030 ms | 800–2,000 ms | **< 80 ms**（热命中 < 20 ms） | **~130×** |
| 首页首次可交互（TTI，首屏 KPI 出数） | ~12,000 ms | ~1,500 ms | **< 300 ms**（二次打开 < 120 ms） | **40×–100×** |
| `GET /api/meta` P95 | ~1,440 ms | 150–400 ms | **< 15 ms** | **~95×** |
| 订单/履约/计划明细大表筛选 P95 | 1,500–4,000 ms | 800–2,000 ms | **< 50 ms** | **30×–80×** |
| 单仓切换后全页刷新完成 | 3,000–8,000 ms | 500–1,200 ms | **< 100 ms** | **30×–80×** |
| 大型 Excel（5 万行）导入/PMS 上传耗时 | 15–45 s | 15–45 s | **< 1.5 s** | **10×–30×** |
| 服务稳定并发支撑（16 仓同时在线） | ~15–25 QPS | ~40–60 QPS | **> 500 QPS**（无排队雪崩） | **20×–30×** |

---

## 2. 第一支柱（20×–100× 最大杠杆）：预聚合汇总立方体与读模型物化

查询加速的本质不是“把 10 万行扫得更快”，而是**让 95% 的看板查询根本不碰明细表**。

### 2.1 建立按仓、按日增量维护的 Rollup 汇总表

在 `backend/core/db.py` 新增轻量汇总表，主查询从扫明细行（$10^5$ 级）降维到扫汇总桶（$10^1$–$10^2$ 级）：

| 汇总表名 | 主键 / 聚类维度 | 预聚合指标 | 替代的高耗时查询 |
| :--- | :--- | :--- | :--- |
| `agg_ship_daily_wh` | `(warehouse_code, biz_date, zone, route, doc_type, status)` | `line_cnt`, `group_cnt`, `qty_sum`, `amount_sum`, `picked_cnt`, `checked_cnt`, `out_cnt`, `erp_ok_cnt`, `erp_fail_cnt` | `overview` 全部 KPI、波次漏斗、区域/承运商柱状图与饼图、近 30 日趋势线 |
| `agg_inbound_daily_wh` | `(warehouse_code, biz_date, doc_type, zone)` | `recv_lines`, `recv_qty`, `put_lines`, `put_qty`, `pending_put_lines`, `overdue_lines` | `inbound_board.py`、`inbound_overview.py` 看板统计 |
| `agg_labor_hourly_wh` | `(warehouse_code, biz_date, hour, role_type, person)` | `rows_cnt`, `qty_sum`, `amount_sum`, `active_minutes` | `widgets.py` `labor` / `labor_hour` / `labor_summary` 与人效大屏 |
| `agg_pms_daily_wh_dealer` | `(warehouse_code, export_date, dealer_code, satisfy_mode)` | `line_cnt`, `qty_sum`, `satisfy_qty_sum`, `bo_cnt`, `avg_days_sum` | `metrics.py` 汇总、流失分析、经销商排行 |

### 2.2 增量分区刷新机制（秒级维护，零全表重算）

- **触发点**：仅在以下 4 类写操作提交后，将受影响的 `(warehouse_code, biz_date)` 集合投递至防抖后台队列（复用 `rules.rebuild_snapshots` 现有的 debounce 模式）：
  1. DM 同步落账（`backend/dm_sync/ledger.py` / `dm_incremental.py`）
  2. 手工/定时文件导入（`backend/collect/ingest.py` / `pms_ingest.py`）
  3. 业务人工修正（`wave_registry`、`order_overrides`、`dealer_map` 变更）
  4. 日结归档（`backend/settlement/engine.py`）
- **刷新事务**：单分区 `DELETE FROM agg_ship_daily_wh WHERE warehouse_code=? AND biz_date=?` + `INSERT INTO agg_ship_daily_wh SELECT ...`，单仓单日重算耗时 **< 30ms**，且对当日以外的历史数据零干扰。

### 2.3 `widgets.py` / `rules.py` 查询路由双轨制

- 在 `widgets.run` 与 `widgets.single_value` 入口增加 `_can_use_rollup(spec)` 判定：
  - **快路径（占日常请求 ~90%）**：无自定义明细行级关键字搜索、维度属于立方体已物化列时，直接查 `agg_*` 表，单组件计算从 150–1,200ms 降至 **1–5ms**。
  - **明细回退路径**：带 `part_code` 模糊搜索、单号钻取、特定明细状态组合时，自动回退 `ship_lines` / `inbound_lines` 走复合覆盖索引。
- **历史日不可变冻结**：对于已完成日结或 `biz_date < today - 1` 的历史日期，查询结果标记 `immutable=True`，写入 L2 持久化缓存且永不过期（除非手工触发重算），跨重启彻底 0 计算。

---

## 3. 第二支柱（5×–15×）：SQLite 引擎深度调优与消除 `TEMP VIEW` 抖动

### 3.1 彻底消除每请求 `CREATE / DROP TEMP VIEW` 准备语句失效

- **现状痛点**：`backend/server.py` 与 `backend/core/warehouses.py` 在每个 HTTP 请求进入时对 `READ_SCOPE_TABLES` 逐表执行 `DROP VIEW` + `CREATE TEMP VIEW`，请求结束再全部 `DROP VIEW`。每次 DDL 都会递增 SQLite 的 `schema_cookie`，导致连接内所有编译好的 SQL 执行计划立即作废、每次请求都要重新解析查询计划。
- **两步治理**：
  1. **近期（低改动高收益）**：引入 **Scope 绑定的只读连接池**（`ReadConnPool`），按 `scope_key`（如 `all`、`codes:WMWHSE1` 等，上限 32 个池位）长驻只读连接；连接初始化时安装一次 `TEMP VIEW`，请求归还连接时**不再 `DROP VIEW`**，仅在仓库配置变更时淘汰对应池位。
  2. **终态（零视图开销）**：在 `rules.py`、`widgets.py`、`inbound_*.py` 的核心高频查询中改为显式注入 `AND s.warehouse_code IN (?, ...)`，让 SQLite 查询优化器直接命中主表上的 `(warehouse_code, biz_date, ...)` 复合索引，并彻底释放 `TEMP VIEW` 维护成本。

### 3.2 SQLite 内存与 I/O PRAGMA 黄金配置

在 `backend/core/db.py` 的 `connect()` 及后台维护线程中补齐以下关键参数（目前均缺失，全部停留在保守默认值）：

| PRAGMA 参数 | 当前状态 | 推荐值 | 预期收益 |
| :--- | :--- | :--- | :--- |
| `cache_size` | 未设（默认约 2MB） | `-131072`（128MB 负值按 KiB 计） | 热 B-Tree 索引与汇总表全常驻内存，减少 90%+ 磁盘读 |
| `mmap_size` | 未设（默认 0） | `536870912`（512MB，32 位进程降为 128MB） | 读操作直接走 OS 页缓存内存映射，消除频繁 `read()` 系统调用 |
| `threads` | 未设（默认 0） | `4` | SQLite 内部大 `ORDER BY` / `GROUP BY` 排序自动并行化 |
| `busy_timeout` | 20000ms（写入） | 读连接 `5000ms`，写连接 `20000ms` | 读连接快速失败/走 SWR，不被偶发长写事务拖死 |
| `PRAGMA optimize` | 从未执行 | 每日低峰 + 大导入后执行一次 | 自动刷新 `sqlite_stat1` 统计信息，避免索引选择退化 |

### 3.3 SQL 反模式重写与覆盖索引补齐

1. **消除 `IN (SELECT ...)` 与函数包裹导致的索引失效**：
   - `rules.lines_sql` 中 `WHERE s.wave_no IN (SELECT wave_no FROM wave_registry WHERE biz_date = ? AND deleted_at IS NULL)` 改为 `INNER JOIN wave_registry wr ON wr.wave_no = s.wave_no AND wr.biz_date = ? AND wr.deleted_at IS NULL`，并补充 `wave_registry(biz_date, deleted_at, wave_no)` 覆盖索引。
   - `COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no)` 在入库写入时直接落成规范化列 `norm_group_no` 并建索引，避免每次 `GROUP BY` 逐行做字符串拼接。
2. **补齐覆盖索引（Index-Only Scan）**：
   - `ship_lines(warehouse_code, biz_date, wave_no, status, qty, amount)`
   - `pms_line(warehouse_code, export_date, dealer_code, satisfy_mode, qty, satisfy_qty)`
   - `tms_status(wave_no, status, carrier)`（消除 `GROUP BY wave_no` 全表扫描子查询）
3. **单库演进边界（避免过度设计）**：
   - 当 `dashboard.db` 体积 **< 5GB** 且并发写入 QPS **< 50** 时，**SQLite + 汇总立方体 + 读写连接池**的性能优于远程 PostgreSQL（零网络 RTT）。
   - 触发拆库/迁移信号：将 `audit_log`、`dm_staging`、`planning_*` 拆出独立 SQLite 文件释放主库写锁；若未来超过 30 个高频并发写仓或单库 > 10GB，再平滑迁往 PostgreSQL（按 `warehouse_code` + `biz_date` 分区）。

---

## 4. 第三支柱（3×–10×）：HTTP 运行时、压缩传输与多进程突破 GIL

### 4.1 传输层立即可得的 4×–8× 提速（`backend/server.py`）

- **全量开启 Gzip / Brotli 压缩**：
  - 当前 `backend/server.py` 未做任何压缩。对于 `/api/widgets/batch`、`/api/orders`、`/api/metrics` 等 JSON 响应（`> 1KB` 且客户端带 `Accept-Encoding: gzip`），启用 `gzip.compress(..., compresslevel=4)`，典型 JSON 传输体积缩小 **75%–88%**。
  - 前端构建时（`vite-plugin-compression`）预生成 `.br` 与 `.gz` 静态文件，后端启动时将 `dist/` 全部静态资源（含压缩版）载入内存字典，静态请求实现 **0 磁盘 I/O + 0 实时压缩 CPU**，TTFB 降至 **< 2ms**。
- **替换 JSON 序列化引擎**：引入 `orjson` 替代标准库 `json.dumps`（降级兼容 `json`），大响应序列化速度提升 **5×–10×**，显著缩短主线程持锁与 GIL 占用时间。

### 4.2 服务运行时升级：摆脱 `ThreadingHTTPServer` 单进程瓶颈

- **现状限制**：`DashboardHTTPServer(ThreadingHTTPServer)` 存在三大硬伤：
  1. Python GIL 导致多核服务器（如 8 核/16 核）同时只能跑 1 个 Python 字节码线程，28 个组件并发计算仍实质串行；
  2. 每个 `keep-alive` 空闲连接独占 1 个 OS 线程长达 65s，高并发下线程切换开销飙升；
  3. 缺乏成熟连接池与请求背压保护。
- **推荐演进架构**：
  - **接入层**：前置 **Nginx 或 Caddy**（负责 HTTP/2 多路复用、TLS、静态文件与 `.br`/`.gz` 直出、SSE 长连接独立代理、反向代理连接池）。
  - **应用层**：保留全部业务 Mixin/Domain 逻辑，将 HTTP 入口薄封装迁移至 **FastAPI / Starlette + Uvicorn（`--workers N`，N = CPU 核数 / 2，如 4 Workers）**，或至少使用 **Waitress / Gunicorn** 托管；多进程直接释放多核 CPU，彻底消除 GIL 阻塞。
  - **配套注意**：切换多 Worker 后，进程内 `_CACHE` 需配合 L2 共享缓存（见第五支柱），防止各 Worker 重复冷算或失效不同步。

---

## 5. 第四支柱（5×–15×）：多级缓存、分仓细粒度版本与主动预热

### 5.1 彻底消灭“全局版本号一变，全网缓存全死”

- **现状**：`db.bump_version(conn)` 仍会推进全局 `data_version`，导致任何无关表的轻微写入或单仓落账使大量不相关缓存失效。
- **改造**：在 `data_versions` 表中严格按 **`(domain, warehouse_code)`** 维护细粒度版本键（例如 `ship:WMWHSE1`、`inbound:WMWHSE2`、`pms:WMWHSE3`、`labor:WMWHSE1`、`meta:WMWHSE1`）。
  - 单仓落账只推进本仓对应域的版本号；
  - 总部 `all` 视图使用对应域的聚合版本，不再受其他域（如电池、排产、审计日志写入）干扰。

### 5.2 L1 + L2 两级缓存与 Singleflight 防击穿

| 缓存层 | 存储介质 | 作用范围 | 典型延迟 | 解决的问题 |
| :--- | :--- | :--- | :--- | :--- |
| **L1 内存缓存** | 进程内有序字典（LRU，按体积/条目双限流） | 单 Worker 热请求 | **< 0.1 ms** | 消除重复序列化与查询开销 |
| **L2 共享持久化缓存** | 独立 `cache.db`（SQLite WAL + `mmap`）或本机 **Redis** | 跨 Worker 共享 + 跨重启持久化 | **0.5–2 ms** | 多 Worker 零重复计算；**服务重启后 0 冷启动雪崩** |
| **Singleflight 合并** | 按 `(cache_key)` 维度的 `Event`/锁 | 同毫秒级并发请求 | 仅计算 1 次 | 早上 9 点 50 人同时打开首页时，只查库 1 次、其余 49 人共享结果 |

### 5.3 事件驱动主动预热（永远让用户命中热缓存）

- 现状仅在服务启动时预热一次 `overview`（且只预热了 `scope="all"`）。
- 升级为 **Event-Driven Pre-warm**：
  1. 启动时不仅预热 `all`，还按最近 7 天活跃分公司 Top N 预热各自单仓 `scope` 的 `overview`；
  2. 每次 DM 同步 / PMS 上传 / 日结落账结束后，异步后台自动重算该仓的 `meta` + `overview` 核心组件并写入 L2 缓存；
  3. 业务人员刷新页面时，目标缓存命中率提升至 **> 99%**。

---

## 6. 第五支柱（5×–10×）：前端首屏架构、渲染与请求瀑布优化

### 6.1 全路由 `React.lazy` 代码分割（立即砍掉 65%–75% 首包体积）

- **现状**：`frontend/src/App.tsx` 静态 `import` 了全部 20+ 页面组件（`admin.tsx` 2077 行、`plan/RunPage.tsx` 1645 行、`metrics.tsx` 1254 行、`warehouses.tsx` 863 行等），用户打开首页必须先下载并解析整个后台管理、排产引擎、电池管理、审计日志的全部代码。
- **改造**：
  - 除 `LoginPage` 与 `OverviewPage` 外，所有页面全部改为 `React.lazy(() => import("./pages/..."))` + `<Suspense>`；
  - 侧边栏导航项增加 `onMouseEnter` 预加载（Hover Prefetch），点击切页瞬间完成；
  - 清理 `package.json` 中的冗余依赖（目前同时安装了 `gridstack` 与 `react-grid-layout`，确认未使用的库直接移除）。

### 6.2 首屏握手聚合（`/api/bootstrap`）：消除启动瀑布

- **现状**：打开页面依次触发 `me` → `meta` → `overview`（布局）→ `alerts?unread=1` → `widgets/batch`，串行 + 重复往返耗时明显。
- **改造**：新增 `GET /api/bootstrap?page=overview&date=...`，后端在一次请求内并发组装 `me + meta + dashboard_layout + unread_count`，前端直接用返回数据预填充 `queryClient.setQueryData(...)`，首屏拿到布局立即发起快/重组件取数，减少 **2–3 个完整网络 RTT**。

### 6.3 千行大表虚拟滚动与图表按需渲染

- **虚拟列表**：为 `orders.tsx`、`metrics.tsx`、`plan/RunPage.tsx`、`waves.tsx` 引入 `@tanstack/react-virtual`，仅渲染视口内 ~30 行 DOM，彻底解决千行表格筛选、排序、勾选时的主线程掉帧问题。
- **视口懒渲染（IntersectionObserver）**：首页首屏折叠线以下的图表和明细表组件，进入视口前不触发 ECharts 实例化与 Canvas 绘制，优先把浏览器主线程让给首屏 KPI 卡片。
- **TanStack Query 本地持久化**：接入 `@tanstack/query-sync-storage-persister`（或 IndexedDB），用户二次打开或切回首页时 **< 50ms 瞬出上次快照**，同时后台静默拉取最新数据无缝替换。

---

## 7. 第六支柱（10×–30×）：数据采集、落账、排产与导出链路加速

1. **Excel 解析换代（10×–30×）**：
   - `backend/collect/ingest.py`、`pms_ingest.py`、`backend/planning/parsers.py` 读取大型 `.xlsx` 时，将 `openpyxl` 读路径替换为 **`python-calamine`**（Rust 编写的 Excel 解析器，解析 5 万行耗时从 ~15s 降至 **< 0.6s**，内存占用降 70%+）。
2. **写入事务分片与解耦**：
   - DM 增量同步与文件导入写入 `ship_lines` / `inbound_lines` 时，统一采用批量 `executemany` + 每 5,000 行一个短事务（间隙让出 SQLite 写锁），避免导入期间阻塞在线用户的登录、批注、波次登记等写操作。
3. **排产计算多核化（`backend/planning/`）**：
   - `forecast.py` / `engine.py` / `strategies/` 的密集数值计算使用 NumPy 向量化并提交至 `ProcessPoolExecutor` 独立子进程执行，既加速 10×+ 又完全不抢占 Web 服务的 GIL。
4. **大报表异步流式导出（`backend/exporting.py`）**：
   - 超过 5,000 行的导出改为后台异步任务 + `xlsxwriter(..., {'constant_memory': True})` 流式写出，前端轮询/SSE 接收下载链接，消除大导出拖垮在线 HTTP 线程的风险。

---

## 8. 分阶段落地路线图与压测守门机制

按 **ROI（收益/改造成本比）** 从高到低拆为 4 个阶段，每阶段均可独立上线验收，零破坏性重写：

| 阶段 | 核心交付物 | 涉及主文件 | 预期累计提速 | 风险等级 |
| :--- | :--- | :--- | :--- | :--- |
| **S1：零架构侵入速赢（1–2 天）** | 1. SQLite `cache_size`/`mmap_size`/`threads`/`optimize`<br>2. `server.py` Gzip + `orjson` + 静态内存缓存<br>3. `App.tsx` 全路由 `React.lazy`<br>4. `/api/bootstrap` 首屏聚合接口 | `backend/core/db.py`<br>`backend/server.py`<br>`api/core_mixin.py`<br>`frontend/src/App.tsx` | **5×–10×**（首屏进入 1s 内，首包体积砍 70%） | 低 |
| **S2：预聚合立方体 + 连接池（3–5 天）** | 1. `agg_ship/inbound/labor/pms` 4 张汇总表 + 增量分区刷新<br>2. `widgets.py` 快慢查询路由<br>3. 按 Scope 复用只读连接池（消除 `TEMP VIEW` 抖动）<br>4. 覆盖索引 + `rules.py` `JOIN` 改写 | `backend/core/db.py`<br>`backend/core/warehouses.py`<br>`backend/domain/widgets.py`<br>`backend/domain/rules.py`<br>`backend/dm_sync/ledger.py` | **30×–60×**（`widgets/batch` P95 < 100ms） | 中 |
| **S3：多级缓存 + 前端虚拟化 + 导入提速（3–5 天）** | 1. L2 持久化缓存（`cache.db`/Redis）+ 落账主动预热<br>2. 按 `(domain, warehouse_code)` 细粒度版本<br>3. 大表 `@tanstack/react-virtual` + Query 持久化<br>4. Excel 读路径切 `python-calamine` + 异步流式导出 | `backend/domain/widgets.py`<br>`backend/collect/ingest.py`<br>`backend/collect/pms_ingest.py`<br>`backend/exporting.py`<br>`frontend/src/pages/*.tsx` | **60×–100×**（热页 < 50ms，导入快 15×） | 中 |
| **S4：多核运行时与水平扩展（3–5 天）** | 1. Nginx/Caddy 反向代理（HTTP/2 + Brotli + 静态直出）<br>2. Uvicorn 多 Worker 替代 `ThreadingHTTPServer`<br>3. 排产引擎 `ProcessPoolExecutor` 隔离<br>4. 拆出 `audit_log`/`planning` 独立库 | `backend/server.py`<br>`backend/planning/engine.py`<br>部署配置（Nginx/systemd） | **100×+ 与 20× 并发容量**（> 500 QPS 稳态） | 中高 |

### 性能守门与自动化验收清单

1. **后端可观测性**：保留并强化 `api/dashboard_mixin.py` 的慢组件日志，补充统一接口耗时直方图（P50/P95/P99）与 `EXPLAIN QUERY PLAN` 自动巡检单测（禁止新 PR 引入未命中索引的 `SCAN ship_lines` / `SCAN inbound_lines`）。
2. **并发压测基准**：在 `tools/tests/` 新增压测脚本，模拟 16 仓 50 并发用户混合访问 `bootstrap` + `widgets/batch` + `orders` + 后台 DM 落账写入，验收：
   - `widgets/batch` 热路径 P95 **< 80ms**，冷路径 P95 **< 300ms**；
   - 0 例 `sqlite3.OperationalError: database is locked`；
   - 首屏 JS 传输体积（Gzip/Brotli 后）**< 180KB**。
3. **分阶段灰度校验**：每个汇总表上线前增加对账脚本（对比 `agg_*` 与明细表实时聚合结果差异率为 `0.00%`），校验通过后再切主查询流量。
