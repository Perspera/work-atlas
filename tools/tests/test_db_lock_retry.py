# -*- coding: utf-8 -*-
"""SQLite 写锁基础设施：busy 识别、退避重试、截止超时、WAL 收敛。

只在临时库里跑，不碰 data/dashboard.db。
"""
import os
import sqlite3
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def in_thread(fn):
    box = {}

    def run():
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(10)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def setup_tmp():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    path = os.path.join(scratch, "test_db_lock_%s.db" % os.getpid())
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.unlink(path + suffix)
    db.DB_PATH = path
    db.DATA_DIR = scratch
    db._local.conn = None
    return db.init_db(), path


def main():
    conn, path = setup_tmp()
    other = None
    try:
        check("识别 database is locked", db._is_locked(sqlite3.OperationalError("database is locked")))
        check("识别 database table is locked",
              db._is_locked(sqlite3.OperationalError("database table is locked")))
        check("不误判其它错误", not db._is_locked(sqlite3.OperationalError("no such table: x")))
        check("journal_size_limit 生效",
              conn.execute("PRAGMA journal_size_limit").fetchone()[0] == db.WAL_SIZE_LIMIT)

        def busy_timeout_of_new_conn():
            # db.connect() 是线程内单例，换线程才会拿到新连接
            probe = db.connect(timeout=60)
            try:
                return probe.execute("PRAGMA busy_timeout").fetchone()[0]
            finally:
                probe.close()

        check("busy_timeout 随 timeout 放大", in_thread(busy_timeout_of_new_conn) == 60000)

        other = sqlite3.connect(path, timeout=20, isolation_level=None, check_same_thread=False)
        other.execute("PRAGMA journal_mode=WAL")
        other.execute("PRAGMA busy_timeout=20000")
        other.execute("CREATE TABLE IF NOT EXISTS lock_probe (id INTEGER PRIMARY KEY)")

        # 让主连接快速抛 locked，才走得到重试循环（否则 SQLite 自己先等 20s）
        conn.execute("PRAGMA busy_timeout=100")
        other.execute("BEGIN IMMEDIATE")
        holder = threading.Event()

        def release_later():
            time.sleep(0.6)
            other.execute("COMMIT")
            holder.set()

        thread = threading.Thread(target=release_later, daemon=True)
        started = time.time()
        thread.start()
        result = db.retry_locked(
            lambda: conn.execute("INSERT INTO lock_probe (id) VALUES (1)").rowcount,
            deadline=5.0, label="测试写入",
        )
        elapsed = time.time() - started
        thread.join(3)
        check("撞锁后自动重试并成功", result == 1, result)
        check("确实等待过写锁", elapsed >= 0.3, round(elapsed, 2))
        check("释放锁的线程确实提交了", holder.is_set())

        # 截止时间到：抛出 DatabaseBusy，且 waited 可信
        other.execute("BEGIN IMMEDIATE")
        try:
            db.retry_locked(
                lambda: conn.execute("INSERT INTO lock_probe (id) VALUES (2)"),
                deadline=0.3, label="测试超时",
            )
            check("超时抛出 DatabaseBusy", False)
        except db.DatabaseBusy as exc:
            check("超时抛出 DatabaseBusy", True)
            check("超时消息含等待时长", "等待写锁超过" in str(exc), str(exc))
            check("waited 约为截止时间", exc.waited >= 0.25, exc.waited)
        finally:
            other.execute("ROLLBACK")
        conn.execute("PRAGMA busy_timeout=20000")

        # WAL checkpoint 能把 -wal 截回 0（旧实现只增不减）
        conn.execute("INSERT INTO lock_probe (id) VALUES (3)")
        db.wal_checkpoint(conn, "PASSIVE")
        db.wal_checkpoint(conn, "TRUNCATE")
        check("TRUNCATE 后 WAL 归零", db._wal_bytes() == 0, db._wal_bytes())
        check("WAL 很小时启动检查跳过", db.ensure_wal_bounded(conn)["skipped"] is True)
    finally:
        if other is not None:
            try:
                other.close()
            except Exception:
                pass
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                try:
                    os.unlink(path + suffix)
                except OSError:
                    pass

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
