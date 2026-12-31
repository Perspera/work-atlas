# -*- coding: utf-8 -*-
"""进程级共享状态：配置、日志、SSE 广播与接口错误类型。

放在独立模块里，避免 Mixin 反向 import server 造成循环依赖。
"""
import os
import queue
import random
import sys
import threading
import time

from backend import config_loader, paths

BASE_DIR = paths.BASE_DIR
LOG_PATH = paths.LOG_PATH
CONFIG = config_loader.load()
COOKIE_NAME = "dash_session"
# 前端只有一份：React 版（frontend/ 源码，构建产物到 dist/），由 Python 托管。
WEB_DIR = os.path.normpath(os.path.join(BASE_DIR, CONFIG.get("web_dir") or "dist"))
STATIC_EXTS = {
    ".html", ".js", ".css", ".svg", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".ico", ".woff", ".woff2", ".json", ".map", ".txt",
}
MUTATING = {"POST", "PUT", "DELETE", "PATCH"}


# ---------------------------------------------------------------- 日志
_log_lock = threading.Lock()


def log_line(message):
    line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
    with _log_lock:
        try:
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass
        sys.stderr.write(line)


# ---------------------------------------------------------------- 广播
class Hub:
    #: 服务端合并窗口：同一时间窗内只向浏览器推一次 update。
    #: DM 增量每仓落账都会 broadcast；若逐条转发，旧版本前端每个事件都会
    #: invalidateQueries() 重取全部接口，多仓多客户端时会把后端打满。
    #: 这里按 scope 合并：同一 scope 只保留最新一条，不同 scope 到点后全部
    #: 投递；每 180 秒发一轮，同一轮内每个连接随机错开 0–40 秒收到
    #: （避免几十个标签页同一秒整屏重取把数据库打满）。
    MIN_INTERVAL = 180.0
    SPREAD = 40.0
    #: 一个待发送窗口内最多保留的不同 scope 数。当前 16 个仓加 global 共 17 个，
    #: 留出余量；超过上限说明出现事件风暴或异常 scope，本轮统一降级为 global
    #: 全量失效，而不是静默丢掉中间事件。
    MAX_PENDING_SCOPES = 32

    def __init__(self):
        self._lock = threading.Lock()
        self._clients = []
        self._last_sent = 0.0
        self._pending = {}
        self._overflowed = False
        self._timer = None

    def register(self):
        q = queue.Queue(maxsize=64)
        with self._lock:
            self._clients.append(q)
        return q

    def unregister(self, q):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def _emit_locked(self):
        if not self._pending:
            self._overflowed = False
            return
        payloads = list(self._pending.values())
        self._pending.clear()
        self._overflowed = False
        self._last_sent = time.time()
        clients = list(self._clients)
        for q in clients:
            delay = random.uniform(0.0, self.SPREAD)
            if delay < 0.05:
                self._deliver_batch(q, payloads)
                continue
            timer = threading.Timer(delay, self._deliver_batch, args=(q, payloads))
            timer.daemon = True
            timer.start()

    @staticmethod
    def _deliver(q, payload):
        try:
            q.put_nowait(payload)
        except queue.Full:
            # 单个慢连接积压到队列满时不能静默丢事件：清掉它尚未消费的旧事件，
            # 换成 global 哨兵，让该连接整屏重取一次。只处理自己的队列，
            # 不等待、不影响其他连接。
            try:
                while True:
                    q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait({"version": payload.get("version"), "scope": "global"})
            except queue.Full:
                pass

    @classmethod
    def _deliver_batch(cls, q, payloads):
        for payload in payloads:
            cls._deliver(q, payload)

    def _flush(self):
        with self._lock:
            self._timer = None
            self._emit_locked()

    def broadcast(self, version, scope="global"):
        """向所有 SSE 连接广播；scope=global 表示全量失效，warehouse:CODE 只失效该仓。

        按 MIN_INTERVAL 合并：窗口内同 scope 只保留最新一条，不同 scope 全部保留，
        到点后统一发出，避免每次 DM 落账都让所有打开页面整屏重取；前端按
        scope 与当前所选仓决定是否失效。不同 scope 过多时本轮降级为 global。
        """
        scope = scope or "global"
        payload = {"version": version, "scope": scope}
        global_payload = {"version": version, "scope": "global"}
        with self._lock:
            if self._overflowed:
                # 本轮已经是全量哨兵，后续事件只刷新版本，队列保持有界。
                self._pending = {"global": global_payload}
            elif scope in self._pending:
                # 同一 scope 只保留最新一条，并移到队尾保持最近事件的顺序。
                self._pending.pop(scope, None)
                self._pending[scope] = payload
            elif len(self._pending) >= self.MAX_PENDING_SCOPES:
                self._pending = {"global": global_payload}
                self._overflowed = True
            else:
                self._pending[scope] = payload
            if self._timer is not None:
                return
            wait = self.MIN_INTERVAL - (time.time() - self._last_sent)
            if wait <= 0:
                self._emit_locked()
                return
            timer = threading.Timer(wait, self._flush)
            timer.daemon = True
            self._timer = timer
            timer.start()


HUB = Hub()


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message
