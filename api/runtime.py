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
    #: 这里只保留最新一条 pending，每 180 秒发一轮；同一轮内每个连接随机
    #: 错开 0–40 秒收到（避免几十个标签页同一秒整屏重取把数据库打满）。
    MIN_INTERVAL = 180.0
    SPREAD = 40.0

    def __init__(self):
        self._lock = threading.Lock()
        self._clients = []
        self._last_sent = 0.0
        self._pending = None
        self._timer = None

    def register(self):
        q = queue.Queue(maxsize=32)
        with self._lock:
            self._clients.append(q)
        return q

    def unregister(self, q):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def _emit_locked(self):
        payload = self._pending
        self._pending = None
        if payload is None:
            return
        self._last_sent = time.time()
        clients = list(self._clients)
        for q in clients:
            delay = random.uniform(0.0, self.SPREAD)
            if delay < 0.05:
                self._deliver(q, payload)
                continue
            timer = threading.Timer(delay, self._deliver, args=(q, payload))
            timer.daemon = True
            timer.start()

    @staticmethod
    def _deliver(q, payload):
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass

    def _flush(self):
        with self._lock:
            self._timer = None
            self._emit_locked()

    def broadcast(self, version, scope="global"):
        """向所有 SSE 连接广播；scope=global 表示全量失效，warehouse:CODE 只失效该仓。

        按 MIN_INTERVAL 合并：窗口内只保留最新一条，到点后统一发出，
        避免每次 DM 落账都让所有打开页面整屏重取。
        """
        payload = {"version": version, "scope": scope or "global"}
        with self._lock:
            self._pending = payload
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
