# -*- coding: utf-8 -*-
"""备件主数据导入的并发保护：撞上写锁会等待重试、与后台扫描串行化。

线上事故：PMS 整表替换在写事务里解析 60MB 文件，导致备件导入报
``database is locked``。修复后导入必须能等锁成功，且与扫描互斥。
"""
import os
import sqlite3
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

import openpyxl  # noqa: E402

from backend.core import db  # noqa: E402
from backend.collect import ingest  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def write_sample(path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "sheet_1"
    sheet.append(["备件编码", "备件名称", "调拨价"])
    sheet.append(["SKU-LOCK-A", "锁测试 A", 10.0])
    sheet.append(["SKU-LOCK-B", "锁测试 B", 20.0])
    book.save(path)
    book.close()


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    db_path = os.path.join(scratch, "test_parts_lock_%s.db" % os.getpid())
    xlsx = os.path.join(scratch, "备件主数据_lock_%s.xlsx" % os.getpid())
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.unlink(db_path + suffix)
    if os.path.exists(xlsx):
        os.unlink(xlsx)

    db.DB_PATH = db_path
    db.DATA_DIR = scratch
    db._local.conn = None
    conn = db.init_db()
    other = None
    try:
        write_sample(xlsx)

        # 另一个连接持写锁 0.8s：导入应等待后成功，而不是抛 database is locked
        other = sqlite3.connect(db_path, timeout=20, isolation_level=None)
        other.execute("PRAGMA journal_mode=WAL")
        other.execute("BEGIN IMMEDIATE")
        result = {}

        def run_import():
            local = db.connect(timeout=60)
            try:
                result.update(ingest.import_part_master(local, xlsx))
            finally:
                local.close()

        started = time.time()
        thread = threading.Thread(target=run_import)
        thread.start()
        time.sleep(0.8)
        other.execute("COMMIT")
        thread.join(30)
        elapsed = time.time() - started
        check("持锁期间导入未失败", thread.is_alive() is False, thread.is_alive())
        check("导入行数正确", result.get("imported") == 2, result)
        check("导入确实等待过写锁", elapsed >= 0.5, round(elapsed, 2))
        check("库内 SKU 数正确",
              conn.execute("SELECT COUNT(*) FROM part_master").fetchone()[0] == 2)

        # 导入与扫描串行化：扫描锁被占用时导入必须等待
        ingest._SCAN_LOCK.acquire()
        blocked = {}

        def run_second_import():
            local = db.connect()
            try:
                blocked.update(ingest.import_part_master(local, xlsx))
            finally:
                local.close()

        second = threading.Thread(target=run_second_import)
        second.start()
        time.sleep(0.4)
        check("扫描持锁时导入被挡住", second.is_alive() is True)
        ingest._SCAN_LOCK.release()
        second.join(30)
        check("扫描释放后导入完成", blocked.get("imported") == 2, blocked)
    finally:
        if other is not None:
            try:
                other.close()
            except Exception:
                pass
        conn.close()
        for path in (xlsx,):
            if os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(db_path + suffix):
                try:
                    os.unlink(db_path + suffix)
                except OSError:
                    pass

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
