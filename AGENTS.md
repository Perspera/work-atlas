# work-atlas 仓库协作说明

本仓库是 `D:\projects` 下唯一业务源码仓库。开始工作前同时阅读：

1. 上级工作区 [AGENTS.md](../AGENTS.md)：安全红线、工作区地图、提交/发布边界。
2. 上级 [DSH-HANDOFF.md](../DSH-HANDOFF.md)：从历史 DSH 会话提炼的业务口径、架构、踩坑、未决项。**按任务只读相关章节，不要一次通读全文。**
3. 本仓库 [README.md](README.md)：环境、配置、接口、部署的权威说明；很长且可能有未提交修改，按目录/关键词定位。

这些文档是 2026-12-26 的快照，不是当前状态。代码、数据库、git、运行日志与最新用户指示优先。若你的 harness 没有自动加载上级目录的说明，仍应主动读取上述两份上级文档。

## 1. 仓库速览

| 层 | 位置与职责 |
| --- | --- |
| 入口/组装 | 根 `server.py`，`backend/server.py`；启动逻辑会加载/迁移数据库、组装 API mixin、提供静态前端 |
| HTTP API | `api/*_mixin.py`：`routes.py` 总路由，`core_mixin.py`、`wms_mixin.py`、`admin_mixin.py`、`archive_mixin.py`、`export_mixin.py`、`data_mixin.py`、`dashboard_mixin.py`、`battery_mixin.py`、`labor_mixin.py`、`alerts_mixin.py`、`metrics_mixin.py`、`plan_mixin.py`、`dm_sync_mixin.py`、`warehouse_mixin.py` 等按域拆分 |
| 域逻辑 | `backend/domain/`（经营/看板指标、公共指标口径等），`backend/planning/`（分仓调拨计划，最独立最复杂），`backend/wms/`、`backend/collect/`、`backend/archives/`、`backend/dm_sync/`、`backend/core/`（缓存、数据库、仓库、存储等） |
| 前端 | `frontend/src/`：`App.tsx`、`app/pages.ts`、`app/shell.tsx`，`pages/` 页面，`features/` 可复用交互/图表，`lib/` hooks/工具，`styles/app.css` |
| 静态产物 | `dist/` 与 `frontend/dist`（按构建配置而定）由构建产生，别手改产物冒充源码修改 |
| 工具与测试 | `tools/` 下有 WMS 下载器、导入/导出脚本；`tools/tests/` 为 Python 测试，命名与功能对应。WMS 下载器主代码与配置在 `tools/wms_download/`（以当前目录为准） |
| 部署/种子 | `deploy/deploy.ps1`、`seeds/`、根目录发布脚本/启动批处理；生产说明见 README |

数据与运行态：`data/dashboard.db` 是 SQLite 业务库；`data/` 还可能有上传、备份、导出；`config.json` 是本机配置（可能含本机路径/环境信息）；`downloads/`、日志、`.venv`、`frontend/node_modules`、`.tmp`、`.scratch`、`dm_*` 验证副本不是源码。`requirements.txt` 为基础依赖，`requirements-ml.txt` 为可选 ML。12-26 观测 `backend/archives/outbound_ship.py`、`backend/core/warehouses.py`、`backend/dm_incremental.py`、`backend/dm_ledger.py`、`api/dm_sync_mixin.py`、`api/warehouse_mixin.py` 为新增未跟踪文件，见 §6。

## 2. 不可违背的红线

- 不打印、不复制凭据值到聊天/文档/提交。`tools/wms_download/secrets.local`、`~/.claude/settings.json`、DSH 凭据仓库、部署配置可能含密钥；`wms.config.json` 至少含本机路径/任务，常是脏改。不要把 `data/`、日志、备份、下载件、`secrets.local`、scratch、`dm_*` 测试残留加入提交。
- **不要 `git reset --hard`/`git clean`/全量 `git stash`/`git checkout -- .`**。分支 `feat/planning-module` 长期有大量未提交工作；先看 status/diff，保留别人的改动，只改任务相关文件。
- 不部署、不推送、不提交、不重启生产、不写生产库，除非用户明确要求对应操作。历史记录出现部署命令不等于授权你执行。部署前读 `deploy/deploy.ps1` 当前版本并单独确认；`推送≠发布`。
- 不用真实 `data/dashboard.db` 做破坏性测试，不跑会写真实库的 smoke 脚本。先备份/只读快照到隔离副本，不覆盖业务数据。

## 3. 运行与验证

- 本机默认访问 `http://127.0.0.1:8787`。启动首选仓库根 `启动看板.bat`；具体 Python/venv 见批处理和 README。注意 Windows Low IL：从 `D:\projects` 子树内 venv 启动可能 TEMP 不可写；WMS 计划任务安装可能因权限失败。先诊断环境，不改业务逻辑迁就环境。
- **Python 后端无热加载**：改 Python 后重启你启动的本地服务。不要随意杀不是你的进程；改前确认端口 8787 上跑的是哪个实例/代码版本。
- 前端：`cd frontend`；`npm run dev` 是 Vite 开发服务器；`npm run build` 实际执行 `node scripts/build.mjs`（处理 Windows esbuild 临时目录问题）。正式本地看板需要构建后的产物并硬刷新，**不要假设 `dev` 与 DSH/后端服务在同一端口**；不确定看 `scripts/build.mjs`、Vite 配置、README。不要绕过脚本直接调 esbuild。
- 测试：在配置好的 Python 环境从仓库根运行定向脚本，例如 `python tools/tests/test_planning.py -q`、`test_exporting.py`、`test_permission_nav.py`、`tools/tests/test_metrics_bo_dealers.py`、`test_dm_*.py` 等。具体解释器看 `.venv`/README/启动脚本；`run_all.py` 可为基线参考，但长期有既有失败，详见 §5。
- 数据库验证用只读 `sqlite3` 连接或 backup 快照副本；不在生产/真实库跑迁移试验。前端验证尽量用真实数据快照离线样张/截图、控制台和接口检查；只 `tsc` 通过不代表布局对。
- 临时文件放 `.scratch`/`.tmp`/独立临时目录并清理；不要污染仓库根或覆盖用户文件。报告实际验证命令与结果，不把未跑过说成通过。

## 4. 各域入口与不可踩的口径

完整口径、实现细节、历史踩坑和数据流见 [DSH-HANDOFF.md](../DSH-HANDOFF.md) §3。本节只是定位索引：

| 任务关键词 | 先看位置 | 最容易犯的错 |
| --- | --- | --- |
| 总览/看板/模板/网格/外观 | `frontend/src/features` 看板/图表相关，后端 widget/布局迁移与注册；搜 `WidgetGrid`、`PAGE_TEMPLATES`、`layout_json` | 另造一套编辑器；改私有布局/覆盖权限；忽略后端白名单。看板只展示，编辑在总台 |
| 订单/订单组/波次/待组波/ETA | `backend/domain/metrics.py`、`api`、总览与订单页/待组波明细组件 | 订单组覆盖改原始行；完成率>100/待出库为负；待组波擅自排除终态；ETA 用跨天总时长错算均速 |
| 预警 | 预警/线路配置、`alerts_mixin.py` 等 | 退回旧“下班−提前分钟”；把绝对 HH:MM 模板弄错；缓发排除口径与明细混淆 |
| 指标监控/本地拦截/BO | `backend/domain/metrics.py`、`metrics_mixin.py`、指标/拦截页、图表组件 | 自行推断 SQL 口径；混用成熟/全部提交字段；行/金额/未拦截占比不同总体；修改目标线 markLine；写死某日数值 |
| 负责人映射 | 指标/订单页 `DealerMapPanel`、metrics repo/cache | 保存后不回显；范围筛选不失效；把空负责人漏掉；权限未配 |
| 人工作业量/人效 | `labor_mixin.py`、`backend/core/cache.py`、labor 汇总/明细组件 | 把“拣货组行数”当拣货动作数；跨组比较；缓存键漏数据版本/名单；拿历史无人员数据判 bug |
| 大屏 | 大屏配置/播放页、`screen_config.py`、`dashboard_mixin.py`、screen widgets | 汇总忘记传每页 period/offset；时长/刷新越界不校验；自动播放声音假设无用户手势可用；高度留白只改组件不改容器 |
| 动力电池 | `battery_mixin.py`、电池统计页/导出 | 当月不折整月；预测泄漏未来月；回测/预测颜色线型混乱；权重方向反；小数/取整不一致 |
| 分仓调拨计划 | `backend/planning/*`、`api/plan_mixin.py`、`frontend/src/pages/plan/*`、`design/plan-redesign/` | 把 J+M、M 取旧码六月加权 J、N 含 12 月等 12-18 口径改回；动标准库存/安全库存公式不先对账；擅自统一不做调拨清单；发布快照/状态机/权限错；导出列与代码不同步 |
| WMS 自动下载/数据源 | `tools/wms_download/`、`wms_manage.py`/安装脚本、PMS 采集 | 改错 wms.config（本机配置不应提交）；文件按下载日而非查询订单日命名；占用算任务失败；换机带 profile/secrets 入 git；SSO 超时当永久失败 |
| 权限/用户组/导航 | `admin_mixin.py`、权限注册/迁移、`app/pages.ts`、shell | 忘记拒绝优先；迁移覆盖私有配置；新增权限不登记启动补授；前端隐藏了按钮但后端没鉴权 |
| 图表数值标签/表格/UI | `frontend/src/features` 图表组件、`styles/app.css` | 重新引入已否决的白底/合并值标签；跨柱占位；改 CSS 用 PowerShell 重定向破坏编码；只改源文件不构建 |
| DM 增量/仓库/12-26 近期工作 | `backend/dm_sync/`、`backend/dm_incremental.py`、`backend/dm_ledger.py`、`api/dm_sync_mixin.py`、`api/warehouse_mixin.py`、`backend/core/warehouses.py`、`backend/archives/outbound_ship.py`、DM 测试 | 当成本地临时试验删除；把未提交功能当已上线；忽略时间边界/幂等/远端调度与账本一致性。先读 §6 |

通用偏好：中文业务文案沿用现有叫法；布局先自解释，少加辅助标签/副标题；表格列宽按实测内容分配，金额/比率按已有格式化；图表标签规则是多次用户反馈收敛的结果，不要重新发挥；大改或改业务口径先给方案/真实数据样张并确认；改动前后对账，如实说明未完成与未验证。

## 5. 回归测试基线（别被旧失败带偏）

`tools/tests/run_all.py` 历史长期存在 4–5 个环境相关失败，例如：`test_overview_widgets` 依赖真实库/迁移标志、`test_part_master` 的 SKU 随数据漂移、`test_wms_install` 在本机权限/脏配置下失败、`test_inbound`/`test_labor_detail` 日期漂移等；到 12-26 还新增了 DM、仓库、出库归档等测试。**具体失败列表是历史的，重新跑才知道当前基线。** 正确做法：改动前跑同组测试记录失败，改后比较，新增失败必须修；不要靠删断言、写死日期或改真实库让旧失败消失。新建测试用临时 SQLite/隔离数据，断言业务关系与边界，而不是依赖某天的真实数据或外网。

## 6. 12-26 最新上下文（DM / 仓库 / 发布）

> 观测截止 2026-12-26 14:54（北京时间），来源为当天 DM 会话收尾答复与 `tools/dm_sync/README.md` §11–13；不是实时状态。先看当前 release/健康检查、`tools/dm_sync/logs/scheduler_last.json`、日志、`git status` 和代码再下结论。

### 6.1 已落地并在生产运行

- **DM 数据链路已替代旧 WMS 自动下载成为广州试点仓的正式增量来源**：M1 取数台账 → M2 统一账本/键/终态 → M3 仓库分公司权限与页面切换 → M4 广州试点与线上切换 → M4.1 增量落账；旧三个 WMS 任务保持 Disabled，新 Windows 计划任务 `WMS-DM-Sync-WMWHSE1` 每 5 分钟运行（隐藏 VBS 启 `tools/dm_sync/scheduler.py`，`IgnoreNew` + Python 锁）。`DSH_TestWMS3` 未动。
- **最后会话观察**：最终发布 `/opt/work-atlas/releases/20261226-144010`，active 且健康正常，回退 `20261226-142648`；部署后连续三个窗口周期 `status=ok`，收货/发运均 applied（14:50–14:54 为收货 6,426 行、发运 12,332 行）。定时任务继续运行，行数/版本会变。
- **本地工作树脏不代表未上线**：观测 HEAD 仍是 `cfac817`（12-18），大量 DM/仓库改动未提交或未跟踪，而当天已多次从本地工作树部署。判断是否上线看 release/健康/行为，不要看 commit 就断言；也不要覆盖既有未提交改动。

### 6.2 入口、规则与别踩的坑

- 入口：`tools/dm_sync/queries/{ship_tracking,receipt_putaway}`（manifest+SQL）、`registry.py`、`normalize.py`、`mcp_client.py`、`runner.py`、`cloud_client.py`、`resilience.py`、`scheduler.py`、`run_dm_sync.vbs`；云端 `backend/dm_incremental.py`、`backend/dm_ledger.py`、`backend/dm_sync/{ledger,scheduler_config,timewindow,token}.py`、`backend/core/{db,warehouses}.py`、`api/{dm_sync_mixin,warehouse_mixin}.py`、`backend/archives/outbound_ship.py`。详细说明优先看 `tools/dm_sync/README.md` §12–13 与 `docs/m4/`。
- **增量落账**：`run --apply` 先建云端批次并 `committed`，再调机器接口 `POST /api/dm-sync/batches/<run_id>/apply`；只接受 committed 且校验摘要/行数、仓库已启用并绑定分公司、切换完成、窗口/批次顺序不倒退的批次。同一 `run_id` 幂等（重复返回首次结果 `duplicate=True`），账本写入+审计同事务，冲突整批回滚。失败批次保留 committed 供审计；暂时故障可同窗口重放；坏数据批次不能靠重放修复，要修取数后新窗口重跑。不带 `--apply` 不改正式行。
- **所有权/终态**：M4.1 增量 `takeover_legacy=False`，只更新/冻结已有 DM 行并插入新 DM 行；legacy（含未终态）只读并计入 `skipped_legacy`，不要重新打开接管。发运/收货达到明确终态后冻结；ERP 未成功、部分上架、空/失败不算完成。终态矩阵以 `backend/dm_ledger.py` 及测试为准。
- **发运 SQL 最终口径（12-26 两次修正）**：原只取 `TASK_STATUS=9` 会让账本中非 9 行永不更新（曾 408 条停“外部创建”）；后保留全部未完成任务且同单行有多状态优先 9；最终按最大状态聚合成一行、优先级 **9 > 3 > 0**，保留重复拒绝。不要改回 `status=9` 单条件，也不要为绕冲突删去重保护。按订单日期 `o.ENTRYDT` 半开窗口取数，发运 39 列、收货 25 列。
- **稳定分片**：DataDrive 单次上限 5,000 行，旧 OFFSET 在活跃数据上漂移产生重复导致 apply 409；现为整窗探测+时间递归二分（`STABLE_FETCH_SLICE_SECONDS=86400`，slice_dedupe 发运 reject/收货 last）。不要退回简单 OFFSET。
- **权限范围**：`wh_branch`/`wh_warehouse`/`users.branch_id` + `warehouses.scope_clause`；总部（`action.users.manage`）不限，普通账号仅所属分公司启用仓，未绑定默认拒绝。列表/详情/导出/看板/聚合同一口径，别只做前端隐藏。页面「组织与仓库」维护归属、启停、定时配置与台账。

### 6.3 定时配置、时区与“出库数据更新”

- **业务配置云端托管**：本机 `scheduler.json` 只留 `config_source="cloud"` 等启动配置；每 5 分钟触发时从云端 `GET /api/dm-sync/scheduler-runtime` 取配置，不缓存旧值。管理员页面「组织与仓库 → DM 定时同步」保存（revision 乐观锁+审计）；被配置引用的仓不能停用/删除。云端不可用/未配置时该轮 `config_unavailable`，不取数不建批，下轮恢复；紧急可停总开关或 Disable 计划任务，别碰旧 WMS 任务。
- **最终线上值（会话收尾）**：时区已按用户要求恢复为北京时间 `+08:00`；运行时段 08:05–20:05，每 5 分钟，仓 `WMWHSE1`，并发 1，滚动天数 `ship_tracking=3`、`receipt_putaway=5`。README §13.1–13.5 是当天较早快照（其中还写 JST）；现在以云端配置/页面/运行态为准。
- **时区坑**：时段判定、取数窗口、`runner.now`、批次截止、状态时间统一用 `schedule_utc_offset` 时区，`machine_now` 仅诊断。曾误用本机 CST 生成窗口，早于已落账 JST 截止而被 409 拒绝；不要混用本机时间。滚动天数不是增量水位。
- **运行态**：`tools/dm_sync/logs/{scheduler.log,launcher.log,scheduler_last.json,scheduler.lock}`（gitignore）；`python -m tools.dm_sync.scheduler check` 只读。成功看 `status=ok`、退出码/LastTaskResult 0、批次 applied、对账无冲突，不以计划程序的 LastRunTime 秒级显示为准。
- **侧栏时间**：`/api/meta.outbound_updated_at` 优先 `MAX(ship_lines.updated_at)`（DM 发运落账实际更新时间），无可见数据再回退归档；受仓库范围限制。apply 首次成功递增 `data_version` 并 SSE 广播，前端另有 30 秒轮询兜底；重复 apply 不广播。12-26 晚间本地未部署的 P0 起同时写 meta `ship_applied_at` / `ship_applied_at:<仓>` 并与 `MAX(updated_at)` 取较大值（只写变化行后无变化窗口不再刷新 `updated_at`）。

### 6.4 验证、未决与文档优先级

- 定向测试：`test_dm_ledger_m2.py`、`test_dm_incremental.py`、`test_dm_incremental_flow.py`、`test_dm_stable_fetch.py`、`test_dm_sync_core.py`、`test_dm_sync_flow.py`、`test_dm_scheduler.py`、`test_dm_remote_scheduler.py`、`test_dm_timezone.py`、`test_m3_*`、`test_m4_*`、`test_sidebar_outbound_updated_at.py` 等。会话最终答复称 DM 同步相关 104 项回归全过，WMS 范围/身份/侧栏/用户权限也过；README §11.6 记录 12-25 `run_all.py` 仍有 6 项既有失败，不能称全量通过。真实取数随源库变化，历史行数/分片数是快照。
- `tools/dm_sync/README.md` 的 §1、§3、§11.7 有旧阶段说明，§9 开头也明确以 §12–13 为准；别把“仅台账/未接权限/未上线”旧描述当现状。最新代码与运行态优先于任何时间点文档。
- 页面慢/数据库性能：12-26 傍晚已出根因报告并在**工作树**实现 P0（会话续期节流、apply 只写变化行、落账即删 `dm_sync_rows`、meta 缓存/索引、`wal_autocheckpoint=0` + `wal_keeper_loop` 线程、backlog/nginx 模板、慢请求/落账耗时日志），详见 `docs/性能/页面变慢根因与16仓性能方案_2026-12-26.md` §7。2026-12-26 19:19 左右已部署（`deploy.ps1` + nginx 重载，健康检查通过，未提交 git），完整周期表现待核对；P1/P2（按仓拆版本缓存、SSE 定向失效、页面批量接口、暂存独立文件、增量水位、PostgreSQL 16+/只读副本）均未实施，不要写成已落地。注意 `wal_autocheckpoint=0` 后 WAL 收敛依赖 `backend/server.py` 的 `wal_keeper_loop`，新启动入口不能绕过它。
- 凭据只写引用名与位置，不写值：DataDrive `MCP_DATADRIVE_TOKEN`、云端机器人 `DM_SYNC_TOKEN`，来源为环境或用户 DSH credentials；日志会脱敏。为 Claude Code 配的 `.mcp.json`/用户设置属于代理工具配置，不是生产同步依赖，不提交。

## 7. 提交与发布（再强调）

- 只有用户明确要求才 git add/commit/push/deploy。按功能拆提交，`type(scope): 中文描述` + 说明口径/根因/验证的正文。先看 `git diff --cached`/`git diff`，排除 `data/`、`downloads/`、日志、`secrets.local`、测试残留、本机 `wms.config.json` 脏改、`.scratch` 等。不要把整个工作树一把 `git add -A`。
- 部署脚本会构建、打包、原子切链、重启和健康检查，历史保留约 5 个版本供回滚。生产配置/种子/依赖/迁移顺序要看 README 和脚本当前内容；发布前确认工作树改动范围与要发布的提交/文件一致。不要误操作 18080 旧应用。生产入口/主机信息不写入仓库文档或聊天。
- 完成定义：改动已实现且经合适测试/界面验证；明确哪些没做/没上线/需用户决策。若创建了临时笔记、导出、脚本，完成后清理，只保留长期文档和必要改动。

## 8. 2026-12-31 补充（结算归档多仓、冷归档、入库看板与增量水位）

> 观测截至 2026-12-31 14:12。§6 是 12-26 快照；以下状态覆盖其中已过时的“增量水位未实施”等描述，生产状态仍以现网和 `git log` 为准。

- **生产发布**：`20261231-110733` 于 11:15:27 切链、11:15:28 起健康检查通过（回退候选 `20261231-104715`）。同轮含 R3/R4 归档按 `warehouse_code` 分仓、旧库主键迁移（`labor_archive`、`battery_daily`、`battery_confirmations`）、冷归档作废/重导工具、结算来源稳定门禁、缓存范围修复及本机 DM 水位配置。11:12 首次切链因旧 `battery_confirmations` 无 `warehouse_code` 而在 SCHEMA 阶段提前建索引失败，已自动回滚 104715；修 `backend/core/db.py` 后才成功。完整证据见 `docs/16仓取数方案_2026-12-29/21_归档多仓_冷归档作废重导_增量水位与发布记录_2026-12-31.md`。
- **归档/结算**：`labor_archive` / `battery_daily` / `battery_confirmations` 已带 `warehouse_code` 并参与分仓范围与主键；旧行迁移到默认仓 WMWHSE1，发布后只读核对旧键全部存在（发布后行数随业务归档增长）。`tools/cold_archive` 支持作废与重导，12 月全仓冷归档未在生产真实执行、清理策略仍全停用，需业务确认介质/责任人和数据稳定时点。
- **分公司归属**：13 个新仓已建分公司并绑定（`wh_branch` id5–17、`wh_warehouse.branch_id`，审计 43516–43541），code 统一 `BR-<仓码>`；未创建 13 个分公司登录账号，旧历史数据默认 WMWHSE1 的假设待确认。
- **入库总览/预警**：`7e45a87` 将入库总览接入看板总台并抽出 `backend/domain/inbound_data.py`、`frontend/src/features/inbound-data.ts`、`inbound-widgets.tsx`；`844ec44` 已升级入库总览、补取数与预警确认。阈值走「草稿→确认生效→审计」，16 仓均已确认；ETA 仅用于装车/到货时间判断，保存时严格校验并在未提供 ETA 时置空；未装车按创建后 72 小时、已到未收超过 72 小时或 ETA 过期 72 小时分别判定。阈值确认/重算证据见同目录 `20_20261231晨间执行记录_阈值确认与差异重算.md`。
- **DM 增量水位**：`tools/dm_sync/watermark.py` 接入 `scheduler.py`，本机 `scheduler.json` 已启用（`overlap_seconds=1800`、`full_reconcile_minutes=30`、`full_replay=false`）；云端调度配置未改。只有查询全部 `applied` 才推进，状态存 `tools/dm_sync/logs/watermark_state.json`（不提交）。生产自然轮已验证发运增量 11:20、发运到期整账 11:35、收货到期整账 11:40；因云端收货 30 分钟且整账周期 30 分钟，收货纯增量仅单测覆盖。详见 `tools/dm_sync/README.md` §8。
- **仍未完成/待决策**：PMS R5 源表缺仓库维度仍 deferred；R3/R4「有源无档」不阻塞 finalize 待业务确认；12 月冷归档备份重导待数据稳定后执行；13 个新分公司账号及旧历史仓归假设待明确；水位整账周期/收货间隔是否调整待定；性能 P1-2/P1-3/P2 与 12-31 发布后完整长尾观察仍待做；`run_all.py` 历史 4 项既有失败仍在，不能称全量通过。本轮发布无浏览器逐屏生产点检。
- **代码与提交**：2026-12-31 14:12 功能提交 `7e45a87`（入库总览）、`492f6d7`（DM 多节点/员工档案/水位整合）、`211cb38`（结算/冷归档/指标缓存）；`tools/wms_download/wms.config.json`、`data/dm_staging.db*` 是本机运行态，不提交。`tools/dm_sync/rotate_cloud_token.ps1` 等另一会话已进 main 的文件不要误当删除。
