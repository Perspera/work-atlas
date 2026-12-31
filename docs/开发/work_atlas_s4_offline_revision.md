# Work-Atlas S4 阶段离线适配修订方案：Nginx 读写分流与排产批写隔离

> **修订背景**：针对原 S4 方案中的两项强约束进行工程化替换：
> 1. 生产环境为**离线部署**，无法安装 FastAPI/Uvicorn 等额外框架；且当前 SSE Hub、后台扫描/结算线程、进程内缓存均按单进程设计，不能直接做对等多 Worker 扩容。
> 2. 排产模块 `backend/planning/strategies/*` 在计算过程中直接读写 SQLite `plan_line`，拆多进程需先大改计算与落库边界，当前阶段投入产出比过低。

---

## 1. 修订总览：用零外网依赖方案拿回 S4 核心收益

| 原 S4 设计 | 离线/单进程实际阻塞 | **修订后的替代方案** | 依赖要求 | 改动面与风险 |
| :--- | :--- | :--- | :--- | :--- |
| FastAPI + Uvicorn 对等多 Worker | 离线无包；对等多 Worker 会导致 SSE 只覆盖单进程连接、后台扫描/日结线程重复跑 | **沿用 `backend/server.py` + 角色分离（`--role=primary\|reader`）+ `deploy/nginx-work-atlas.conf` 读写分流 + 静态资源 Nginx 直出** | **零新增第三方依赖**（纯标准库 + 现有 Nginx） | 低（仅 `server.py` 启动参数与 Nginx 配置） |
| 排产 `ProcessPoolExecutor` 多进程 | `forecast_single.py` / `legacy_v1.py` / `network.py` 内部直接读写 `plan_line`，重构纯函数边界成本过高 | **暂缓拆进程；改为「单并发队列限流 + 内存预载/分批 `executemany` 写回 + 可选 `planning.db` 写锁隔离」** | **零新增第三方依赖** | 低（局部优化，不动策略外部接口） |

---

## 2. 修订一：离线零依赖「Nginx 读写分流 + 角色分离」架构

### 2.1 何时才需要启用多进程读节点（避免过早复杂化）

- Python `sqlite3` 执行 SQL、标准库 `gzip`/`zlib` 压缩均在 C 扩展层**主动释放 GIL**。
- 在完成 S1–S3（SQLite `cache_size`/`mmap_size` + 预聚合汇总表 + Scope 只读连接池 + 前端懒加载）后，单进程 `127.0.0.1:18082` 通常已能稳定支撑 **200+ QPS**。
- **触发启用信号**：仅当单进程 CPU 持续 > 70%、或高并发下 `/api/widgets/batch` 出现明显排队延迟时，再开启下面的只读副进程扩展。

### 2.2 第一步：把 `dist/` 静态资源彻底下沉给现有 Nginx（立即可做）

现有 `deploy/nginx-work-atlas.conf` 已配置 `gzip on` 与 `upstream keepalive 32`，但目前 `location /` 仍把全部静态资源代理给 Python 进程。改为 Nginx 直出静态文件后，Python 线程 100% 只服务 `/api/*`：

```nginx
    # 静态资源直接由 nginx 磁盘/页缓存直出，零 Python 线程占用
    location /assets/ {
        alias /opt/work-atlas/dist/assets/;
        expires 365d;
        add_header Cache-Control "public, max-age=31536000, immutable";
        gzip_static on;
    }

    location = /index.html {
        root /opt/work-atlas/dist;
        add_header Cache-Control "no-cache";
    }
```

### 2.3 第二步：`backend/server.py` 增加 `--role=primary|reader` 启动角色

不引入 Uvicorn，直接复用现有 `DashboardHTTPServer`，在 `backend/server.py` 的 `main()` 中增加 `--role` 参数（默认 `primary`，100% 向后兼容）：

| 运行项 | `--role=primary`（唯一主进程，端口 `18082`） | `--role=reader`（只读副进程，端口 `18083`/`18084`） |
| :--- | :--- | :--- |
| 数据库迁移与 `plan_jobs.recover` | 执行 | **跳过**（避免多进程启动期并发 DDL 锁库） |
| `scanner_loop`（文件扫描/DM） | 启动 | **跳过** |
| `wal_keeper_loop`（WAL 回收） | 启动 | **跳过** |
| `settle_nightly.nightly_loop`（夜间日结） | 启动 | **跳过** |
| `warmup_caches_once`（首页预热） | 启动 | 启动（预热本进程热缓存） |
| SSE 长连接（`/api/events`） | 唯一承载 | 不承接（由 Nginx 路由隔离） |
| 写接口（`POST/PUT/DELETE`，除 `batch`） | 唯一承载 | 防御性拒绝（返回 `503` 或不路由到达） |
| 跨进程缓存一致性 | 写入共享 L2 `cache.db`（WAL + `mmap`） | 优先读本进程 L1，未命中读共享 L2 `cache.db`，按 `data_versions` 校验新鲜度 |

### 2.4 第三步：`deploy/nginx-work-atlas.conf` 读写分流配置模板

按路径将流量精确分流，**保证 SSE 广播与写操作 100% 汇聚到唯一主进程**，只把高耗时读查询分发到只读池：

```nginx
# 主进程：唯一写节点 + SSE + 后台线程
upstream work_atlas_primary {
    server 127.0.0.1:18082;
    keepalive 32;
}

# 只读集群：主进程 + 1~2 个 reader 副进程，分担看板与查询负载
upstream work_atlas_read {
    server 127.0.0.1:18083 weight=2;
    server 127.0.0.1:18084 weight=2;
    server 127.0.0.1:18082 weight=1;
    keepalive 64;
}

server {
    listen 18081;
    server_name _;
    client_max_body_size 128m;

    # 1. SSE 实时推送：必须固定落主进程，确保全局广播不分裂
    location = /api/events {
        proxy_pass http://work_atlas_primary;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }

    # 2. 高频只读重查询：明确走只读池（含 POST /api/widgets/batch）
    location ~ ^/api/(widgets/batch|meta|bootstrap|overview|orders|inbound|labor|metrics) {
        limit_except GET POST HEAD { deny all; }
        proxy_pass http://work_atlas_read;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Connection "";
        proxy_read_timeout 120s;
    }

    # 3. 其余写接口与管理接口：统一回主进程（单写防锁冲突）
    location /api/ {
        proxy_pass http://work_atlas_primary;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header Connection "";
        proxy_request_buffering off;
        proxy_read_timeout 300s;
    }
}
```

> **注意**：`/api/metrics` 或 `/api/orders` 下若包含写子路径（如保存经销商映射、订单覆盖），需将其写路径显式排除或收紧为精确前缀（例如仅放行 `GET` 请求走 `work_atlas_read`，`POST` 仅对 `/api/widgets/batch` 放行到读池，其余 `POST/PUT/DELETE` 全部进 `work_atlas_primary`）。

---

## 3. 修订二：排产模块暂缓多进程的务实替代方案

鉴于 `backend/planning/strategies/forecast_single.py`、`legacy_v1.py`、`network.py` 均直接操作 `plan_line`，当前阶段不做纯函数拆分与 `ProcessPoolExecutor` 改造，改用以下三项低侵入措施：

### 3.1 单并发异步队列限流（防并发打爆写锁与 CPU）

- 在 `backend/planning/jobs.py` 中维护全局排产执行信号量（`threading.BoundedSemaphore(1)`）与排队队列：
  - 同一时刻最多只允许 **1 个排产计算任务** 执行，其余提交请求进入 `queued` 状态，前端复用现有状态轮询展示排队进度。
  - 彻底杜绝多名计划员同时触发重算时相互争抢 SQLite 写锁或耗尽 CPU。

### 3.2 消除策略内逐行 SQL + 分批短事务落库（零架构改动提速 5×–20×）

不动三个策略的整体流程与签名，仅优化数据读写方式：

1. **前置预载替代循环内查询**：在进入商品/仓循环前，一次性把本次运行所需的库存、销量、主数据、安全库存参数加载到内存 `dict`，消除循环体内的 `N+1` 次 `SELECT`。
2. **攒批 `executemany` + 分片提交**：
   - 将计算产出的 `plan_line` 记录先收集到内存 `list`；
   - 按 **每 2,000–5,000 行一个短事务** 执行 `conn.executemany("INSERT INTO plan_line(...) VALUES(...)", chunk)`；
   - 每批提交后主动 `time.sleep(0.01)`，把 SQLite 写锁窗口让给在线用户的登录、波次登记、批注保存等轻量写操作，避免看板写请求触发 `database is locked`。
3. **补充 `plan_line` 组合索引**：确认 `plan_line(run_id, id)` 与高频筛选列索引齐备，加速前端 `RunPage.tsx` 分页查询与 `repo.py` 中的 `UPDATE plan_line`。

### 3.3 可选演进：排产库写锁物理隔离（`planning.db`）

- 若后续单次排产行数增长到 **10 万行以上**，且分片提交仍对主业务写延迟有感知：
  - 仅把 `plan_*` 系列表迁入独立的 `data/planning.db`（WAL 模式），`backend/planning/repo.py` 与 `strategies/*` 切换为读取独立连接；
  - 无需改造策略内部逻辑，即可让排产写入与主业务 `dashboard.db` 的写锁 **100% 物理隔离**。
- 待未来确实需要多核并行缩短单次排产耗时时，再把计算循环抽离为纯函数接入 `ProcessPoolExecutor`。

---

## 4. 实施优先级与验收清单

| 步骤 | 动作 | 验收指标 |
| :--- | :--- | :--- |
| **Step 1（立即执行）** | `deploy/nginx-work-atlas.conf` 增加 `/assets/` 与 `/index.html` 静态直出 | 静态 JS/CSS 全部由 Nginx 返回，Python 进程不再出现静态文件请求日志 |
| **Step 2（随排产迭代）** | `planning/jobs.py` 单并发限流 + `strategies/*` 内存预载与 3,000 行分片 `executemany` | 单次排产耗时下降 **5×–20×**；排产运行期间首页看板与波次登记无 `database is locked` |
| **Step 3（按需扩容）** | `server.py` 支持 `--role=primary\|reader` + Nginx 读写分流 + L2 共享 `cache.db` | 仅主进程运行定时线程与 SSE 广播；压测 50 并发读 `widgets/batch` P95 保持 **< 80ms** |
| **Step 4（远期触发）** | 仅当排产单次 > 10 万行且写锁成瓶颈时，再拆独立 `planning.db` | 主库 `dashboard.db` 写入延迟不受排产任务波动影响 |
