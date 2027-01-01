# DM 同步机器人（多仓 v2 / 执行节点租约）

从 DataDrive MCP 的 `query_direct` 取 DM 数据，规范化后建批、提交，并用 `--apply` 增量落账。2026-12-31 起云端支持多仓 v2 调度与执行节点租约；**日常操作、切换/换机、故障处理和完整命令以 [DM 同步日常运维 SOP](../../docs/运维/DM同步本地接管与日常运维SOP_2026-12-28.md) 为准**。

日常员工操作使用根目录 **`切换DM同步员工.bat`**；计划任务由 `tools\dm_sync\run_dm_sync.vbs` 隐藏启动。管理员/排障/令牌轮换命令使用 **Windows PowerShell**；不使用浏览器 JavaScript，不手工拼 HTTP/Cookie，不打印令牌或凭据。

## 1. 目录与模块

| 路径 | 作用 |
| --- | --- |
| `queries/<code>/manifest.json`、`query.sql` | 查询契约与只读正式 SQL；`{schema}`、`{window_start}`、`{window_end}` 为白名单占位符 |
| `warehouses.json` | 16 仓种子（`wmswhN`，全部 `ds_id=5`）；线上实际启用仓和滚动天数以云端调度为准 |
| `registry.py`、`normalize.py` | 校验/渲染查询；按 manifest 校验列、规范化数值与大小写别名 |
| `mcp_client.py` | 调 DataDrive `query_direct`，单次最多 5000 行，不做 OFFSET 翻页 |
| `runner.py`、`resilience.py` | 取数 → 规范化 → 稳定分片 → 建批 → 上传 → 提交；重试、熔断与错误分类 |
| `cloud_client.py` | 调云端 `/api/dm-sync/*`；支持全局令牌，以及节点凭据 + 租约令牌 |
| `datadrive_profiles.py`、`menu.py` | 本机员工档案、Key 独立引用与员工切换菜单 |
| `scheduler.py`、`node_identity.py`、`node_lease.py` | 云端 v2 调度、节点注册/心跳/租约、legacy 兼容 |
| `rotate_cloud_token.ps1` | Windows PowerShell 全局令牌轮换脚本（管理员账号交互登录，不打印新令牌） |
| `run_dm_sync.vbs`、`logs/` | 计划任务隐藏启动器与运行日志；`logs/node.json` 为本机节点凭据，不入 Git |
| `logging_util.py` | 日志脱敏（令牌、Authorization 等不落日志） |

云端账本表：`dm_sync_batches`（批次/窗口/摘要/状态）、`dm_sync_chunks`（暂存分片）、`dm_sync_rows`（提交校验后的规范化行）、`dm_sync_state`（每仓每查询最近状态）、`dm_query_catalog`、`dm_ledger_applies`（落账审计）等。

## 2. 密钥与配置

机器人只从环境变量或本地 DSH credentials 文件读取密钥；不提供命令行明文令牌参数，不把令牌写入仓库、日志、文档或聊天。

| 用途 | 引用 | 说明 |
| --- | --- | --- |
| 云端全局同步机器人令牌 | 环境变量/credentials `DM_SYNC_TOKEN` | 放在 `X-DM-Token` 请求头；旧单机模式、新节点首次注册使用。**云端已有注册节点（含停用/离线）时不能再读 runtime/取数/落账** |
| DataDrive 员工 Key（本机） | `MCP_DATADRIVE_TOKEN_<员工ID大写>` | 存于 `%USERPROFILE%\.dsh\.credentials.yaml`；每台机器/Windows 用户独立维护，不复制整份 credentials |
| DataDrive MCP URL | 员工档案或本机配置 | 需内网/零信任可达；不在文档记录真实内网地址 |
| 执行节点凭据 | `tools/dm_sync/logs/node.json` | 首次注册生成，含 `node_id`、`node_token`；只属于本机，不打印、不跨机复制、不提交 |

读取优先级：显式函数参数 → 环境变量 → `%USERPROFILE%\.dsh\.credentials.yaml`（设置 `DSH_HOME` 时取该目录）；文件每行一个 `引用名: 值`。`MCP_DATADRIVE_TOKEN` 是旧默认引用，员工模式使用带员工 ID 的独立引用。

### 2.1 `DM_SYNC_TOKEN` 的来源与生命周期

- **来源**：仅由云端管理员轮换接口（`action.scan` 权限、已改密账号）生成，使用 `secrets.token_urlsafe(32)`；明文只在轮换响应返回**一次**。后端启动/迁移不会自动生成。
- **保存**：云端只在 `meta` 保存 SHA-256 摘要 `dm_sync_token_hash`、创建时间和最近成功使用时间；状态接口不返回明文或摘要。客户端从环境变量或 credentials 读取。
- **更新**：没有自动过期或定时轮换，**只有管理员执行轮换才更新**。轮换后旧令牌立即失效，所有 legacy 任务和在途周期会 401；轮换前先停用所有 legacy 机器并等在途结束。已注册节点使用自己的节点凭据，**不受全局令牌轮换影响、无需重启**；但新节点首次注册必须用当前有效的新令牌。`last_used_at` 只记录最近成功使用，不会更换令牌。
- **获取/配置**：管理员在本机执行以下脚本；脚本登录后轮换并注销临时会话，把新令牌写入**当前用户**环境变量，不打印明文。令牌丢失无法找回，只能重新轮换一次。多台机器不要各自轮换（会互相使旧令牌失效），应在一台轮换后通过安全方式把同一新值设置到其他机器的用户环境变量。

```powershell
Set-Location 'D:\newapp\projects\work-atlas'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\tools\dm_sync\rotate_cloud_token.ps1'
# 已打开的终端重新加载当前用户环境变量
$env:DM_SYNC_TOKEN = [Environment]::GetEnvironmentVariable('DM_SYNC_TOKEN', 'User')
```

- 云端地址按 `-CloudUrl` → `DM_CLOUD_BASE_URL` → `tools\dm_sync\scheduler.json` 的 `cloud_base_url` 获取；都没有时加 `-CloudUrl 'https://<云端地址>'`。脚本不提供 `-Scope` 参数；密码输入不回显、不进历史。
- 若提示“云端令牌已轮换，但本机环境变量保存失败”：旧令牌已立即失效、新令牌未保存；修复当前用户环境变量写入权限后重新运行脚本再轮换一次。
- 其他配置：`DM_CLOUD_BASE_URL` 优先于 `scheduler.json` 的 `cloud_base_url`（默认本机 `http://127.0.0.1:8787`，见 `config.py`）；`DSH_HOME` 定位 `.credentials.yaml`；日志默认 `tools/dm_sync/logs/dm_sync.log`，可用 `--log-file` 覆盖。

## 3. 运行命令

### 3.1 管理员/排障 PowerShell 命令

日常员工操作双击 `切换DM同步员工.bat` 即可；计划任务每 5 分钟由 `run_dm_sync.vbs` 自动启动，不需要手工运行下面的命令。下面用于只读检查、排障、手工完整同步和令牌轮换。

```powershell
$Root = 'D:\newapp\projects\work-atlas'
$Py   = 'F:\APP\dev_env\anaconda3\python.exe'
Set-Location $Root
$env:DM_SYNC_TOKEN = [Environment]::GetEnvironmentVariable('DM_SYNC_TOKEN', 'User')

# 只读检查（不注册、不取数；本机有 node.json 时用节点凭据）
& $Py -m tools.dm_sync.scheduler check --config 'tools\dm_sync\scheduler.json'

# 手工完整同步（会写账；先确认任务不在 Running；节点模式不要加 --legacy）
& $Py -m tools.dm_sync.scheduler run --config 'tools\dm_sync\scheduler.json'

# 员工只读自检（DataDrive 近 30 分钟；不上传、不写账本、不经过云端配置/租约）
& $Py -m tools.dm_sync datadrive test <员工ID>

# 查看计划任务状态与最近结果
Get-ScheduledTask -TaskName 'WMS-DM-Sync-WMWHSE1' | Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName 'WMS-DM-Sync-WMWHSE1' | Select-Object LastRunTime, LastTaskResult, NextRunTime
```

- `scheduler run` 默认**节点模式**；`--legacy` 仅用于云端尚无任何注册节点的单机兼容。首次不带 `--legacy` 的 `run` 即注册节点（即使时段外/调度停用也会注册），之后全局令牌不能再取数/落账。
- 当前代码中 `run_dm_sync.vbs` 第 28 行和菜单 `[2]`/`[3]` 仍带 `--legacy`，节点注册后完整同步会 403；菜单 `[4]` 只读自检仍可用。切节点模式前必须去掉 VBS 的 ` --legacy`。
- 当前线上仍为 legacy（10:22 快照：节点 0、租约 0；本机任务 Disabled、09:51 全局令牌 401）。先看 SOP §0 与 §3，不要直接启用本机任务试跑。

### 3.2 开发/底层 CLI（手工取数、校验）

```powershell
$env:PYTHONIOENCODING = 'utf-8'; $env:PYTHONUTF8 = '1'
python -m tools.dm_sync list
python -m tools.dm_sync validate
python -m tools.dm_sync dry-run --query ship_tracking --warehouse WMWHSE1
python -m tools.dm_sync run --query ship_tracking --warehouse WMWHSE1 --apply
python -m tools.dm_sync status
```

- `validate`：不联网、不写库；校验 manifest、只读 SQL、占位符和 16 仓渲染。`dry-run`：只读 DataDrive，打印行数/分片/规范化摘要/候选键重复，**不调用云端、不写表**；`--start` 含、`--end` 不含，默认窗口仅为 CLI 默认值，生产定时窗口以云端配置为准。
- `run`：先写 `dm_sync_*` 暂存台账，`--apply` 再调用云端落账接口；不加 `--apply` 不写正式行。`--apply` 与 `dry-run` 互斥。当前有注册节点时，底层 `run` 使用的全局令牌会被拒绝。
- 底层命令默认值/历史窗口口径不代表当前调度；生产频率、时段、滚动天数（10:22 快照：发运 3 天、收货 5 天）只在云端「组织与仓库 → DM 定时同步」维护。

## 4. 查询与数据口径

- **仓库**：`warehouses.json` 为 16 仓种子（广州、辽宁、江苏、武汉、湖南、陕西、贵州、云南、河北、山东、新疆、浙江、重庆、河南、四川、兰州；无 5）；线上启用仓与分公司归属在云端 `wh_branch` / `wh_warehouse` 维护。
- **`ship_tracking`（发运/出库跟踪，39 列）**：正式键 `(wms单号, wms单行号)`；按 `o.ENTRYDT` 半开窗口取数。SQL 保留未完成任务状态，同一 WMS 单行存在多个 `TASK_STATUS` 时按最大状态聚合成一行，优先级 **9 > 3 > 0**；分片合并 `slice_dedupe=reject`，任何重复键直接拒绝整批。不要再改回仅 `status=9` 单条件或删除去重保护。状态显示（2027-01-01）：单头为 `关闭/作废/外部取消/内部取消` 且明细仍处于未作业状态时显示单头状态；否则显示明细最大状态，详见 docs/m0/M0_字段映射_发运39列.md 第 4 节第 8 条。历史行用 `python -m tools.dm_sync.backfill_ship_status` 生成映射/回填（先 dry-run，再备份 apply，写 `ship.backfill_status` 审计）。
- **`receipt_putaway`（收货上架跟踪，28 列）**：25 列原口径 + 外部单号 + 推荐库位所属库区编码/名称；候选/业务键 `(收货单号, 批次号, 备件编码, lpn, 收货日期)`；按收货时间 `A.date1` **或**上架时间 `C.date3` 落在半开窗口内取数。SQL 以收货单+批次+备件+LPN+收货时间 `ROW_NUMBER()` 去重，避免 LOTATTRIBUTE→PIR 一对多扇出；上架量不超过收货量；分片合并 `slice_dedupe=last`（按时间片顺序后者覆盖）。
- **稳定分片**：`query_direct` 单次最多 5000 行且不报错。现行实现先整窗试查，满 5000 行则切成 1 天片并对满页片递归二分（最短 1 秒）；1 秒片仍满页抛错，拒绝静默截断。不要退回旧 OFFSET 分页（活跃数据会漂移产生重复导致 apply 409）。
- **SQL 安全/规范**：模板不得写死 schema；`validate` 拒绝注释/分号多语句/写入关键字/硬编码 schema/`ROWNUM`/`FETCH FIRST` 截断/未知占位符。数值列按十进制规范化，非法值失败；其余文本保留原显示值（不随意裁剪 LPN 空格）。

## 5. 云端接口与鉴权

| 接口 | 作用 |
| --- | --- |
| `POST /api/dm-sync/batches`、`.../<run_id>/chunks`、`.../finalize`、`.../apply`、`/api/dm-sync/failures` | 建 staging 批、上传分片、提交校验、增量落账、失败上报 |
| `GET /api/dm-sync/catalog`、`/state`、`/batches`、`/batches/<run_id>` | 只读查询目录、状态与批次（后台登录会话 + `action.scan`，或机器鉴权） |
| `GET /api/dm-sync/token`、`POST /api/dm-sync/token/rotate` | 全局令牌状态/轮换；**仅后台登录会话 + `action.scan`**，机器人令牌不能管理自身 |
| `POST /api/dm-sync/nodes/enroll` | 新节点首次注册，使用有效全局令牌；已有节点时可注册新节点，但全局令牌不能读 runtime/取数/落账 |
| `/api/dm-sync/scheduler/lease`、`.../lease/release`、`.../nodes/report`、`/api/dm-sync/scheduler-runtime` | 节点凭据 + 租约令牌；runtime 优先节点凭据，仅无节点时接受全局令牌 |

- 后台管理员接口需已登录且具备 `action.scan`；`action.users.manage` 等权限沿用现有权限体系。令牌、节点密钥、员工 Key 不写日志/审计详情。
- 详细请求字段见 `backend/dm_sync/ledger.py` 与 `api/dm_sync_mixin.py`；管理页面入口：调度配置在「组织与仓库 → DM 定时同步」，执行节点/租约在「数据源 → DM 自动同步执行节点」（仅管理员）。

## 6. 一致性与失败处理

- **提交原子性**：`finalize` 在单个 SQLite 事务中校验分片齐全/摘要/行数，写入 `dm_sync_rows` 并置 `committed`；中途失败整体回滚为 `failed`。同 `run_id` 同数据同窗口幂等；`--run-id-salt` 仅用于旧批已失败且复核后需另起新批时。
- **增量落账 `--apply`**：仅接受 `committed` 批次，并校验摘要/行数、仓库已启用且绑定分公司、已完成 `mode='online'` 切换、窗口/批次顺序不倒退；账本写入与 `dm_ledger_applies` 审计同事务。同 `run_id` 重复返回首次结果、不重复写；冲突整批回滚。取数/提交成功但落账失败时批次保持 `committed`，修复后同窗口重跑可复用批次；坏数据批次需修取数后新窗口重跑，不能靠重放修复。
- **所有权/终态**：增量 `takeover_legacy=False`，只更新/冻结已有 DM 行并插入新 DM 行；legacy 行只读并计入 `skipped_legacy`，不要重新打开接管。发运/收货达到明确终态后冻结；ERP 未成功、部分上架、空/失败不算完成（终态矩阵以 `backend/dm_ledger.py` 及测试为准）。
- **数据范围**：仓库分公司权限由 `wh_branch` / `wh_warehouse` / `users.branch_id` + `warehouses.scope_clause` 统一控制；总部（`action.users.manage`）不限，普通账号仅所属分公司启用仓，未绑定默认拒绝。列表、详情、导出、看板、聚合共用同一范围。
- **重试**：瞬时错误（连接失败/超时、HTTP 429/5xx、DataDrive 繁忙/超时/死锁）`attempts=3`、1s 起倍增、上限 8s；致命错误（鉴权失败、SQL 语法/对象不存在、参数校验）不重试。DataDrive 与云端各自熔断：连续 3 次瞬时失败暂停 60s 后探测。调度同仓查询失败按 5→10→20→40→60 分钟退避。
- **日志**：经 `logging_util` 脱敏；不要绕过它直接打印请求头/令牌。运行日志、`logs/node.json`、员工档案/Key 均不提交 Git。

## 7. 当前快照与历史

- **2026-12-31 11:42 线上快照（调度配置为 10:22 读取）**：生效版本 `20261231-110733`（回退候选 `20261231-104715`）；调度 `version=2`、`config_revision=23`、`enabled=true`、`+08:00`；`WMWHSE1` 时段 `08:05–20:55`，发运每 5 分钟/3 天、收货每 20 分钟（偏移 1 tick）/5 天，`workers=2`、`phase_count=8`、`executor.mode=auto`。10:22 检查时节点 0、租约 0，仍由另一台 legacy 机器使用全局令牌。**线上尚未切换到节点模式。**水位只在本机 `tools/dm_sync/scheduler.json` 启用，不改变云端调度配置；本机完整证据与未决项见 [发布记录 §5、§7–§8](../../docs/16仓取数方案_2026-12-29/21_归档多仓_冷归档作废重导_增量水位与发布记录_2026-12-31.md)。
- **阶段记录**：M1 取数/规范化（12-24）→ M2 统一账本/终态/权限（12-25）→ M3/M4 广州试点与线上切换、M4.1 增量落账（12-26）→ 本机员工档案（12-28）→ 多仓 v2 与执行节点租约（12-31）。各阶段详细实测/发布记录见 Git 历史、`docs/m1/`、`docs/m4/` 及 [SOP](../../docs/运维/DM同步本地接管与日常运维SOP_2026-12-28.md)。
- **验证口径**：新增/修改后至少运行对应 `python tools/tests/test_dm_*.py` 定向脚本（如 `test_dm_scheduler.py`、`test_dm_scheduler_lease.py`、`test_dm_remote_scheduler.py`、`test_dm_profile_menu.py`、`test_dm_incremental.py`、`test_dm_ledger_m2.py` 等）；不把历史快照中的行数/发布版本当作当前状态。

## 8. 增量水位（P1-4，本机可选，2026-12-31 启用）

- **适用范围**：`ship_tracking` / `receipt_putaway` 记录成功水位；`unreceived_balance` / `box_status` / `box_unshipped` 是整窗快照，每轮整窗取数并标记 `not_applicable`，不记水位。
- **配置**：`watermark` 是 `scheduler.json` 的可选启动配置块，缺省禁用且不进入云端规范化结果；`config_source=cloud` 时本机显式值优先，便于紧急关闭或调参。本机启用值 `enabled=true`、`overlap_seconds=1800`、`full_reconcile_minutes=30`、`full_replay=false`；`scheduler.json` 已纳入 Git，因此启动配置随仓库可追溯，`watermark_state.json` 等运行态不提交。查看当前是否生效用 `python -m tools.dm_sync.scheduler check`（只读，不改状态）；手工强制重放用 `python -m tools.dm_sync.scheduler run --full`（忽略水位整窗重放一次并刷新水位，下一轮恢复按配置增量；会取数并按节点/租约协议落账，生产任务运行时不要并发执行）。
- **判定规则**：水位按 `(query_code, warehouse_code, schema, ds_id, window_days, schedule_utc_offset)` 指纹隔离，关键配置/窗口/仓库变化自动整窗。首次无状态或到期全量核对走整窗 `full_reconcile`；两次整账之间增量窗口向前推进并带 overlap 回看，且受查询 `max_window_days` 上限约束；`full_replay` 强制整窗重放但状态文件未到期的整账节奏不丢。
- **推进条件**：只有该查询本轮所有 `results[*].status == "applied"` 才推进水位；`failed`/`committed`/`pending`/`ok` 都不推进。落账成功但水位写失败不回滚已落账数据、不推进，下轮按旧水位安全重放；状态文件原子写并加锁，损坏时降级为安全整窗；`run_id` 幂等防重复落账。
- **2026-12-31 生产本机实测**：11:05 `ship_tracking` `full/first_run`；11:10 `receipt_putaway` `full/first_run` 加三张快照；11:20 `ship_tracking` 首个 `incremental/incremental`（窗口 `10:35..11:20`，`rows=1020`，`advanced=true`，`run_id=dm-2934736d36202a94a72b1224`）；11:35 `ship_tracking` `full/scheduled_full_reconcile`（窗口 `11-28 11:35..12-31 11:35`，`rows=11691`，`advanced=true`，`run_id=dm-b1fe9dd360bb35f8b9807b23`）；11:40 `receipt_putaway` `full/scheduled_full_reconcile`（窗口 `11-26 11:40..12-31 11:40`，`rows=6025`，`advanced=true`，`run_id=dm-9a095742d59002a17de3c424`）加三张快照。最终 `tools/dm_sync/logs/watermark_state.json`：`ship_tracking=1798688100`、`receipt_putaway=1798688400`。
- **已知限制**：云端当前发运 15 分钟、收货 30 分钟，而整账周期 `full_reconcile_minutes=30`；所以发运呈「增量 → 到期整账」交替，收货每轮都到整账周期、生产自然轮次尚未跑过 `receipt_putaway` 纯增量（仅单测覆盖）。是否调整整账周期或收货间隔待决定；不要为了验证而擅自改云端配置。定向回归：`tools/tests/test_dm_watermark.py`、`test_dm_scheduler.py`、`test_dm_remote_scheduler.py`、`test_dm_scheduler_lease.py`、`test_dm_profile_menu.py` 等 93 + 7 项通过。
