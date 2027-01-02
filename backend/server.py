# -*- coding: utf-8 -*-
"""HTTP 服务：静态页 + REST API + SSE 实时推送 + 登录与权限网关。

启动：python server.py            （读取 config.json）
      python server.py --port 9000
"""
import gzip
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:  # 可选加速：有 orjson 时大响应序列化快 5×–10×，缺失自动退回标准库
    import orjson as _orjson
except Exception:  # noqa: BLE001
    _orjson = None

from backend.domain import alerts
from backend.core import auth
from backend.core import db
from backend.core import warehouses
from backend.collect import ingest
from backend.domain import rules
from backend.archives import outbound_archive

from api.runtime import (
    WEB_DIR,
    CONFIG,
    COOKIE_NAME,
    STATIC_EXTS,
    MUTATING,
    HUB,
    ApiError,
    log_line,
)
from api.core_mixin import CoreMixin
from api.data_mixin import DataMixin
from api.battery_mixin import BatteryMixin
from api.labor_mixin import LaborMixin
from api.dashboard_mixin import DashboardMixin
from api.alerts_mixin import AlertsMixin
from api.admin_mixin import AdminMixin
from api.export_mixin import ExportMixin
from api.archive_mixin import ArchiveMixin
from api.wms_mixin import WmsMixin
from api.dm_sync_mixin import DmSyncMixin
from api.warehouse_mixin import WarehouseMixin
from api.inbound_mixin import InboundMixin
from api.metrics_mixin import MetricsMixin
from api.plan_mixin import PlanMixin
from api.boards_init import (
    ensure_default_dashboards,
    ensure_page_dashboards,
    ensure_user_dashboards,
)
from api.routes import ROUTES
from api.startup import (
    ensure_chart_colors,
    ensure_erp_detail_filters,
    ensure_page_layouts_v6,
    ensure_page_layouts_v7,
    ensure_page_layouts_v8,
    ensure_page_layouts_v9,
    ensure_page_layouts_v10,
    ensure_page_layouts_v11,
    ensure_page_layouts_v12,
    ensure_page_layouts_v13,
    ensure_new_permissions,
    ensure_personal_erp_widgets,
    ensure_personal_page_layouts,
    ensure_zone_progress_widgets,
    ensure_zone_progress_values,
    flag_default_passwords,
    purge_obsolete_permissions,
    scanner_loop,
)


# ---------------------------------------------------------------- 模板与初始化

#: 进程角色：primary = 唯一主进程（写接口/SSE/后台线程/迁移）；reader = 只读副进程。
SERVER_ROLE = "primary"
#: 只读节点允许放行的只读 POST 路径（其余 POST/PUT/DELETE 一律 503 防御拒绝）。
READ_ONLY_POST_PATHS = ("/api/widget", "/api/widgets/batch")
#: 慢请求日志阈值（毫秒）：超过就写一行 data/server.log，方便定位回到哪一层慢。
SLOW_REQUEST_MS = float(CONFIG.get("slow_request_ms", 300))
#: TCP listen backlog。socketserver 默认只有 5：并发一上来 accept 队列就溢出，
#: 内核丢 SYN，客户端按 1s/3s 重试，表现为"所有请求都慢半拍"。
LISTEN_BACKLOG = int(CONFIG.get("listen_backlog", 512))
#: 小于该字节数的响应不做压缩（压缩头本身有成本，小 JSON 反而变大）。
GZIP_MIN_BYTES = 1024
GZIP_LEVEL = 4
_COMPRESSIBLE_PREFIXES = (
    "application/json", "application/javascript", "text/", "image/svg+xml",
)


def json_bytes(obj):
    """JSON 序列化：优先 orjson，缺失或遇到不支持的键类型时退回标准库。"""
    if _orjson is not None:
        try:
            return _orjson.dumps(obj, default=str)
        except Exception:  # noqa: BLE001 - 非字符串键等 orjson 限制，回退
            pass
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")


#: 静态资源内存缓存（含预压缩 gzip 版本），避免每次请求读盘 + 实时压缩。
_STATIC_CACHE = {}
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE_MAX = 256


def _load_static(full):
    st = os.stat(full)
    sig = (st.st_mtime_ns, st.st_size)
    with _STATIC_CACHE_LOCK:
        hit = _STATIC_CACHE.get(full)
        if hit is not None and hit["sig"] == sig:
            return hit
    with open(full, "rb") as fh:
        data = fh.read()
    gz = gzip.compress(data, GZIP_LEVEL) if len(data) >= GZIP_MIN_BYTES else None
    entry = {
        "sig": sig,
        "raw": data,
        "gz": gz,
        "etag": '"%s"' % hashlib.md5(data).hexdigest()[:16],
    }
    with _STATIC_CACHE_LOCK:
        if len(_STATIC_CACHE) >= _STATIC_CACHE_MAX and full not in _STATIC_CACHE:
            _STATIC_CACHE.clear()
        _STATIC_CACHE[full] = entry
    return entry


























# ---------------------------------------------------------------- Handler
class DashboardHTTPServer(ThreadingHTTPServer):
    """放大 accept 队列（默认 5）；其余行为与 ThreadingHTTPServer 一致。"""

    request_queue_size = LISTEN_BACKLOG


class Handler(CoreMixin, DataMixin, BatteryMixin, LaborMixin, DashboardMixin, AlertsMixin, AdminMixin, ExportMixin, ArchiveMixin, WmsMixin, DmSyncMixin, WarehouseMixin, InboundMixin, MetricsMixin, PlanMixin, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OpsDashboard/1.0"
    #: keep-alive 连接空闲超过这个秒数就关掉，避免空闲连接长期占着一个线程。
    timeout = 65
    conn = None
    user = None
    perms = frozenset()

    # ---------- 基础输出
    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        """客户端（或端口探测）突然断开时不要往日志里刷堆栈。"""
        try:
            BaseHTTPRequestHandler.handle_one_request(self)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def client_ip(self):
        forwarded = self.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0] if self.client_address else ""

    def _accepts_gzip(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send(self, status, body=b"", content_type="application/json; charset=utf-8", headers=None,
              cache_control="no-store", compress=True):
        extra = dict(headers or {})
        encoding = extra.get("Content-Encoding")
        compressible = content_type.lower().startswith(_COMPRESSIBLE_PREFIXES)
        if (
            compress
            and not encoding
            and status == 200
            and len(body) >= GZIP_MIN_BYTES
            and compressible
            and self._accepts_gzip()
        ):
            body = gzip.compress(body, GZIP_LEVEL)
            extra["Content-Encoding"] = "gzip"
        if compressible:
            extra.setdefault("Vary", "Accept-Encoding")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'",
        )
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def json_out(self, obj, status=200, headers=None):
        body = json_bytes(obj)
        self._send(status, body, headers=headers)

    def error_out(self, status, message):
        self.json_out({"error": message}, status)

    def cookie_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                if key.strip() == COOKIE_NAME:
                    return value.strip()
        return None

    def read_body(self, limit=8 * 1024 * 1024):
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ApiError(413, "请求体过大")
        return self.rfile.read(length) if length else b""

    def read_json(self):
        raw = self.read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "请求体不是合法 JSON")

    # ---------- 入口
    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_DELETE(self):
        self.handle_any("DELETE")

    def handle_any(self, method):
        started = time.perf_counter()
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        try:
            self.conn = db.connect()
            self.user = None
            self.perms = frozenset()

            token = self.cookie_token()
            if token:
                user = auth.session_user(self.conn, token, int(CONFIG.get("session_hours", 12)))
                # 统一转 dict 再下发给各 mixin：登录态查出来的是 sqlite3.Row，而不少
                # 接口用 user.get()/user.items() 读用户字段，Row 不支持会整站 500
                # （指标监控、预警已读、波次删除等）。索引取值 user["id"] 在 dict 上同样可用。
                self.user = dict(user) if user is not None else None

            if path.startswith("/api/"):
                self.dispatch_api(method, path, query)
            else:
                self.serve_static(path)
        except ApiError as exc:
            self.error_out(exc.status, exc.message)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:  # noqa: BLE001
            log_line("未处理异常 %s %s\n%s" % (method, self.path, traceback.format_exc()))
            try:
                self.error_out(500, "服务端错误：%s" % exc)
            except Exception:
                pass
        finally:
            # 连接是线程本地、可被 keepalive 复用：只读请求保留范围 TEMP VIEW，
            # 同范围的下一次请求零 DDL 直接复用（避免每请求重建视图导致 schema_cookie
            # 抖动、SQL 执行计划全部失效）；写请求结束必须清掉，否则后续机器落账/
            # 归档写入会落到视图上（cannot modify ... because it is a view）。
            read_only_request = method == "GET" or path in ("/api/widget", "/api/widgets/batch")
            if self.conn is not None and not read_only_request:
                try:
                    warehouses.clear_session_scope(self.conn, warehouses.READ_SCOPE_TABLES)
                except Exception:
                    pass
            # SSE 是长连接（直到断开才走到这里），不算慢请求。
            if path != "/api/events":
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                if elapsed_ms >= SLOW_REQUEST_MS:
                    log_line("慢请求 %s %s %.0fms" % (method, path, elapsed_ms))

    # ---------- 静态文件
    def serve_static(self, path):
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(WEB_DIR, name))
        ext = os.path.splitext(name)[1].lower()
        if not full.startswith(WEB_DIR + os.sep) or not (os.path.isfile(full) and ext in STATIC_EXTS):
            # 前端路由回退：无扩展名的路径交给入口页（React Router 需要），带扩展名的一律 404
            if ext:
                self._send(404, b"Not Found", "text/plain; charset=utf-8")
                return
            name = "index.html"
            full = os.path.join(WEB_DIR, name)
            ext = ".html"
            if not os.path.isfile(full):
                self._send(404, b"Not Found", "text/plain; charset=utf-8")
                return
        content_types = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".ico": "image/x-icon",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".json": "application/json; charset=utf-8",
            ".map": "application/json; charset=utf-8",
            ".txt": "text/plain; charset=utf-8",
        }
        entry = _load_static(full)
        # 入口页每次校验；构建产物（文件名带 hash）长期缓存；其余缓存一天，用 ETag 支持 304
        is_entry = name == "index.html"
        is_hashed = name.startswith("assets/") and "-" in os.path.basename(name)
        cache_control = "no-cache" if is_entry else (
            "public, max-age=31536000, immutable" if is_hashed else "public, max-age=86400"
        )
        etag = entry["etag"]
        content_type = content_types.get(ext, "application/octet-stream")
        if not is_entry and self.headers.get("If-None-Match") == etag:
            self._send(304, b"", content_type, {"ETag": etag},
                       cache_control=cache_control, compress=False)
            return
        headers = {"ETag": etag}
        body = entry["raw"]
        if entry["gz"] is not None and self._accepts_gzip():
            body = entry["gz"]
            headers["Content-Encoding"] = "gzip"
        self._send(200, body, content_type, headers,
                   cache_control=cache_control, compress=False)

    # ---------- 鉴权
    def authenticated(self):
        return self.user is not None

    def require_login(self):
        if not self.user:
            raise ApiError(401, "未登录")
        self.perms = auth.effective_permissions(self.conn, self.user["id"])

    def require(self, *codes):
        """任一权限命中即可。"""
        if not auth.require(self.perms, *codes):
            raise ApiError(403, "没有权限执行该操作")

    def with_amount(self):
        return "field.amount" in self.perms

    def form_amount_guard(self, spec):
        """无金额权限时，主动把金额类指标剔除（含 *_amount）。"""
        if self.with_amount():
            return spec
        from backend.domain import widgets

        spec = dict(spec or {})
        metrics = [
            m for m in (spec.get("metrics") or [])
            if m != "amount" and not str(m).endswith("_amount")
            and widgets.METRIC_META.get(m, {}).get("kind") != "money"
        ]
        if not metrics:
            dataset = spec.get("dataset") or "orders"
            allowed = widgets.DATASET_METRICS.get(dataset) or []
            metrics = [m for m in allowed if widgets.METRIC_META.get(m, {}).get("kind") != "money"]
        spec["metrics"] = metrics or ["rows"]
        return spec

    # ---------- API 分发
    def dispatch_api(self, method, path, query):
        if SERVER_ROLE == "reader":
            if path == "/api/events":
                raise ApiError(503, "只读节点不提供 SSE 实时推送，请访问主节点")
            if method not in ("GET", "HEAD") and path not in READ_ONLY_POST_PATHS:
                raise ApiError(503, "当前为只读节点，写请求请访问主节点")
        setup_mode = not auth.has_users(self.conn)

        # 公开接口
        if path == "/api/health":
            self.json_out({"ok": True, "time": db.now_str()})
            return
        if path == "/api/me":
            self.json_out(self.me_payload(setup_mode))
            return
        if path == "/api/bootstrap":
            self.handle_bootstrap(query)
            return
        if path == "/api/setup" and method == "POST":
            self.handle_setup()
            return
        if path == "/api/login" and method == "POST":
            self.handle_login()
            return
        if setup_mode:
            raise ApiError(401, "系统尚未初始化，请先创建管理员账号")
        if path == "/api/events":
            self.handle_sse(query)
            return
        # 下载机上传：机器令牌鉴权，不走 Cookie 会话（必须在 require_login 之前）
        if path == "/api/ingest/upload" and method == "POST":
            warehouses.clear_session_scope(self.conn, warehouses.READ_SCOPE_TABLES)
            self.handle_ingest_upload_public()
            return
        # DM 同步机器人：独立 X-DM-Token 鉴权，必须在 require_login 之前
        if method == "GET" and path == "/api/dm-sync/scheduler-runtime":
            self.handle_dm_sync_scheduler_runtime()
            return
        if method == "POST" and path.startswith("/api/dm-sync/"):
            # 机器请求不挂用户范围 TEMP VIEW；连接可能被 keepalive 复用，先清掉残留
            warehouses.clear_session_scope(self.conn, warehouses.READ_SCOPE_TABLES)
            if self.handle_dm_sync_machine(method, path):
                return

        self.require_login()

        # 默认口令/临时口令必须先改密，避免公网暴露时长期使用弱口令。
        # 先于仓库头校验：新账号首次登录时浏览器可能残留上一个账号的
        # X-Warehouse-Code（且未绑定分公司时可见仓为空），若先校验仓库头，
        # 唯一允许的改密/登出接口也会被 403 卡死。
        must_change_pwd = bool(self.user["pwd_is_default"] or self.user["must_change_pwd"])
        if must_change_pwd and path not in ("/api/logout", "/api/change-password"):
            raise ApiError(428, "请先修改初始密码")

        # 分仓调拨计划尚未建立与 16 仓/分公司的归属映射：仅总部或显式授予
        # scope.plan.global 的计划账号可访问，避免分公司账号看到别家计划数据。
        if path.startswith("/api/plan/"):
            if not (
                warehouses.is_hq_user(self.conn, self.user["id"])
                or "scope.plan.global" in self.perms
            ):
                raise ApiError(403, "分仓调拨计划仅总部/已授权的计划账号可用")

        # 按仓库切换：前端在请求头带上当前选择的仓库编码（X-Warehouse-Code）。
        # 只能缩小到当前账号本来就有权限的启用仓；空/缺省=不切换（保持原有范围）。
        # 改密/登出不读写业务数据，忽略该头，避免旧账号残留的仓库选择阻断认证流程。
        if path not in ("/api/logout", "/api/change-password"):
            selected_wh = str(self.headers.get("X-Warehouse-Code") or "").strip()
            if selected_wh:
                allowed = warehouses.effective_warehouse_codes(self.conn, self.user)
                if selected_wh not in allowed:
                    raise ApiError(403, "无权访问所选仓库：%s" % selected_wh)
                self.user = dict(self.user)
                self.user["selected_warehouse"] = selected_wh

        # M3 统一仓库范围：在每个已登录的 API 请求连接上安装 TEMP VIEW，
        # 让 ShipLines / 入库行以及依赖它们的规则、组件、导出自动经过同一范围入口。
        # 历史归档表在只读请求（GET 以及只读的 POST /api/widget、/api/widgets/batch）
        # 同样加范围视图；写接口不挂归档视图，保证管理员/授权用户的归档写入仍落到 main 表。
        scope_tables = warehouses.SCOPE_TABLES
        if method == "GET" or path in ("/api/widget", "/api/widgets/batch"):
            scope_tables = warehouses.READ_SCOPE_TABLES
        try:
            warehouses.install_session_scope(self.conn, self.user, tables=scope_tables)
        except Exception as exc:
            log_line("安装仓库范围视图失败：%s" % exc)
            raise ApiError(500, "仓库数据范围加载失败")

        if method in MUTATING and self.headers.get("X-Dashboard-Client") != "1":
            raise ApiError(403, "缺少客户端标识，拒绝写操作")

        if path == "/api/logout" and method == "POST":
            self.handle_logout()
            return
        if path == "/api/change-password" and method == "POST":
            self.handle_change_password()
            return

        for verb, pattern, name in ROUTES:
            if verb != method:
                continue
            match = re.match(pattern, path)
            if match:
                getattr(self, name)(match, query)
                return
        raise ApiError(404, "接口不存在")

    # ================================================================ 登录相关
    def me_payload(self, setup_mode=None):
        site = CONFIG.get("site_title", "单量看板")
        if setup_mode is None:
            setup_mode = not auth.has_users(self.conn)
        if setup_mode:
            return {"setup": True, "authenticated": False, "site_title": site}
        if not self.user:
            return {"setup": False, "authenticated": False, "site_title": site}
        uid = self.user["id"]
        return {
            "setup": False,
            "authenticated": True,
            "site_title": site,
            "user": {
                "id": uid,
                "username": self.user["username"],
                "display_name": self.user["display_name"],
                "must_change_pwd": bool(self.user["must_change_pwd"] or self.user["pwd_is_default"]),
            },
            "permissions": sorted(auth.effective_permissions(self.conn, uid)),
            "warehouse_scope": warehouses.user_scope(self.conn, self.user),
            "is_admin": auth.is_admin(self.conn, uid),
            "unread_alerts": alerts.unread_count(self.conn, uid),
        }

    def handle_bootstrap(self, query):
        """首屏聚合：一次往返返回 me + meta + 当前页布局（+ unread 已在 me 中）。

        未登录/未初始化/需改密时只返回 me，其余字段为 null，行为与单独调 /api/me 一致。
        """
        setup_mode = not auth.has_users(self.conn)
        payload = {"me": self.me_payload(setup_mode), "meta": None, "page": None}
        if setup_mode or not self.user:
            self.json_out(payload)
            return
        self.perms = auth.effective_permissions(self.conn, self.user["id"])
        if self.user["pwd_is_default"] or self.user["must_change_pwd"]:
            self.json_out(payload)
            return
        selected_wh = str(self.headers.get("X-Warehouse-Code") or "").strip()
        if selected_wh:
            allowed = warehouses.effective_warehouse_codes(self.conn, self.user)
            if selected_wh in allowed:
                self.user = dict(self.user)
                self.user["selected_warehouse"] = selected_wh
        try:
            warehouses.install_session_scope(
                self.conn, self.user, tables=warehouses.READ_SCOPE_TABLES
            )
        except Exception as exc:  # noqa: BLE001
            log_line("bootstrap 安装仓库范围视图失败：%s" % exc)
        try:
            payload["meta"] = self._meta_payload()
        except ApiError as exc:
            log_line("bootstrap meta 跳过：%s" % exc.message)
            payload["meta"] = None
        page_key = str((query.get("page") or ["overview"])[0] or "").strip()
        if page_key:
            try:
                payload["page"] = self._page_payload(page_key)
            except ApiError as exc:
                log_line("bootstrap page 跳过（%s）：%s" % (page_key, exc.message))
                payload["page"] = None
        self.json_out(payload)

    def set_session_cookie(self, token):
        hours = int(CONFIG.get("session_hours", 12))
        secure = ""
        mode = str(CONFIG.get("cookie_secure", "auto")).lower()
        if mode in ("1", "true", "yes", "on"):
            secure = "; Secure"
        elif mode == "auto":
            proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
            if proto == "https" or (self.headers.get("X-Forwarded-Ssl") or "").lower() == "on":
                secure = "; Secure"
        return {
            "Set-Cookie": "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d%s"
            % (COOKIE_NAME, token, hours * 3600, secure)
        }

    def handle_setup(self):
        if auth.has_users(self.conn):
            raise ApiError(400, "系统已初始化")
        body = self.read_json()
        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        display = (body.get("display_name") or "").strip() or "管理员"
        if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
            raise ApiError(400, "用户名 3-32 位，仅字母数字下划线")
        problem = auth.password_problem(password)
        if problem:
            raise ApiError(400, problem)
        auth.ensure_initial_admin(self.conn, username, password, display)
        ensure_default_dashboards(self.conn)
        user = auth.get_user_by_username(self.conn, username)
        token = auth.create_session(self.conn, user["id"], self.client_ip(), self.headers.get("User-Agent"), int(CONFIG.get("session_hours", 12)))
        db.audit(self.conn, user, self.client_ip(), "setup", username, "初始化管理员")
        self.json_out(self.me_payload(False), headers=self.set_session_cookie(token))

    def handle_login(self):
        body = self.read_json()
        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        if not username or not password:
            raise ApiError(400, "请输入用户名和密码")
        user, err = auth.authenticate(self.conn, username, password, self.client_ip())
        if err:
            db.audit(self.conn, None, self.client_ip(), "login.fail", username, err)
            raise ApiError(401, err)
        token = auth.create_session(self.conn, user["id"], self.client_ip(), self.headers.get("User-Agent"), int(CONFIG.get("session_hours", 12)))
        db.audit(self.conn, user, self.client_ip(), "login.ok", username, "")
        self.user = user
        ensure_default_dashboards(self.conn)
        ensure_page_dashboards(self.conn)
        ensure_user_dashboards(self.conn, user["id"])
        self.json_out(self.me_payload(False), headers=self.set_session_cookie(token))

    def handle_logout(self):
        token = self.cookie_token()
        auth.destroy_session(self.conn, token)
        if self.user:
            db.audit(self.conn, self.user, self.client_ip(), "logout", "", "")
        self.json_out({"ok": True}, headers={"Set-Cookie": COOKIE_NAME + "=; Path=/; Max-Age=0"})

    def handle_change_password(self):
        body = self.read_json()
        old = body.get("old_password") or ""
        new = body.get("new_password") or ""
        if not auth.verify_password(old, self.user["pwd_hash"], self.user["salt"]):
            raise ApiError(400, "原密码不正确")
        problem = auth.password_problem(new)
        if problem:
            raise ApiError(400, problem)
        auth.set_password(self.conn, self.user["id"], new, must_change=0)
        db.audit(self.conn, self.user, self.client_ip(), "change_password", self.user["username"], "")
        self.json_out({"ok": True})

    # ================================================================ 数据
    def biz_date(self, query):
        value = (query.get("date") or [""])[0].strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", value):
            return value
        return rules.default_biz_date(self.conn)







    # ================================================================ 数据源





















    # ================================================================ 波次登记






    # ================================================================ 订单组台账


    # ================================================================ 动力电池登记














    # ================================================================ 每日存档



    # ================================================================ 经销商




    # ================================================================ 看板





    # ================================================================ 导航页看板






    # ================================================================ 看板总台





    # ================================================================ 预警 / 大屏 / 人效





    # SCREEN_DEFAULT 已迁到 backend/domain/screen_config.py 的 DEFAULT。





    # ================================================================ 人工作业量（按作业日期）








    # ================================================================ 组件取数



    # ================================================================ 用户 / 组 / 权限














    # ================================================================ 导出






    # ================================================================ SSE
    def handle_sse(self, _query):
        if not self.user:
            raise ApiError(401, "未登录")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        channel = HUB.register()
        try:
            version = db.get_version(self.conn)
            try:
                versions = db.warehouse_versions(self.conn)
            except Exception:  # noqa: BLE001 - 极简测试库没有 warehouses 表
                versions = {}
            self.wfile.write(("event: ready\ndata: %s\n\n" % json.dumps(
                {"version": version, "versions": versions})).encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    item = channel.get(timeout=20)
                    if isinstance(item, dict):
                        data = item
                    else:  # 兼容旧调用方直接 put 版本号
                        data = {"version": item, "scope": "global"}
                    payload = "event: update\ndata: %s\n\n" % json.dumps(data)
                except queue.Empty:
                    payload = ": ping\n\n"
                self.wfile.write(payload.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            HUB.unregister(channel)


# ---------------------------------------------------------------- 后台扫描






def warmup_caches_once(db_path=None):
    """启动后一次性低优先级预热核心聚合缓存，缓解重启/发版后首屏冷启动长尾。"""
    conn = None
    try:
        conn = db.connect(db_path) if db_path else db.connect()
        today = rules.default_biz_date(conn)
        try:
            rules.biz_dates(conn)
            rules.data_range(conn)
        except Exception:
            pass
        try:
            rules.labor_stats(conn, today, None, with_amount=True)
        except Exception:
            pass
        # 入库总览：预建规范行物化表 + 预热快照汇总缓存，避免重启后首位访问者硬吃冷算
        try:
            from backend.core import warehouses
            from backend.domain import inbound_data, inbound_flow
            inbound_data.ensure_canonical(conn)
            codes = warehouses.enabled_warehouse_codes(conn)
            if codes:
                names = {w["code"]: (w.get("name") or w["code"]) for w in warehouses.list_warehouses(conn)}
                inbound_flow.build_flow_cached(conn, codes, today, warehouse_names=names)
        except Exception:
            pass
        try:
            from backend.domain import metrics
            has_pms = conn.execute("SELECT 1 FROM pms_line LIMIT 1").fetchone()
            if has_pms:
                metrics.summary(conn)
        except Exception:
            pass
        # 预热默认首页（overview）布局组件，避免重启后首位访问者硬吃整屏冷算
        try:
            from backend.domain import widgets as widgets_domain
            row = conn.execute(
                "SELECT layout_json FROM dashboards WHERE page_key='overview' AND owner_user_id IS NULL "
                "AND warehouse_code='WMWHSE1'"
            ).fetchone()
            if row and row["layout_json"]:
                layout = json.loads(row["layout_json"])
                for w in (layout.get("widgets") or [])[:40]:
                    wtype = (w or {}).get("type")
                    spec = (w or {}).get("spec") or {}
                    if wtype in ("kpi", "progress"):
                        widgets_domain.single_value(conn, today, 0, spec, True, scope="all")
                    elif wtype in ("bar", "line", "pie", "table", "detail", "alert", "cards"):
                        widgets_domain.run(conn, today, 0, spec, True, scope="all")
        except Exception:
            pass
        log_line("启动缓存预热完成（biz_date=%s）" % today)
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def wal_keeper_loop(interval=15.0):
    """后台收敛 WAL：连接关闭了 commit 自动 checkpoint（wal_autocheckpoint=0），
    由这里定期 PASSIVE checkpoint，大事务的 commit 不必顺带做 WAL 回写。

    PASSIVE 不阻塞读写；WAL 超过 WAL_SIZE_LIMIT 时再尝试 TRUNCATE 截断文件。
    """
    conn = None
    ticks = 0
    while True:
        try:
            if conn is None:
                conn = db.connect()
            size = db._wal_bytes()
            if size > db.WAL_SIZE_LIMIT:
                db.wal_checkpoint(conn, "TRUNCATE")
            elif size > 0:
                db.wal_checkpoint(conn, "PASSIVE")
            ticks += 1
            if ticks % 240 == 0:
                # 约每小时一次：SQLite 建议定期 optimize（按需 ANALYZE），
                # 让新加的发运时间索引等被查询计划器采纳。
                conn.execute("PRAGMA optimize")
        except Exception:  # noqa: BLE001 - 维护线程自己重启连接，不影响服务
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            conn = None
        time.sleep(interval)


def check_dependencies():
    """启动自检：缺 openpyxl 时 xlsx/xlsm 导入会失败，提前给出可执行的修复命令。

    读取 Excel 的 import 放在调用处（未装 openpyxl 也能用 CSV），所以这里只做
    非阻断检查：控制台和 data/server.log 各留一条明确的告警，避免等到扫描时才
    在「上次扫描告警」里看到一句 No module named 'openpyxl' 不知道该改什么。
    """
    try:
        import openpyxl  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        message = (
            "缺少 Excel 解析依赖 openpyxl，WMS/TMS 的 xlsx/xlsm 文件将读取失败。"
            "修复：\"%s\" -m pip install -r requirements.txt" % sys.executable
        )
        log_line("[依赖检查] " + message)
        print("[WARN] " + message)
        return False


def _parse_arg(argv, name, default=None):
    flag = "--" + name
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
        if item.startswith(flag + "="):
            return item.split("=", 1)[1]
    return default


def _primary_startup():
    """主进程初始化：迁移、种子、后台线程；reader 角色跳过全部。"""
    db.init_db()
    conn = db.connect()
    # 把日志注入 backend（backend 不反向依赖 api 层），并收敛异常膨胀的 WAL：
    # 线上曾出现 974MB 的 dashboard.db-wal，拖慢写入并加剧内存压力。
    db.set_log_hook(log_line)
    try:
        db.ensure_wal_bounded(conn)
    except Exception:  # noqa: BLE001
        log_line("WAL 截断检查失败\n%s" % traceback.format_exc())
    flag_default_passwords(conn)
    ensure_default_dashboards(conn)
    ensure_page_dashboards(conn)
    ensure_page_layouts_v6(conn)
    ensure_page_layouts_v7(conn)
    ensure_page_layouts_v8(conn)
    ensure_page_layouts_v9(conn)
    ensure_personal_erp_widgets(conn)
    ensure_personal_page_layouts(conn)
    try:
        ensure_page_layouts_v10(conn)
    except Exception:  # noqa: BLE001
        log_line("人工作业量/总览布局升级失败\n%s" % traceback.format_exc())
    try:
        ensure_page_layouts_v11(conn)
    except Exception:  # noqa: BLE001
        log_line("人工作业量汇总布局升级失败\n%s" % traceback.format_exc())
    try:
        ensure_page_layouts_v12(conn)
    except Exception:  # noqa: BLE001
        log_line("收货/上架金额组件升级失败\n%s" % traceback.format_exc())
    try:
        ensure_page_layouts_v13(conn)
    except Exception:  # noqa: BLE001
        log_line("BO 订单七天满足率组件升级失败\n%s" % traceback.format_exc())
    try:
        ensure_new_permissions(conn)
    except Exception:  # noqa: BLE001
        log_line("新权限点同步失败\n%s" % traceback.format_exc())
    try:
        removed = purge_obsolete_permissions(conn)
        if removed:
            log_line("已清理 %d 条下线权限点的残留授权" % removed)
    except Exception:  # noqa: BLE001
        log_line("下线权限点清理失败\n%s" % traceback.format_exc())
    ensure_chart_colors(conn)
    try:
        ensure_zone_progress_widgets(conn)
    except Exception:  # noqa: BLE001
        log_line("库区作业进度升级失败\n%s" % traceback.format_exc())
    try:
        ensure_zone_progress_values(conn)
    except Exception:  # noqa: BLE001
        log_line("库区作业进度数值标签升级失败\n%s" % traceback.format_exc())
    try:
        ensure_erp_detail_filters(conn)
    except Exception:  # noqa: BLE001
        log_line("ERP 明细筛选修复失败\n%s" % traceback.format_exc())
    try:
        outbound_archive.seed_from_legacy(conn)
        outbound_archive.purge_legacy(conn)
        outbound_archive.backfill_history(conn)
    except Exception:  # noqa: BLE001
        log_line("出库归档迁移失败\n%s" % traceback.format_exc())
    try:
        from backend.planning import jobs as plan_jobs
        from backend.planning import schema as plan_schema

        plan_schema.ensure_schema(conn)
        plan_jobs.recover(conn)
    except Exception:  # noqa: BLE001
        log_line("分仓调拨计划模块初始化失败\n%s" % traceback.format_exc())
    db.set_meta(conn, "last_boot_at", db.now_str())

    threading.Thread(target=scanner_loop, name="scanner", daemon=True).start()
    threading.Thread(target=wal_keeper_loop, name="wal-keeper", daemon=True).start()
    threading.Thread(target=warmup_caches_once, name="cache-warmup", daemon=True).start()
    try:
        from backend.settlement import nightly as settle_nightly

        threading.Thread(target=settle_nightly.nightly_loop, name="settle-nightly", daemon=True).start()
    except Exception:  # noqa: BLE001
        log_line("夜间结算线程启动失败\n%s" % traceback.format_exc())


def main(argv):
    global CONFIG, SERVER_ROLE
    port = CONFIG.get("port", 8787)
    bind = CONFIG.get("bind", "0.0.0.0")
    if "--port" in argv:
        port = int(argv[argv.index("--port") + 1])
    if "--bind" in argv:
        bind = argv[argv.index("--bind") + 1]
    role = str(_parse_arg(argv, "role", CONFIG.get("role") or "primary")).strip().lower()
    if role not in ("primary", "reader"):
        role = "primary"
    SERVER_ROLE = role
    db.SERVER_ROLE = role

    check_dependencies()

    if role == "primary":
        _primary_startup()
    else:
        # 只读副进程：不迁移、不跑扫描/日结/WAL 回收，只预热本进程缓存并承接只读查询。
        db.set_log_hook(log_line)
        if not os.path.isfile(os.path.abspath(db.DB_PATH)):
            log_line("只读节点启动失败：数据库文件不存在 %s" % db.DB_PATH)
            return 1
        threading.Thread(target=warmup_caches_once, name="cache-warmup", daemon=True).start()

    server = DashboardHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    log_line("看板服务已启动 http://%s:%d  role=%s（数据源：%s）"
             % (bind, port, role, ", ".join(ingest.resolve_dirs(CONFIG)) or "无"))
    print("看板服务已启动： http://127.0.0.1:%d  role=%s" % (port, role))
    for d in ingest.resolve_dirs(CONFIG):
        print("  数据源： %s %s" % ("OK" if os.path.isdir(d) else "不可达", d))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
