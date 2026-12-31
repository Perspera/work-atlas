# -*- coding: utf-8 -*-
"""L2 持久化缓存（独立 cache.db，SQLite WAL）。

- 进程内 L1 之外的第二级缓存：多 Worker 可共享、服务重启后不丢热缓存，
  避免重启/发版后首波用户触发整屏冷算雪崩。
- 故障静默：缓存库不可用/写满时直接当作未命中，绝不影响业务请求。
- 路径跟随 db.DB_PATH 所在目录（测试用临时库天然隔离）；环境变量
  WA_L2_CACHE=0 可整体关闭。
"""
import json
import os
import sqlite3
import threading
import time

from backend.core import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_entries (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_cache_expires ON cache_entries(expires_at);
"""

_ready_paths = set()
_ready_lock = threading.Lock()
_write_count = [0]
_write_lock = threading.Lock()


def enabled():
    if str(os.environ.get("WA_L2_CACHE", "1")).strip().lower() in ("0", "false", "off", "no"):
        return False
    path = getattr(db, "DB_PATH", "") or ""
    return bool(path) and path != ":memory:"


def cache_db_path():
    return os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "cache.db")


def _connect(path):
    conn = sqlite3.connect(path, timeout=1.0, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=1000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16384")
        conn.execute("PRAGMA mmap_size=%d" % db.SQLITE_MMAP_SIZE)
    except sqlite3.Error:
        pass
    if path not in _ready_paths:
        with _ready_lock:
            if path not in _ready_paths:
                conn.executescript(SCHEMA)
                _ready_paths.add(path)
    return conn


def get(key):
    """返回 (created_at, value, data_version) 或 None；过期/反序列化失败按未命中。"""
    if not enabled():
        return None
    conn = None
    try:
        path = cache_db_path()
        if not os.path.isdir(os.path.dirname(path)):
            return None
        conn = _connect(path)
        row = conn.execute(
            "SELECT created_at, value, expires_at FROM cache_entries WHERE key=?", (key,)
        ).fetchone()
        if not row:
            return None
        created_at, raw, expires_at = row
        if float(expires_at) < time.time():
            try:
                conn.execute("DELETE FROM cache_entries WHERE key=?", (key,))
            except sqlite3.Error:
                pass
            return None
        payload = json.loads(raw)
        # 新格式带数据版本（供多进程/只读节点校验新鲜度）；旧格式兼容为无版本。
        if isinstance(payload, dict) and "__wa_v" in payload and "data" in payload:
            return float(created_at), payload.get("data"), str(payload.get("__wa_v") or "")
        return float(created_at), payload, ""
    except Exception:  # noqa: BLE001 - L2 故障静默退回 L1/现算
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def put(key, value, ttl, version=""):
    if not enabled():
        return
    conn = None
    try:
        path = cache_db_path()
        if not os.path.isdir(os.path.dirname(path)):
            return
        raw = json.dumps(
            {"__wa_v": str(version or ""), "data": value},
            ensure_ascii=False, default=str,
        )
        now = time.time()
        conn = _connect(path)
        conn.execute(
            "INSERT INTO cache_entries(key, value, created_at, expires_at) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "created_at=excluded.created_at, expires_at=excluded.expires_at",
            (key, raw, now, now + float(ttl)),
        )
        # 每 32 次写入顺带清理一次过期条目，防止 cache.db 无界增长。
        with _write_lock:
            _write_count[0] += 1
            do_gc = _write_count[0] % 32 == 0
        if do_gc:
            conn.execute("DELETE FROM cache_entries WHERE expires_at < ?", (now,))
    except Exception:  # noqa: BLE001
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def clear():
    if not enabled():
        return
    conn = None
    try:
        path = cache_db_path()
        if not os.path.isfile(path):
            return
        conn = _connect(path)
        conn.execute("DELETE FROM cache_entries")
    except Exception:  # noqa: BLE001
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
