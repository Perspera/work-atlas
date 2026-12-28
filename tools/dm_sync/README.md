# DM 同步机器人（M1/M2/M4.1）

面向 work-atlas 的第一步数据链路：从 DataDrive MCP 的 `query_direct` 取 DM 数据，规范化后写入云端 `dm_*` 台账。
**M1 只写 `dm_*` 台账，不修改 `ship_lines` / `inbound_lines` / `outbound_archive`，也不切换任何现有页面。**
旧下载任务保持原样；切换试点、页面切换与旧任务下线在后续阶段（见 `docs/仓储运营数据平台_实施计划_v1.0.md`）。

> **2026-12-25 M2 更新**：M2 已在同一仓库新增统一账本列/唯一索引/旧库迁移、`warehouses.py` 配置种子与数据范围函数、`backend/dm_ledger.py` 终态/键/接管规则及 `ingest.py` 的仓库隔离；**`outbound_archive` 仍未动，M3 的配置页/API 接线/页面切换/旧任务下线尚未开始**。上线或切换前请看第 11 节；正式库 `data/dashboard.db` 本次未执行迁移（服务启动时自动迁移，先备份）。

> **2026-12-26 M4.1 更新（当前有效口径请看第 12 节）**：M3、M4 广州试点和线上单仓切换已经完成；本文件第 1、3、11.7 节保留的是当时的 M1/M2 阶段稿，关于“M3 尚未开始/页未切换/无落账入口”的表述已过时。现在 `run --apply` 会在批次提交后调用云端增量落账；当前线上是否已部署增量版、是否启用定时同步，以第 12 节和 `docs/m4/M4.1_增量落账与手工演练指南_2026-12-26.md` 为准。

## 1. 目录

| 路径 | 作用 |
| --- | --- |
| `queries/<code>/manifest.json` | 查询契约：输出列、列重命名、数值列、键候选、窗口、模式、安全/验收信息 |
| `queries/<code>/query.sql` | 只读正式 SQL 模板；`{schema}`、`{window_start}`、`{window_end}` 为白名单占位符 |
| `warehouses.json` | M1 本地种子：16 个 WMS 仓到 `wmswhN` schema 的映射，全部 `ds_id=5`；`default_window_days` 维护各仓各查询的默认取数天数（M3 换配置页/表） |
| `registry.py` | 发现/校验 manifest 与 SQL、渲染仓库和窗口、拒绝非只读/截断/硬编码 schema |
| `normalize.py` | 按 manifest 严格校验列、输出固定列顺序、规范化数值与大小写别名 |
| `mcp_client.py` | 极简 Streamable HTTP MCP 客户端，调 `query_direct`；自动分页读取超过 5000 行的结果 |
| `cloud_client.py` | 调云端 `/api/dm-sync/*` 的 HTTP 客户端（`X-DM-Token`） |
| `resilience.py` | 重试策略、两段独立熔断器、瞬时/致命错误分类 |
| `runner.py` | 任务编排：取数 → 规范化 → 分片 → 建批 → 上传 → 提交；dry-run 不写库 |
| `cli.py` / `__main__.py` | `list` / `validate` / `dry-run` / `run` / `status` 子命令 |
| `logging_util.py` | 日志脱敏（令牌、Authorization 等不落日志） |
| `logs/dm_sync.log` | 默认日志文件（自动创建，不应提交真实数据/令牌） |

云端台账（SQLite，已加入 `backend/core/db.py` 的 SCHEMA）：

- `dm_sync_batches`：批次/窗口/行数/分片数/摘要/状态（`staging → committed` 或 `failed`）。
- `dm_sync_chunks`：暂存分片，校验索引、起止位置与内容摘要；提交后清空正文。
- `dm_sync_rows`：**只有 finalize 成功后才写入**的规范化行（按 `run_id` 隔离）。
- `dm_sync_state`：`(query_code, warehouse_code)` 最近状态、成功/失败次数与最近 run_id。
- `dm_query_catalog`：查询注册快照（由批次提交时登记，查询目录没有历史数据）。

## 2. 密钥与配置

机器人只从环境变量或本地 DSH credentials 文件读取密钥，不提供命令行明文令牌参数，也不把令牌写入仓库或日志。

| 用途 | 环境变量 / credentials 引用名 | 备注 |
| --- | --- | --- |
| DataDrive MCP | `MCP_DATADRIVE_TOKEN` | 默认 URL `http://10.8.120.101:8010/mcp`；需内网/零信任可达 |
| 云端同步机器人 | `DM_SYNC_TOKEN` | 通过管理员轮换接口生成；客户端以 `X-DM-Token` 发送 |

优先级：显式函数参数 → 环境变量 → `%DSH_HOME%\.credentials.yaml`（默认 `%USERPROFILE%\.dsh\.credentials.yaml`）。
文件的格式是每行一个 `引用名: 值`，例如：

```yaml
MCP_DATADRIVE_TOKEN: "请替换为实际令牌"
DM_SYNC_TOKEN: "请替换为轮换得到的新令牌"
```

生成/轮换云端机器人令牌（管理员已登录后台、拥有 `action.scan` 权限即可；写操作需带 `X-Dashboard-Client` 请求头）：

```http
POST /api/dm-sync/token/rotate
X-Dashboard-Client: web
Cookie: <登录会话>
```

响应中的明文 `token` **只返回这一次**，请立即设置 `DM_SYNC_TOKEN` 或写入本地 credentials；状态接口不会回传明文或摘要。机器接口不依赖登录会话，仅校验 `X-DM-Token`。

常用环境变量：

- `DSH_HOME`：用于定位 `.credentials.yaml`；未设置时为当前用户主目录下 `.dsh`。
- 默认云端地址为 `http://127.0.0.1:8787`（见 `config.py`），不在本机时请按调用方部署情况配置客户端，或使用同机反代/隧道。
- 云端为生产服务器时，在运行机器设置 `DM_CLOUD_BASE_URL=http://8.163.57.96:18081`（`CloudClient` 会优先读该环境变量）。
- 日志路径默认 `tools/dm_sync/logs/dm_sync.log`，可用 `--log-file` 覆盖。

## 3. 命令

在仓库根目录（`D:\projects\work-atlas`）用项目 Python 执行：

```powershell
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
python -m tools.dm_sync list
```

若 `python` 不在 PATH，可用 DSH 运行时自带的 Python（本机为
`C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`）。

### 3.1 离线查看与校验（不联网）

```powershell
python -m tools.dm_sync list
python -m tools.dm_sync validate
python -m tools.dm_sync validate ship_tracking receipt_putaway
```

- `list`：列出已注册查询、输出列数、仓库映射。
- `validate`：不调用 DataDrive、不写任何库；校验 manifest、只读 SQL、占位符和 16 仓模板渲染（每条查询渲染 16 个仓库）。
  未知 query code 返回退出码 2。**它不验证真实数据可取、键是否唯一**——那由 `dry-run` 实查。

### 3.2 实查 dry-run（只读取 DataDrive，不写云端台账）

```powershell
# 广州仓，发运 / 收货两条查询默认均为 10 天（其他仓：发运 2 天、收货 5 天）
python -m tools.dm_sync dry-run --warehouse WMWHSE1
python -m tools.dm_sync dry-run --query ship_tracking --warehouse WMWHSE1
python -m tools.dm_sync dry-run --query receipt_putaway --warehouse WMWHSE1 `
  --start "2026-12-14 22:00:00" --end "2026-12-24 22:00:00"
```

- `--start` 含、`--end` 不含，格式固定 `YYYY-MM-DD HH:MM:SS`；不传时默认 `[end - 该仓该查询的默认天数, end)`，`end` 为当前时间（秒级）：**广州仓（WMWHSE1）发运/收货均 10 天；其他 15 仓发运 2 天、收货 5 天**。只传 `--end` 时按该策略计算 `start`；只传 `--start` 时 `end` 仍为当前时间；两者都传则原样采用。
- `--query` / `--warehouse` 可重复。省略时执行**全部注册查询 × 全部仓库**（当前为 2×16=32 个任务）。
- `dry-run` 只访问 DataDrive MCP；输出每个任务的行数、分片数、规范化摘要 `rows_sha256`、候选键重复统计。**不会调用云端、不会写任何表。**
- 行数超过 `manifest.max_rows`（当前 300000）或响应结构异常会判为失败，不静默截断。
- `--workers <1–4>`（`dry-run` / `run` 均支持，默认 **2 并发**；`--workers 1` 为顺序）：并发执行的任务数。**2026-12-25 用户已确认将 `--workers 2` 作为当前满足 5 分钟目标的运行参数，默认值改为 2。** 并发只是同时发起多个只读查询，仍走 `query_direct` 的 5000 行分页与字段脱敏。2026-12-24 深夜实测（固定 `END=2026-12-24 23:00:00`，新默认窗口，16 仓×2 查询）：顺序 350.15 秒；`--workers 2` **210.30 秒（3.50 分钟）**，32/32 成功，行数/`rows_sha256`/候选键重复统计与顺序逐项一致。DM 侧锁等待/负载未由 DBA 实测，首批建议小范围观察；详见 `docs/m1/M1_新默认窗口基准_2026-12-24.md`。

### 3.3 写入云端 `dm_*` 台账（M4.1：可加 `--apply` 增量落账）

先确保后台服务已用带新 SCHEMA/接口的代码重启（`python backend.py --no-browser` 或原有启动方式），再执行：

```powershell
python -m tools.dm_sync run --query ship_tracking --warehouse WMWHSE1 `
  --start "2026-12-14 22:00:00" --end "2026-12-24 22:00:00"
```

- 只写 `dm_sync_batches` / `dm_sync_chunks` / `dm_sync_rows` / `dm_sync_state` / `dm_query_catalog`，**不写旧表、不改旧页面**。
- 每批按 `--chunk-size`（默认 200，范围 1–5000）切分；全部上传后 `finalize` 在一个 SQLite 事务内校验并落正式行；任一片失败/缺片则批次标记 `failed`，正式行不落库。
- 退出码：0=所有任务成功（含幂等命中已提交批次）；1=至少一个任务失败；2=参数/配置错误。

**增量落账（2026-12-26 新增）**：在执行 `run` 时加 `--apply`，先走上面的取数/提交，再对每个已提交批次调用 `POST /api/dm-sync/batches/<run_id>/apply`；不加 `--apply` 仍只写 `dm_*` 暂存台账。示例：

```powershell
python -m tools.dm_sync run --warehouse WMWHSE1 --apply
```

- 仅允许已启用、已绑定分公司且已完成 `mode='online'` 切换的仓库；批次提交时间不得早于该仓最近一次线上切换完成时间。
- 落账只在同一事务中写统一账本并记 `dm_ledger_applies` 审计；同 `run_id` 重复调用返回首次结果、不重复写；同查询/仓库拒绝旧批次或更早窗口截止覆盖新批次。
- 成功时任务结果 `status="applied"`，带 `duplicate_apply`、`apply_counts`；取数/提交成功但落账失败时批次仍为 `committed`，任务结果 `failed`、退出码 1，修复后同窗口重跑可复用批次重试。
- `dry-run` 与 `--apply` 互斥。**线上当前是否已部署此能力、是否处于可演练状态，请看第 12 节；未部署时不要对线上使用 `--apply`。**

### 3.4 通过云端管理接口查看状态

```powershell
python -m tools.dm_sync status
python -m tools.dm_sync status --status failed --limit 20
```

`status` 使用 `DM_SYNC_TOKEN` 调用 `GET /api/dm-sync/batches` 与 `GET /api/dm-sync/state`（有 `action.scan` 权限的后台会话也可访问），查看最近批次、提交/失败状态和 `state`。排查时可先看 `tools/dm_sync/logs/dm_sync.log`（已脱敏）。

`--run-id-salt <字符串>`：仅当同一 `run_id` 的旧批次已失败、复核后需要另起新批次时使用。同盐、同数据、同窗口会得到同一个 `run_id`，因此默认重跑是幂等的（不会重复上传/落行）。

## 4. 仓库与查询契约

### 4.1 16 个仓库（M1 种子）

`warehouses.json` 每个条目字段：`code`（如 `WMWHSE1`）、`name`、`schema`（`wmswhN`）、`ds_id`（全部 5）、`legacy_code` / `legacy_wh_no`（旧编号）、`priority`、`default_window_days`（该仓各查询的默认取数天数）。名单：
1 广州、2 辽宁、3 江苏、4 武汉、6 湖南、7 陕西、8 贵州、9 云南、10 河北、11 山东、12 新疆、13 浙江、14 重庆、15 河南、16 四川、17 兰州（**没有 5**；seed 共 16 条）。M3 才换成“配置页可维护”的 `wh_branch` / `wh_warehouse` 配置。

### 4.2 两条注册查询

| code | 名称 | 输出 | 候选键 `key_fields` | 窗口/模式 |
| --- | --- | --- | --- | --- |
| `ship_tracking` | 发运/出库跟踪 | 39 列（旧发运列全量） | `wms单号`、`wms单行号`（SQL 已限定 `td.status = 9`；2026-12-25 确认） | 默认：广州 10 天、其他 15 仓 2 天；`snapshot_and_dataset`（M1 只写快照，不建 dataset） |
| `receipt_putaway` | 收货上架跟踪 | 25 列（旧收货上架列全量） | 收货单号、批次号、备件编码、lpn、收货日期 | 默认：广州 10 天、其他 15 仓 5 天；`snapshot_and_dataset` |

- 新增查询：在 `tools/dm_sync/queries/<code>/` 放入 `manifest.json` 和 `query.sql` → 跑 `validate` → 用 `dry-run` 实查候选键/行数。**不需要改机器人代码。**
- 列名：manifest 中 `columns` 是云端规范化输出列（发运 7 个 ERP/WMS/BO 列已还原旧表小写命名，如 `回传erp状态`；收货的 `lpn` 等同理）；`column_map` 负责把 DataDrive 返回的原始别名映射到规范列。
- 数值列用 `numeric_columns` 指定：`None`/空白保持 `None`，非空按十进制规范化成无多余零的字符串（如 `"4"`）；非法数值（含 NaN/Infinity）直接失败。其余文本列保留原显示值（不随意裁剪 LPN 空格）。
- `窗口`：发运按 `o.ENTRYDT`，收货按 `A.date1`（收货时间）**或** `C.date3`（上架时间）落在半开窗口内；Q9 规定的“收货时间在窗口内”的订单日期已改为 `max(o.ENTRYDT)`。
- `收货上架` SQL 使用 `ROW_NUMBER() OVER (PARTITION BY 收货单+批次+备件+LPN+收货时间 ...)` 去重，避免旧查询里 `LOTATTRIBUTE → 多个 PIR 虚拟仓` 的一对多扇出（旧数据中 50,193 行仅 3,724 个业务键）。
- `key_fields` 在 M1 是**候选业务键**，候选键重复统计会打印在 dry-run 结果中。M2 按用户确认（只保留 `TASK_STATUS=9`）把发运正式键定为 `(wms单号, wms单行号)`；旧库全局 `(wms_no,line_no)` 唯一索引已由 `(warehouse_code,fact_key)` 取代，详见第 11 节。收货仍按 M0 结论的候选键/dedup 口径，待正式切量实跑继续复核。**（2026-12-26 已修正：正式 SQL 现保留全部未完成任务并优先 9 行，见 12.6；上文为历史记录。）**
- 不能在 SQL 模板中写死表 schema；`{schema}` 只能来自白名单仓库种子的 `schema`。`validate` 会拒绝注释/分号多语句/写入关键字/硬编码 `WMSWH1` 样式 schema/`FETCH FIRST`/`ROWNUM` 截断/未知占位符；字符串字面量里的分号（如 `'; '`）不误杀。

### 4.3 DataDrive 5000 行单次上限与稳定分片（2026-12-26 起）

实测 `query_direct` 虽然接受更大的 `max_rows`，单次响应最多仍只返回 **5000** 行（且不会报错）。现行实现：

- `_fetch_page` 每次只查一个窗口，固定使用 `DATADRIVE_PAGE_SIZE=5000`，不再用 `OFFSET` 把多个页拼接成一个批次。
- 长于 1 天的窗口先整窗试查；返回不足 5,000 行直接采用（未分片）。若返回满 5,000 行，按 `STABLE_FETCH_SLICE_SECONDS=86400` 切成 1 天片，再对满页片递归二分（最短 1 秒）；1 秒片仍满页则抛错，拒绝静默截断。
- 每个叶子只执行一次 SQL，是一次独立快照。分片合并时：发运 manifest `slice_dedupe=reject`（任一重复键直接报错）；收货 `slice_dedupe=last`（按时间片顺序以后读版本覆盖先读版本）。未分片时仍按原规则检查重复键，发运任何重复均拒绝整批。
- 旧实现用 `OFFSET n ROWS FETCH NEXT 5000 ROWS ONLY` 逐页读取（M1 的 10 天/8 页等数据是当时实测）。它在活跃业务数据下跨页快照不一致，已于 2026-12-26 被稳定分片取代；根因与实测见第 12.5 节。

## 5. 云端接口（M1 已实现）

机器接口（`X-DM-Token`，POST，不走登录）：

| 路径 | 说明 |
| --- | --- |
| `/api/dm-sync/batches` | 建 staging 批次；同 `run_id` 同参数幂等返回已存在批次（状态可能是 `staging`/`committed`/`failed`） |
| `/api/dm-sync/batches/<run_id>/chunks` | 上传分片 `{chunk_index,row_start,rows}`；同片同摘要幂等，内容不同返回 409 |
| `/api/dm-sync/batches/<run_id>/finalize` | 提交 `{row_count,total_chunks,rows_sha256}`；校验齐全/摘要/行数后事务内落正式行并置 `committed` |
| `/api/dm-sync/failures` | 机器人上报任务失败（同 `run_id` 已失败的重复上报不累加计数） |

只读查询接口（登录会话 + `action.scan`，或机器人 `X-DM-Token`，GET）：

- `GET /api/dm-sync/catalog`
- `GET /api/dm-sync/state`
- `GET /api/dm-sync/batches?status=&limit=`、`GET /api/dm-sync/batches/<run_id>`

令牌管理接口（**仅**登录会话 + `action.scan`；机器人令牌不能管理自身）：

- `GET /api/dm-sync/token`、`POST /api/dm-sync/token/rotate`

更细的请求字段见 `backend/dm_sync/ledger.py` 的 `_validate_create` / `_validate_chunk_rows` 与 `api/dm_sync_mixin.py`。

## 6. 失败处理与重试

- 瞬时错误（连接失败/超时、HTTP 429、5xx、DataDrive“繁忙/超时/死锁”等）按 `attempts=3`、1s 起倍增、上限 8s 退避重试；致命错误（鉴权失败、SQL 语法/对象不存在、参数校验等）不重试。
- 每侧（DataDrive 取数、云端写入）各自熔断：连续 3 次瞬时失败后暂停 60s（冷却后放行一次探测）。机器人逐任务继续，不会因为一个仓库失败就静默跳过。
- DM 取数失败：`run` 模式会尽力向 `/api/dm-sync/failures` 写 `failed` 批次/状态；`dry-run` 只打印失败任务。
- 云端建批或写片/提交失败：尽力上报失败（不掩盖原始错误）；已有 `committed` 批次后迟到的失败不会回退状态。
- 所有日志经 `logging_util` 脱敏；不要绕过它直接打印请求头/令牌。

## 7. 数据与一致性提醒

- 单次 `finalize` 以单个 SQLite 事务完成「校验分片 → 写 `dm_sync_rows` → 恢复/建索引 → `committed`」，中途失败整体回滚为 `failed`，不产生“看似提交的半批”。
- 同 `run_id`（由查询、仓库、schema、窗口、规范化行摘要、salt 计算）重复 `run` 会命中已提交批次直接返回，不重复上传。
- `rows_sha256` 是规范化行数组的 canonical JSON（`ensure_ascii=False, sort_keys=True, separators=(",",":")`）的 SHA-256；与 `backend/dm_sync/ledger.py:rows_digest` 必须保持一致。
- 云 API 仅监听/部署在内部；TLS/网关与本机 `127.0.0.1` 绑定由部署环境负责（M1 不新增加密/网关）。
- **M1 未实现**：M2 正式表导入、页面切换、M3 配置页、M4 定时压测、M5 看板；不要提前修改旧表/旧页面。

## 8. 验证记录（2026-12-24）

```powershell
python tools/tests/test_dm_sync_core.py   # 全部通过
python tools/tests/test_dm_sync_flow.py   # 全部通过
python -m tools.dm_sync validate          # ok=true, 2 queries × 16 warehouses
```

实测（DataDrive 恢复后，只读 `dry-run`，窗口 `2026-12-14 22:00:00` ~ `2026-12-24 22:00:00`）：**16 仓 × 2 条查询 = 32 个任务全部 `dry-run-ok`，失败 0**。

| 查询 | 行数（16 仓） | 分片数（200 行/片） | 候选键重复组/超额行 | 耗时合计 |
| --- | ---: | ---: | ---: | ---: |
| `receipt_putaway` | 160,765 | 811 | 0 / 0 | 270.7 秒 |
| `ship_tracking` | 387,477 | 1,946 | 925 / 2,186 | 851.6 秒 |
| **合计** | **548,242** | **2,757** | **925 / 2,186** | **1,122.3 秒** |

- 广州首仓：`ship_tracking` 38,221 行（`SELECT COUNT(*)` 独立计数同为 38,221；单次 5000 上限已被自动分页为 8 页），`receipt_putaway` 13,392 行；候选键重复均为 0；`rows_sha256` 分别为 `a7a7a3d4…`、`fbce4a2a…`。
- 两条查询均来自正式 `query.sql` 模板，验证了 `{schema}`/`{window_start}`/`{window_end}` 渲染、规范化、分页与全仓访问链路。
- **候选键重复发现（仅发运）**：
  - `WMWHSE14` 重庆：924 组 / 2,185 超额行；924 组都含多个不同 `wms单号`，组内 `(wms单号,wms单行号)` 不重复，无全字段相同行 → 同一外部订单行拆成多个 WMS 订单，候选键 `外部单号+外部行号+状态` 缺 WMS 订单维度，不应在订单行层直接去重。
  - `WMWHSE17` 兰州：1 组（2 行），同一 `wms单号 0308890841` / `wms单行号 00001`。直查 `TASKDETAIL` 发现同一订单行有 `TASK_STATUS=0` 与 `9` 两条；39 列中 35 列相同，差异为拣货时间、拣货数量（0 vs 1）、拣货人、波次生成时间。当前 SQL 按 `td.status` 分组输出两行，若直接汇总订单数量可能双计，需在 M2 定任务状态/事实键口径。
- 16 仓逐仓表与诊断见 `docs/m1/M1_全仓dry-run结果_2026-12-24.md`，机读汇总见 `docs/m1/M1_全仓dry-run_2026-12-24.json`。

已知限制：

- 运行本机完成时 `10.8.120.101:8010` TCP 短暂可通并成功完成上述 dry-run；若内网/零信任断开，`dry-run` 会报连接类瞬时失败。
- 2026-12-24 的 16 仓基线 dry-run 使用统一 10 天窗口；其后按用户新口径把默认窗口改为广州 10 天、其他仓发运 2 天/收货 5 天（见第 9、10 节），显式传入的 10 天窗口仍允许。候选键重复问题（重庆多 WMS 单、兰州任务状态 0/9）尚未在代码中修复，留待 M2 正式键设计/口径确认。
- 实际跑 `run` 写入云端台账需先按新代码重启后台并生成/配置 `DM_SYNC_TOKEN`；端到端流程目前由 `test_dm_sync_flow.py` 以临时 SQLite + 本地 HTTP 假服务覆盖。

## 9. 性能评估：5 分钟目标与 5,000 行硬上限（2026-12-24，M1 签认前置）

**2026-12-24 深夜更新结论：按用户新默认窗口（广州仓发运/收货均 10 天；其他 15 仓发运 2 天、收货 5 天），顺序路径实测 350.15 秒（5.84 分钟）；加可选 `--workers 2` 后实测 210.30 秒（3.50 分钟），32/32 成功且行数、摘要与顺序结果逐项一致，已达到 5 分钟目标（详见第 10 节与新文档 `docs/m1/M1_新默认窗口基准_2026-12-24.md`）。**

以下第 9 节保留统一 10 天旧口径下的评估与回退记录，作为基线证据；这不是当前口径下的最终结论。

- **硬上限**：`query_direct` 每次最多返回 5,000 行，传更大的 `max_rows` 也不会生效；当前自动分页每翻一页都要重新执行整条 SQL。最大仓单查询结果约 4.7 万行，分页是耗时根因。
- **已尝试并废弃：SQL 内行打包（`LISTAGG`）**。虽然把总耗时降到 352 秒，但仍超过 300 秒，而且实测会让 DataDrive 对 `外部单号` 等结果字段的列级脱敏失效（打包后原值被拼进新列名，绕过脱敏）。相关代码/配置已全部回退；**禁止再用 SQL 聚合/拼接绕过脱敏或行数上限**。
- **旧口径下已实测但不启用：6 并发**。临时基准 32/32 成功，但墙钟 505.85 秒（8.43 分钟），相对顺序只快 2.22 倍，且单任务耗时明显因资源争抢变长。新窗口口径下另行实测的 **2 并发**已落地，2026-12-25 用户确认后**默认值为 2**（见第 10 节）；不建议继续加并发。
- **建议路径**：请 DataDrive 侧放宽单次返回上限到各仓最大结果集（约 4.7 万行）或提供保留脱敏的服务端游标/异步导出接口；按第一页耗时粗估，若每仓一次调用，有机会在 5 分钟内完成，但需扩容后实测。若短期无法扩容，是否接受“夜间全量 + 日常短增量”的口径需用户/业务确认。
- 完整评估、证据与待决策项见 `docs/m1/M1_性能评估_5分钟目标_2026-12-24.md`。
- 回退后验证：`python tools/tests/test_dm_sync_core.py`、`python tools/tests/test_dm_sync_flow.py`、`python -m tools.dm_sync validate` 均通过。

## 10. 新默认窗口与可选 2 并发实测（2026-12-24 深夜）

- 默认窗口：`tools/dm_sync/warehouses.json` 的 `default_window_days` 为每个仓配置；`WMWHSE1` 两查询均 10 天，其余 15 仓发运 2 天、收货 5 天。`runner.resolve_window(..., warehouse=...)` 与 `run_sync` 按仓×查询解析；显式 `--start/--end` 优先，旧的无 warehouse 调用仍回退 manifest 的 `window_days=10`。
- 并发：`--workers 1–4`，**默认 2**（2026-12-25 用户确认；`--workers 1` 为顺序）。`run_sync` 用 `ThreadPoolExecutor` 提交任务并按原顺序收集结果；`CircuitBreaker` 计数加锁。并发不改变 SQL、不绕过脱敏/5000 行分页。
- 实测（固定 `END=2026-12-24 23:00:00`）：新窗口顺序 350.15 秒（201,128 行，32/32 成功）；`--workers 2` **210.30 秒**（201,128 行，32/32 成功，所有任务的行数/摘要/候选键重复统计与顺序一致）。相对旧统一 10 天顺序基线 1,122.3 秒：新窗口顺序 -68.8%，2 并发约 5.34 倍加速。2 并发实测 3.50 分钟，达到 5 分钟目标。
- 验证：`python tools/tests/test_dm_sync_core.py`（120 OK / 0 FAIL）、`python tools/tests/test_dm_sync_flow.py`（59 OK / 0 FAIL）、`python -m tools.dm_sync validate` 通过；新默认窗口 + `--workers 2` 用真实只读冒烟（WMWHSE17、WMWHSE13 收货）核对行数/摘要一致。
- 证据与边界：`docs/m1/M1_新默认窗口基准_2026-12-24.md`、`docs/m1/M1_新默认窗口dry-run_2026-12-24.json`、`docs/m1/M1_新默认窗口_2并发基准_2026-12-24.json`。全量 16 仓基准用临时基准脚本在同口径显式窗口下跑正式 `runner.run_task`；落地后的默认窗口与 CLI `--workers 2` 用单测 + 2 仓真实冒烟验证，未再跑第三轮全量 16 仓。未对真实云端执行 `run`。
- **取数跨度是配置项**：每仓默认取数天数在 `tools/dm_sync/warehouses.json` 的 `default_window_days`（按查询 code 分键），当前广州 10/10、其他仓发运 2/收货 5；代码里 `runner.window_days_for/resolve_window` 从配置读取，不需要改代码即可调整。后续 M3 配置页维护同名字段。

## 11. M2 账本、主键与数据范围（2026-12-25）

### 11.1 范围与结论

- **已完成（后端层）**：`ship_lines` / `inbound_lines` 补列与旧库迁移；`warehouse_code/source/authority/fact_key/biz_date`；16 仓种子与分公司/仓库/账号归属最小模型；统一数据范围入口 `warehouses.scope_clause`；`dm_ledger.apply_dm_rows` 的接管/冻结/冲突/对账规则；旧 CSV 导入 `ingest.py` 按仓库隔离且行哈希口径不变。
- **未做（按计划属 M3+）**：`wh_branch` / `wh_warehouse` 的维护 API 与配置页；数据范围接入真实 API/导出/看板/页面；DM 结果自动/手动写入正式 `ship_lines` / `inbound_lines` 的入口启用；切换开关、旧下载任务停用、`outbound_archive` 改造。本次没有任何“切流”动作，旧 WMS 下载任务仍保持原样。
- 正式库 `data/dashboard.db` 未在本次改动中迁移；所有迁移验证都在数据库副本上完成。服务升级启动时会自动跑 `_migrate`（内含 `_migrate_ledger`），上线前应先备份数据库。

### 11.2 表结构与迁移（`backend/core/db.py`）

- **发运新增业务列**：`external_no, external_no2, external_line_no, customer_code, customer_type, order_created_date, is_bo, out_warehouse_code, custody_exempt, is_adjust`，合计 39 个业务字段可落库（旧 `query` 已含其余 29 个）。
- **收货新增业务列**：`recv_month, suggest_loc, supplier, erp_resp, erp_dt, ship_no, invoice_no`；加上原有 18 个业务列，共 25 列输出可落库。
- **统一元数据列**：两表各有 `warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1'`、`source TEXT NOT NULL DEFAULT 'wms_file'`、`authority TEXT NOT NULL DEFAULT 'legacy'`、`fact_key TEXT`、`biz_date TEXT`。`users` 新增 `branch_id INTEGER`。
- **迁移标记**：`meta.m2_ledger_v1 = '1'`；旧行回填规则：`warehouse_code='WMWHSE1'`、`source='wms_file'`、`authority='legacy'`；旧发运键 `legacy:ship:<HEX(wms_no)>:<HEX(line_no)>`（缺键退化为 `legacy:ship:id:<id>`），旧收货键 `legacy:inbound:<HEX(line_key)>`（缺键退化为 `id`）。
- **唯一约束**：删掉旧 `ux_ship_line`；新增 `ux_ship_fact(warehouse_code, fact_key)`、`ux_inbound_fact(warehouse_code, fact_key)`、`ux_inbound_line(warehouse_code, line_key)`。旧 `inbound_lines` 定义中的 `line_key TEXT UNIQUE`（全局唯一）会阻止多仓并存，迁移时以显式 33 列重建该表去掉列内 UNIQUE，再建新索引；保留原 `id` 与全部数据。
- **触发器**：DM 来源行插入时必须有 `fact_key`（`source='dm'` 且空则中止）；旧来源行缺 `fact_key` 时自动补齐 legacy 键（`trg_ship_fill_legacy_fact` / `trg_inbound_fill_legacy_fact`）。`_migrate` 末尾统一调用 `_migrate_ledger`，因此旧测试脚手架（`executescript(db.SCHEMA); db._migrate(conn)`）也具备新索引。
- **迁移副本实测（2026-12-25）**：对正式库副本执行 `init_db()`，4.57 秒完成；`ship_lines` 202,471 行、`inbound_lines` 112,191 行迁移前后旧业务列哈希不变（`sha256` 前缀 `2a77e1416a2711af` / `10f621fc43bb56b2`）；全部旧行 `authority='legacy'` 且均有 `fact_key`；`wh_warehouse` 16 行；`PRAGMA integrity_check` 为 `ok`；再次 `init_db()` 哈希不变（幂等）。验证副本在 `D:\projects\.tmp\m2_live_copy.db`，不是正式库。
- **种子**：`init_db()` 末尾 `warehouses.ensure_seeded(conn)` 读 `tools/dm_sync/warehouses.json`，写 16 个 `wh_warehouse`（`WMWHSE1/2/3/4/6/7/8/9/10/11/12/13/14/15/16/17`，schema `wmswhN`，`ds_id=5`，含 `default_window_days`）；初始 `branch_id` 为 NULL、不预设分公司（广州等分公司归属由 M3 配置页维护）。种子flag `wh_seed_v1` 防重复插入。

### 11.3 发运正式键与 SQL 变更

- 2026-12-25 用户确认：**只保留 `TASK_STATUS=9` 的 WMS 任务**。`tools/dm_sync/queries/ship_tracking/query.sql` 的 `WHERE` 增加 `AND td.status = 9`；`manifest.json` 的 `key_fields` 改为 `["wms单号","wms单行号"]`。**（历史口径，已于 2026-12-26 被 12.6 修正覆盖：保留全部未完成任务并优先 9 行。）**
- DM 事实键 `dm_ledger.dm_fact_key` = `"dm:" + sha256(JSON([warehouse_code, row[key_fields...]]))`（紧凑 JSON、UTF-8、字段值按 strip 后空串处理）；同一批次内重复 `fact_key` 直接拒绝写入。
- `td.status` 参与 SQL 分组但不在 39 列输出中；M1 期间已用旧 DM 16 仓 dry-run 发现重庆/兰州存在同 `(外部单号,外部行号)` 跨 `td.status` 重复，加入 `td.status=9` 后需再跑一次 16 仓 dry-run（DataDrive 恢复后）确认全仓无重复。**本次 M2 未重跑 DM 全仓 dry-run，也未执行真实 DM 落库。**
- 旧 CSV 导入（`backend/collect/ingest.py`）的 `ship_lines` upsert 改为 `ON CONFLICT(warehouse_code, fact_key)`：按 `(warehouse_code, legacy_ship_fact_key)` 查找既有 legacy 行，`id` 保持；`authority` 行不被旧导入覆盖；新 legacy 行按默认 `authority='legacy'`、`source='wms_file'` 写入。旧发运行哈希与导入行为兼容。收货导入同理，`line_key` 查找限定 `warehouse_code`，冲突键改为 `(warehouse_code, line_key)`。

### 11.4 终态与接管/冻结规则（`backend/dm_ledger.py`）

- **发运终态**（Q1–Q3）：`status ∈ {"已全部发运","关闭"}` 且：`erp_required == "否"`（明确无需回传）或（`erp_required == "是"` 且 `erp_status == "回传ERP成功"`）。`erp_required` 为 NULL/空不算完成；ERP 失败不算，之后回传成功可转终态；已分配等状态不算作业完成。
- **收货终态**（Q4–Q6）：`erp_status == "全部成功"`（部分回传/NULL 不算）且满足其一：① `put_time` 非空且 `qty_put >= qty_recv`（`Decimal` 比较）；② `erp_wh ∈ {"长安备件直发库","南宁托管库"}`（业务免上架，但 ERP 仍必须“全部成功”）。部分上架、上架达标但无上架时间、直发库/托管库 ERP 未成功均不算终态；广州备件主库库 `上架量=0/空且 ERP成功` 的 23 行按异常未完成保留（不可当作豁免）。
- **`apply_dm_rows(conn, warehouse_code, query_code, rows, manifest, now=None, dry_run=False)`**：
  - 旧 `authority='legacy'` 行：若已是终态则冻结原样（计入 `frozen_legacy`）；未完成则按同键（发运：旧事实键 `legacy_ship_fact_key`；收货：先旧 `fact_key`，再旧 `line_key`）接管，复用原 `id`，写 DM 当前值并将 `source/authority` 置 `dm`，计入 `taken_over`。
  - DM 行：终态冻结（`frozen_dm`），未终态下轮继续更新（`updated`）；新键插入（`inserted`）。
  - 同一键同时存在旧行和 DM 行且 id 不同 → 计入 `conflicts`；非 dry-run 时只要存在冲突整批抛 `LedgerError`，不做部分写入。写操作全部在一个 `db.transaction(conn)` 内。
  - 返回值是含 `incoming_rows/inserted/taken_over/updated/frozen_legacy/frozen_dm/conflicts` 的对账 dict；新增字段落库后旧行不丢值。`reconciliation_report(...)` 按 `warehouse_code/query_code/biz_date` 只读汇总 `total/terminal/open/by_authority/...`。
- **数据归一化落库口径**：发运/收货数值等旧账本用 `_num`（空或不可解析→0.0，可解析→float；百分比→/100）；关键终态比较用 `Decimal`；日期时间统一成旧展示格式（`yyyy-mm-dd HH:MM:SS` / 日期 `yyyy-mm-dd`）；`biz_date` 发运用 `order_date[:10]`（Q9：订单日期取 `max(o.ENTRYDT)`），收货 `biz_date=recv_date`；文本保留显示值，`LPN` 不裁剪（同时用于去重/键的辅助函数会按需 strip）。`recv_month` 取 `recv_time[:7]`，`put_date` 取 `put_time[:10]`，与旧 ingest 口径一致。

### 11.5 分公司与数据范围（`backend/core/warehouses.py`）

- 表：`wh_branch(id, name UNIQUE, created_at)`；`wh_warehouse(id, code UNIQUE, name, schema UNIQUE, ds_id DEFAULT 5, branch_id, priority, legacy_wh_no, enabled DEFAULT 1, default_window_days, data_start_on, created_at, updated_at)`（`enabled` 启停默认 1）；`users.branch_id` 归属单一分公司。总部身份沿用 `backend/core/auth.py:is_admin`（`action.users.manage` 权限），不新建 `admin.manage`。
- 函数：`seed_warehouses/ensure_seeded`、`list_warehouses(conn, enabled_only=False)`、`get_warehouse(conn, code)`、`list_branches`、`get_branch`、`set_user_branch(conn, user_id, branch_id)`、`get_user_branch_id`、`is_hq_user`、`enabled_warehouse_codes`、`effective_warehouse_codes(conn,user)`、`scope_clause(conn,user,column="warehouse_code",alias="")`、`user_scope`。
- 统一范围入口：总部/管理员（`action.users.manage`）→ `("", [])`（不限制，调用方仍可叠加自己的过滤）；普通账号取 `users.branch_id` 对应分公司下 **启用的** 仓，返回 `(" AND <alias.column> IN (?,...)", [codes])`；未分配分公司/该分公司无启用仓 → `(" AND 1=0", [])`（默认拒绝）。`column` 仅允许 `^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$`，防止 SQL 注入。**M3 须把所有列表/导出/看板/详情 API 的 `WHERE 1=1 {scope_clause}` 接上；当前尚未接线，旧 `scope_rows/scope_summary` 仍在，不要误以为页面已生效。**

### 11.6 测试与验收

- 新增/更新测试：`tools/tests/test_dm_ledger_m2.py`（种子与 16 仓、分公司/账号归属、范围入口含本分公司/别名/总部/未分配/越权参数/非法列名、列与索引、终态矩阵、键生成、`apply_dm_rows` 的接管/冻结/冲突/幂等/对账及旧库迁移重复执行）；`tools/tests/test_sqlite_temp_store.py` 兼容新索引；`tools/tests/test_ingest_tms_skip.py` 回归通过。
- 2026-12-25 结果：`test_dm_ledger_m2.py` 全部通过；`test_ingest_tms_skip.py` 通过；`test_dm_sync_core.py` 120 OK / 0 FAIL；`test_dm_sync_flow.py` 59 OK / 0 FAIL；`python -m tools.dm_sync validate` 通过。
- 全量 `tools/tests/run_all.py`：**未全绿**，失败仍为 6 个既有用例 `test_labor_detail.py, test_overview_widgets.py, test_part_master.py, test_permission_nav.py, test_widget_presets.py, test_wms_install.py`（与 M1 前相同；本 M2 触及的测试均通过）。完整日志 `D:\projects\.tmp\test_all_m2_final_20261225.log`。新增空表/新索引不得掩盖这些既有失败，也不能据此声称全量通过。
- 未验证项：真实 DataDrive 的 16 仓 `td.status=9` 全仓 dry-run；正式库迁移是在副本验证（生产启动前先备份）；真实多用户/API 接线后的越权导出（范围函数单测已通过，但 M3 接线后需端到端 HTTP 测试）。

### 11.7 后续（M3）对接点

1. 仓库/分公司/账号归属配置 API + 页面：读写 `wh_branch` / `wh_warehouse` / `users.branch_id`；配置页必须能维护 `default_window_days`、启停、分公司、schema/ds_id/priority；每次变更审计并递增 `data_version`。
2. 将 `warehouses.scope_clause` 接入所有 `/api/*` 列表、导出、看板、详情：查询使用 `WHERE 1=1` + 子句参数；导出与单条详情必须同样过滤，防越权。
3. DM 落库入口：只在 M3 接 `apply_dm_rows`（后台任务或管理接口），默认 dry-run；首次启用前备份并跑预检/对账；`outbound_archive` 换成直查仍未开始。
4. M3 结束后再实测真实 DM 全仓 dry-run、页面回归、旧下载任务暂停/下线。

## 12. M4.1 增量落账与当前状态（2026-12-26）

### 12.1 当前事实

- 2026-12-25 23:17–23:18 JST 完成 `cutover_id=1`：`WMWHSE1` 发运账本当时为 legacy 228,379 + DM 7,864，收货 legacy 135,039 + DM 1,921（历史里程碑）。旧三个 WMS 下载任务保持 Disabled。
- **2026-12-26**：M4.1 增量版已发布并完成 4 轮手工演练，最新 release `20261226-102537`，`work-atlas` active、health 正常。第 4 轮后生产：**发运 236,287 = legacy 228,379 + DM 7,908；收货 136,981 = legacy 135,039 + DM 1,942**；`dm_sync_batches=6`、`dm_ledger_applies=5`（第 3 轮被 409 拒绝的发运批次 `dm-96861219a20231797f745776` 仍留 `committed`、未落账，供审计）。三个旧 WMS 任务仍 Disabled，**未启用定时 DM 同步**。
- 详细时间线、发布备份哈希、各轮计数、失败与修复证据见 `docs/m4/M4.1_手工演练执行记录_2026-12-26.md`；用户操作与通过标准见 `docs/m4/M4.1_增量落账与手工演练指南_2026-12-26.md`。

### 12.2 新增模块与接口

- `backend/dm_incremental.py`
  - `apply_committed_batch(conn, run_id, applied_by="dm_sync")`：只接受 `committed` 批次；校验 manifest/行数/摘要；要求仓库已启用、已绑定分公司且有最近一次 `completed` + `online` 的 `dm_cutover_runs`；批次 `committed_at >= cutover.completed_at`；拒绝已落账更新的批次顺序或更晚窗口截止被旧批次回退。
  - 每个 `run_id` 最多成功落账一次；重复调用返回首次结果并带 `duplicate=True`。先执行校验和 `backend.dm_ledger.apply_dm_rows`，把账本更新与 `dm_ledger_applies` 审计放在同一个 `BEGIN IMMEDIATE` 事务。
  - `get_apply(conn, run_id)`、`list_applies(conn, warehouse_code=None, query_code=None, limit=50)`：只读查询落账审计。
- `backend/core/db.py`：新增 `dm_ledger_applies`（`run_id` 主键即幂等键；`batch_rowid` 建批次顺序；另有 query/warehouse/窗口/提交/落账时间/操作人/`counts_json`）与 `ix_dm_ledger_applies_order` 索引。
- `api/dm_sync_mixin.py`、`api/routes.py`：新增机器接口 `POST /api/dm-sync/batches/<run_id>/apply`（`X-DM-Token`，`applied_by='dm_sync'`）；管理批次详情接口附带 `ledger_apply`。`dm_sync_mixin` 的 `_call_ledger` 把 `LedgerError.status` 映射到 400/404/409/422 HTTP 状态。
- `tools/dm_sync/cloud_client.py`：新增 `CloudClient.apply_batch(run_id, timeout=None)`，请求 `POST /api/dm-sync/batches/<run_id>/apply`；5xx/429 沿既有客户端瞬时错误策略重试，4xx 为致命错误，由 runner 的 `_apply_committed` 捕获。
- `tools/dm_sync/runner.py`、`cli.py`：`run --apply` 在批次提交成功后调用云端落账，结果 `status="applied"`、`duplicate_apply`、`apply_counts`、`ledger_apply`；落账失败时结果 `status="failed"`、退出码 1，但已提交批次仍保留 `committed`。`dry-run --apply` 会被拒绝。不带 `--apply` 的 `run` 和 `dry-run` 行为不变。

### 12.3 离线验证

- `tools/tests/test_dm_incremental.py`：**75 项通过**（按查询/仓库隔离、重复落账、旧批次/旧窗口拒绝、同窗新批次、提交时间早于切换、预切换批次拒绝、`dry-run` 不落账、冲突回滚、终态冻结、API 401/404/409、审计与 HTTP 机器接口）。
- `tools/tests/test_dm_incremental_flow.py`：**13 项通过**（真实 `runner.run_task` + SQLite，覆盖首次 `--apply`、同窗口幂等重跑、落账失败保留 `committed` 并可在修复后重放）。
- 回归通过：`test_dm_ledger_m2.py`、`test_m4_online.py`（18/0）、`test_m4_confirmations.py`（13/0）、`test_m3_archive_scope.py`、`test_dm_sync_core.py`、`test_dm_sync_flow.py`；`python -m tools.dm_sync validate` exit 0。
- 上述为增量落账首次实现时的离线测试；稳定分片的测试与真实生产实测见 12.5 节与执行记录。

### 12.4 手工演练（不必启用调度）

在已完成的演练中，用户只需保持万友零信任在线，对发布、停旧任务、生成令牌等关键动作分别确认，并可在每轮后通过管理后台“组织与仓库 → 云端同步台账”核对批次；不需要登录服务器、改库或手调令牌。命令行由助手或用户执行：

1. 第 1 轮 `python -m tools.dm_sync run --warehouse WMWHSE1 --apply`（默认发运+收货各回溯 10 天）。
2. 第 2 轮使用第 1 轮的同一 `--start`/`--end` 立即重放，预期 `duplicate_apply=true`、不新增云端批次、账本行数不变。
3. 有新数据后再执行不带 `--start`/`--end` 的 `run --warehouse WMWHSE1 --apply`；检查结果均为 `applied`、无冲突。

**出现落账失败/冲突/异常行数/旧任务被启用就停手**，保留 `committed` 批次不要手工改库。暂时性服务故障、原批次数据完整时可用同窗口重跑复用批次；若批次自身含重复键等坏数据（如第 3 轮失败发运批），同窗口只会复用坏批次，必须修复取数后用新窗口重跑。完整通过标准、命令示例和发布脚本修复说明见 `docs/m4/M4.1_增量落账与手工演练指南_2026-12-26.md`。

### 12.5 稳定分片修复与第 4 轮实测（2026-12-26）

- 第 3 轮（09:59–10:02 JST）新业务数据到达后，旧 OFFSET 实现取回的发运批次含 5 组页边界重复，提交后 apply 被 409 拒绝（`重复 fact_key ... dm:6d0e...`）；收货成功（inserted 4、updated 1,739）。发运批次保留 `committed`、未落账。只在排序里追加唯一列无法解决活跃数据的分页漂移。
- 修复：`tools/dm_sync/runner.py` 改用 4.3 节的“整窗探测 + 时间递归二分”稳定分片；`config.py` 新增 `STABLE_FETCH_SLICE_SECONDS=86400`；`registry.py` 校验 `slice_dedupe ∈ {reject,last}`；发运/收货 manifest 分别设 `reject`/`last`。新增 `tools/tests/test_dm_stable_fetch.py` **14/0**；回归 `test_dm_sync_flow.py` 13/0、`test_dm_incremental.py` 75/0、`test_dm_incremental_flow.py` 13/0、`test_dm_sync_core.py` 全过、`test_m4_backup.py` 8/0、`deploy_script_selftest.ps1` 通过。
- 真实只读干跑（10:13:34–10:17:00 JST）：收货 13,321 行 / 0 重复 / 86.1s；发运 37,038 行 / 0 重复 / 118.5s；exit 0。数据为实时快照，点数会变。
- 发布 `20261226-102537`（前版 `20261226-002027`），发布前备份 `/opt/work-atlas/backups/m4_pre_stable_20261226_101911.db`（quick_check ok、verify ok），本机与远端 `runner.py` SHA256 一致。
- 第 4 轮（10:26:37–10:31:00 JST，`run --warehouse WMWHSE1 --apply --workers 1`，exit 0）：
  - 收货 `dm-44111ce1a15520e4af16c378`：13,257 行 / 67 片，`applied`、duplicate_apply=false、conflicts=[]、inserted 17、updated 1,649、frozen_legacy 11,316、frozen_dm 275。
  - 发运 `dm-afcd2744bfa4f4e2d909475b`：37,194 行 / 186 片，`applied`、duplicate_apply=false、conflicts=[]、inserted 44、updated 7,041、frozen_legacy 29,695、frozen_dm 414。
- 只读核验：quick_check ok，release `20261226-102537` active、health 正常；发运 236,287 = 228,379 + 7,908；收货 136,981 = 135,039 + 1,942。`dm_sync_batches=6`、`dm_ledger_applies=5`。旧三 WMS 任务仍 Disabled，未启用定时调度。完整证据在 `docs/m4/M4.1_手工演练执行记录_2026-12-26.md` 与 `.tmp/m4_1_round4_db_state.json`。

### 12.6 发运状态修复与第 5 轮同步（2026-12-26 11:15–11:19 JST）

- **问题**：12/25 发运 408 条已在 DM 账本中的行停在 `外部创建`，源库已推进到待运/已发放/已全部发运。旧查询只取 `td.status = 9`，这些非 9 行不再出现在结果集，增量永不刷新它们。这不是分页漂移，也不是缓存。
- **查询修正**：`tools/dm_sync/queries/ship_tracking/query.sql` 保留全部未完成任务；若同一 WMS 单行同时存在 `TASK_STATUS=9`，只保留 9 行：
  `td.status = 9 OR NOT EXISTS (SELECT 1 FROM {schema}.TASKDETAIL TD9 WHERE TD9.ORDERKEY = od.SONO AND TD9.ORDERLINENUMBER = od.SOLINENUMBER AND TD9.status = 9)`。
  `manifest.json` 描述同步更新；`test_dm_stable_fetch.py` 新增 1 项查询语义断言（现 15/0）。
- **账本边界**：`backend/dm_ledger.py` 的 `apply_dm_rows(..., takeover_legacy=True)` 新增开关；`backend/dm_incremental.py` 固定传 `False`。因此增量只更新/冻结既有 DM 行、插入新 DM 行，**legacy 行（含非终态）一律只读并计入 `skipped_legacy`**；切换入口仍默认允许接管。终态冻结不变。
- **真实只读 dry-run**：`fetch_rows` 取 `[2026-12-16 00:00:00, 2026-12-26 00:00:00)` → 37,778 行、0 重复、99.85s；状态分布：已全部发运 36,831、关闭 87、外部创建 71、未开始 1、待运 623、已发放 163、已全部拣选 2。原 408 条全部回到结果中（已发放 160 / 待运 242 / 已全部发运 6）。输出 `.tmp/ship_all_status_dryrun_20261226.json`。
- **回归**：`test_dm_stable_fetch.py` 15/0；`test_dm_incremental.py` 78/0；`test_dm_sync_flow.py` 全部通过；`test_m4_online.py` 18/0。
- **发布**：前热备份 `/opt/work-atlas/backups/m4_pre_shipfix_20261226_111347.db`（682,135,552 字节，SHA256 `359cc8f90f50e997d0dc60fb86fb9dfefceed38ad191bd7bb1b46f305f2a0a86`，quick_check ok）；release `20261226-111503`，health ok，quick_check ok。
- **第 5 轮**（`run --warehouse WMWHSE1 --apply --workers 1`，exit 0，窗口 `[2026-12-16 11:15:40, 2026-12-26 11:15:40)`）：
  - 收货 `dm-e4310c0add1d589750fbea6c`：13,202 行 / 67 片，`applied`，inserted 74、updated 1,666、frozen_legacy 11,187、frozen_dm 275、skipped_legacy 0、conflicts []。
  - 发运 `dm-2ad387135311e28dcbe9012e`：37,747 行 / 189 片，`applied`，inserted 473、updated 5,663、frozen_legacy 29,285、frozen_dm 2,244、skipped_legacy 82、conflicts []。
- **修复后生产**：发运 236,760 = legacy 228,379 + DM 8,381；收货 137,055 = legacy 135,039 + DM 2,016；`dm_ledger_applies=7`。12/25 状态：已全部发运 3,092、待运 607、已发放 121、已全部拣选 2（原外部创建 408 清零；总数 3,822 含新增 23 行）。与备份逐行比较：切换时同批 822 条 DM 行中 408 条状态变化，legacy 状态差异 0。旧三 WMS 任务仍 Disabled，未启用定时同步。完整证据见 `docs/m4/M4.1_手工演练执行记录_2026-12-26.md` 第 11 节。

## 13. 定时 DM 同步启用与首次自动落账（2026-12-26）

### 13.1 已启用的计划任务与配置

- 本机 Windows 计划任务 **`WMS-DM-Sync-WMWHSE1`** 已启用：每 **5 分钟**触发一次，运行账户 `Administrator`（Interactive、Least Privilege），动作为 `wscript.exe //B "D:\projects\work-atlas\tools\dm_sync\run_dm_sync.vbs"`，工作目录 `D:\projects\work-atlas`；设置 `MultipleInstances=IgnoreNew`、`StartWhenAvailable=true`、单次执行上限 30 分钟。VBS 只负责隐藏窗口启动 `python -m tools.dm_sync.scheduler run --config ...` 并回传退出码；并发控制由 Python 的 `scheduler.lock` 与任务计划程序的 `IgnoreNew` 双重保证。旧三个 WMS 任务保持 `Disabled`，`DSH_TestWMS3` 未动。
- **2026-12-26 起业务配置由云端托管**：本机 `tools/dm_sync/scheduler.json` 只保留云端启动配置 `config_source="cloud"`、`cloud_base_url="http://8.163.57.96:18081"`、`timeout=10.0`，不再保存仓库/时间段/滚动天数/并发。管理员在线上「组织与仓库 → DM 定时同步」保存配置；每次触发通过 `GET /api/dm-sync/scheduler-runtime`（`X-DM-Token`）获取带版本号的配置及仓库定义，不缓存旧配置。云端未配置、网络/令牌错误或仓库被停用/删除时，该次状态为 `config_unavailable`（或运行配置校验失败）、不取数也不产生批次，按原计划任务继续等下一周期。
- 线上第一次保存后的业务配置：`enabled=true`；`warehouse=WMWHSE1`；运行时间段 **08:05–20:05**（按 `schedule_utc_offset="+09:00"`，即 **JST**，含起止时刻）；`rolling_days={"ship_tracking": 3, "receipt_putaway": 5}`；`workers=1`。修改时间段/滚动天数/启停/仓库无需重注册计划任务；API 保存使用 `revision` 乐观锁、仅具 `action.users.manage` 权限的管理员可写，并写审计 `dm_sync.scheduler.update`。被调度配置引用的仓库（即使调度当前停用）不能停用或删除。
- **时间口径**：运行时间段判定、取数窗口字符串（`[schedule_now - rolling_days, schedule_now)`）、runner 的 `now`、批次窗口与状态时间统一使用 `schedule_utc_offset` 所在时区的本地时间（当前 JST）；`check` 中的 `machine_now` 才是本机系统时间（CST）。这保证与手工演练落账的 JST 窗口截止可比、单调递增。`rolling_days` 是滚动窗口天数，不是增量水位；每次全量拉取近 N 天再按幂等批次落账。
- 运行证据：`tools/dm_sync/logs/scheduler.log`（调度事件）、`logs/launcher.log`（包装器启动/退出码）、`logs/scheduler_last.json`（最近一次结构化状态，原子写入）；`logs/scheduler.lock` 为单实例锁。日志与运行态文件由 `logs/.gitignore` 忽略。手工核对：`python -m tools.dm_sync.scheduler check` 只读配置并打印本机时间、JST 时间、当前是否在窗内以及“若现在运行”的起止窗口，不发起同步。
- 暂停/恢复：管理员可在「组织与仓库 → DM 定时同步」把**总开关**设为停用/启用并保存，下一次计划任务触发即生效（关闭时返回状态 `disabled`、退出码 0，不取数）；本机仍可用 `Disable-ScheduledTask -TaskName 'WMS-DM-Sync-WMWHSE1'` / `Enable-ScheduledTask -TaskName 'WMS-DM-Sync-WMWHSE1'` 紧急停/启整个计划任务。旧 WMS 任务无需也不应重新启用。

### 13.2 首次自动运行暴露并修复的时间口径问题

- 2026-12-26 11:50:00 JST（本机 CST 10:50:00）计划任务第一次自动触发。当时实现用本机 CST 生成取数窗口与批次截止（发运窗口 `[2026-12-23 10:50:00, 2026-12-26 10:50:00)`、收货窗口 `[2026-12-21 10:50:00, 2026-12-26 10:50:00)`），而第 5 轮手工落账的截止是 **JST 11:15:40**。两查询都取数并提交成功（发运 12,840 行 / 65 片，`run_id=dm-589db165d083cba1b9d58b87`；收货 6,458 行 / 33 片，`run_id=dm-9e965365884a8233dce62922`），但落账均被云端 HTTP 409 拒绝：`批次窗口过旧：... 已落账截止 2026-12-26 11:15:40 ...，本批截止 2026-12-26 10:50:00 更早`。两个批次保持 `committed`、未落账（审计留存），此次任务退出码 1。
- 修复：`scheduler.py` 中取数窗口、runner `now` 与状态时间全部改为 `schedule_now`（配置时区 JST）；本机时间仅用于 `check.machine_now` 诊断。注册/暂停/恢复计划任务时先暂停再修复，修复离线验证通过后才恢复启用。
- 离线测试 `tools/tests/test_dm_scheduler.py` 更新后 **65 项通过 / 0 失败**，新增覆盖：`schedule_utc_offset` 合法性；同一 UTC 时刻在 `+09:00` 为 09:04（在窗内）、在 `+08:00` 为 08:04（窗外）；取数窗口截止随时区配置变化（`+08:00` 时为 08:04 而非 JST 09:04）；`check` 的生效窗口使用配置时区。

### 13.3 修复后首次成功的自动落账

- 计划任务恢复启用后，于本机 CST **10:55:01**（JST **11:55:02** 开始记日志）自动触发并成功完成；`LastTaskResult=0`、包装器退出码 0、状态文件 `status=ok`、`active_now=true`、`duration_ms=116899`，JST 起止 `11:55:02–11:56:58`。
- 两个查询均为首次应用（`duplicate_apply=false`、`conflicts=[]`）：

  | 查询 | JST 窗口 | 行数 / 稳定分片 | run_id | 落账计数 | 结果 |
  |---|---|---:|---|---|---|
  | 发运跟踪 | `[2026-12-23 11:55:02, 2026-12-26 11:55:02)` | 11,014 / 56 | `dm-e5d439f3a159b89dc2346fc3` | inserted 59、updated 3,681、frozen_legacy 5,061、frozen_dm 2,211、skipped_legacy 2、taken_over 0、conflicts [] | `applied` |
  | 收货上架 | `[2026-12-21 11:55:02, 2026-12-26 11:55:02)` | 6,243 / 32 | `dm-a73b190f80072265f417cef1` | inserted 47、updated 1,009、frozen_legacy 4,917、frozen_dm 270、skipped_legacy 0、taken_over 0、conflicts [] | `applied` |

- **下一周期确认**：计划任务于本机 CST 11:00:00（JST 12:00:01 开始记日志）再次自动运行，JST **12:01:47** 完成，包装器退出码 0、`LastTaskResult=0`、`status=ok`、`duration_ms=106249`。发运 `run_id=dm-731967aeaa8a985f07763cac`（11,014 行 / 56 片）`applied`：inserted 0、updated 3,740、frozen_legacy 5,061、frozen_dm 2,211、skipped_legacy 2、conflicts []；收货 `run_id=dm-fc5a378105a99f9c1189946c`（6,249 行 / 32 片）`applied`：inserted 9、updated 1,056、frozen_legacy 4,914、frozen_dm 270、skipped_legacy 0、conflicts []；均 `duplicate_apply=false`。至此已确认连续两个 5 分钟周期自动落账成功；任务保持启用，最后核对时计划程序显示下一轮为本机 CST 11:05:05。核对时以 `scheduler.log` 的 JST 时间和 `launcher.log` 的实际 start/exit code 为准；`Get-ScheduledTaskInfo.LastRunTime` 为计划程序显示值，可能比 `launcher.log` 的 start 快数十秒，不影响触发和退出结果。

### 13.4 侧栏“出库数据更新”改为跟随 DM 发运落账时间

- 口径：`GET /api/meta.outbound_updated_at` 改为优先返回 `MAX(ship_lines.updated_at)`（最近一次 DM 发运落账实际新增/更新行的时间），不再优先展示旧的出库归档文件时间；没有可见发运数据时回退 `outbound_archive.latest_updated`。查询受临时视图仓库范围约束，普通用户只看到本分公司启用仓的最新时间；显示时仍按既有口径取前 16 位（`YYYY-MM-DD HH:MM`，服务器本地时间）。
- 实时刷新：`POST /api/dm-sync/batches/<run_id>/apply` 首次落账成功（`duplicate=false`）后递增 `data_version` 并经 `HUB.broadcast` 推送 SSE `update`，已打开页面会失效重取 `/api/meta`；重复 apply 不推进版本、不广播。前端 `useMeta` 另加 30 秒 `refetchInterval` 作为长开页面兜底。
- 回归：新增 `tools/tests/test_sidebar_outbound_updated_at.py`（6 项通过，覆盖旧归档回退、管理员/分公司用户范围、再次落账后时间前进）；更新 `tools/tests/test_dm_incremental.py`（80 项通过，覆盖 apply 推进版本并广播、duplicate 不广播）。相关测试 `test_dm_incremental_flow.py`、`test_m3_outbound_scope.py`、`test_m4_online.py`、`test_m4_confirmations.py`、`test_m3_scope_config.py` 均通过。
- 发布与线上验证（2026-12-26 CST）：发布到 `/opt/work-atlas/releases/20261226-112843`，健康检查通过（11:29:18）。发布后 `GET /api/meta.outbound_updated_at=2026-12-26 11:26:03`、`version=28462`，与线上 `MAX(ship_lines.updated_at)`（11:26:03）一致，旧归档 `outbound_archive.updated_at` 仍为 2026-12-25 21:02:36；线上页面引用的 JS 已包含轮询配置。
- 下一自动周期（本机 CST 11:30:00 触发，JST 12:30:01 开始）：12:31:59 完成、`status=ok`、launcher 退出码 0、`duration_ms=118521`。发运 `dm-95b3bd0a795a63e9fbf5bec5`（12,191 行 / 61 片）`applied`：inserted 0、updated 4,949、frozen_legacy 5,029、frozen_dm 2,211、conflicts []；收货 `dm-f830e787acf3253b63b482e2`（6,325 行 / 32 片）`applied`：inserted 26、updated 1,124、frozen_legacy 4,905、frozen_dm 270、conflicts []。CST 11:31:07 生产 SSE 收到 `update {"version":28463}`（28462→28463）；随后 `/api/meta` 返回 `outbound_updated_at=2026-12-26 11:31:05`，线上 `MAX(ship_lines.updated_at)` 与发运账本 `dm-95b3bd0a795a63e9fbf5bec5.applied_at` 均为 11:31:05，证明侧栏时间已随自动同步推进并广播。

### 13.5 云端统一配置上线与自然周期验收（2026-12-26 CST）

- **发布**：后端首次发布到 `/opt/work-atlas/releases/20261226-120647`（健康检查 12:07:08）；随后修正配置卡状态徽章（区分「已启用/已停用」与未保存的「待启用/待停用」），12:12:07 再次发布到 `/opt/work-atlas/releases/20261226-121207`（健康检查 12:12:39）。两次均只短暂重启服务，未改动计划任务触发器。
- **线上配置**：12:07:48 由管理员保存 revision 1；停用/恢复演练后 revision 5 为当前值：`enabled=true`、`warehouse=WMWHSE1`、`08:05–20:05 +09:00`、`ship_tracking=3`、`receipt_putaway=5`、`workers=1`。受控演练中，`enabled=false` 时机器 `scheduler run` 退出 0、状态 `disabled` 且未取数/未建批次；恢复后 `check` 显示 `config_source=cloud`、revision 5。配置卡与仓库表的定时标记在线上可见，管理员页显示「所属分公司」列。
- **自然周期（未手工触发）**：计划任务 12:10:00 CST 启动，`launcher.log` 12:11:53 exit code=0；`LastTaskResult=0`、`NumberOfMissedRuns=0`、计划程序下一轮 12:15:15。`scheduler_last.json`：`config_source=cloud`、`config_revision=5`、`generated_at=2026-12-26 13:10:01`、JST 起止 `13:10:01–13:11:53`、`duration_ms=112123`、`status=ok`；实际窗口为发运 3 天 / 收货 5 天、并发 1，证明云端配置无需改本机文件即生效。
- 两查询均 `applied`、`duplicate_apply=false`、`conflicts=[]`：

  | 查询 | 行数 / 稳定分片 | run_id | 落账计数 |
  |---|---:|---|---|
  | 收货上架 | 6,349 / 32 | `dm-a7cbe328bfe174d99c9f61cd` | inserted 7、updated 1,135、frozen_legacy 4,903、frozen_dm 304、skipped_legacy 0、taken_over 0 |
  | 发运跟踪 | 11,945 / 60 | `dm-a1ebc17d7ffc6e23ff2fbca9` | inserted 4、updated 4,986、frozen_legacy 4,742、frozen_dm 2,211、skipped_legacy 2、taken_over 0 |

- 12:05 CST 那轮发生在云端接口上线前，按预期记为一次 `config_unavailable`（旧接口无 `/scheduler-runtime`，HTTP 401），未取数、未建批次；上线后的 12:10 轮次自动恢复，无需手工补建任务或补触发。
- **回退**：保留发布前版本 `/opt/work-atlas/releases/20261226-112843`、发布前旧本机配置备份 `data/backups/dm_scheduler_local_before_cloud_20261226.json`、线上配置审计（保存/停用/恢复共 5 个 revision，无删除接口）。如需回退前端/后端：切回上一 release 并重启 `work-atlas`；如需放弃云端配置来源：停用计划任务、将旧本机配置模板恢复并重新启用任务，且切勿重复触发同一窗口的同步。

## 14. 本机接管与本地员工档案（2026-12-28）

> 日常操作、验收证据与故障处理以 [DM 同步本地接管与日常运维 SOP](../../docs/运维/DM同步本地接管与日常运维SOP_2026-12-28.md) 为准。

- 云端员工档案/API Key 配置方案已回退；当前生产仍是原单机版本。员工档案和 DataDrive API Key 只保存在同步机本地，推荐通过根目录 `切换DM同步员工.bat`（菜单入口 `python -m tools.dm_sync.menu`）维护。
- 档案元数据位于 `%USERPROFILE%\.dsh\datadrive_profiles.json`（设置 `DSH_HOME` 时在该目录下），API Key 保存在本机 `%USERPROFILE%\.dsh\.credentials.yaml` 的独立引用 `MCP_DATADRIVE_TOKEN_<档案ID大写>` 中；凭据与日志不提交 Git，页面/菜单不回显明文。每次取数按当次解析到的档案执行，取数日志按档案脱敏。
- 旧云端只接受全局 `DM_SYNC_TOKEN` 接口时，手工运行和计划任务都要带 `--legacy`：`python -m tools.dm_sync.scheduler check --legacy`、`python -m tools.dm_sync.scheduler run --legacy --config tools/dm_sync/scheduler.json`。菜单里的检查/运行会自动传入该参数；`run_dm_sync.vbs` 也已使用 `--legacy`。
- 本机计划任务使用 `tools/dm_sync/scheduler.json` 指向生产云端配置接口；本机没有节点身份，仍沿用全局令牌兼容路径。执行节点与租约保护代码（`--legacy` 以外的节点注册/租约模式）尚未发布，后续迁移需按 SOP 单独确认。
- 验证：`test_dm_datadrive_profiles.py`、`test_dm_profile_menu.py`、`test_dm_legacy_mode.py`、`test_dm_scheduler.py`、`test_dm_scheduler_lease.py` 通过；2026-12-28 本机 17:21、17:26 两个自然周期已成功。运行日志与本地档案/密钥文件不要提交。
