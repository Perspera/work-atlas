# -*- coding: utf-8 -*-
"""PMS 整表替换的写锁窗口：解析在事务外，替换在单事务里，失败不破坏旧数据。

线上事故：load_file 在 BEGIN IMMEDIATE 里解析 60MB 导出，写锁持有数十秒，
并发「备件主数据导入」直接报 database is locked。
"""
import glob
import os
import sqlite3
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.collect import pms_ingest  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def sample_row(index, export_date):
    row = {column: None for column in pms_ingest.LINE_COLUMNS}
    row.update({
        "line_key": "lock-key-%03d" % index,
        "export_date": export_date,
        "sheet": "sheet_1",
        "brand": "凯程",
        "dealer_code": "D001",
        "dealer_name": "测试经销商",
        "order_no": "SO%03d" % index,
        "submit_date": "2026-12-01",
        "part_code": "P%03d" % index,
        "part_name": "测试备件",
        "qty": 1,
        "amount": 10,
        "is_satisfied": "是",
        "is_controlled": "否",
        "days_to_sale": 1,
    })
    return row


def slow_parse(row_count, delay=0.04, fail_after=None):
    def parse(path, export_date):
        for index in range(row_count):
            if fail_after is not None and index == fail_after:
                raise ValueError("模拟解析中断")
            time.sleep(delay)
            yield sample_row(index, export_date)

    return parse


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    db_path = os.path.join(scratch, "test_pms_lock_%s.db" % os.getpid())
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.unlink(db_path + suffix)

    db.DB_PATH = db_path
    db.DATA_DIR = scratch
    db._local.conn = None
    conn = db.init_db()
    pms_ingest.ensure_schema(conn)
    original_parse = pms_ingest.parse_file
    try:
        pms_ingest.parse_file = slow_parse(20)
        result = {}

        def run_load():
            local = db.connect()
            try:
                result["total"] = pms_ingest.load_file(local, "fake.xlsx", "2026-12-05", chunk=7)
            finally:
                local.close()

        thread = threading.Thread(target=run_load)
        thread.start()

        # 解析阶段（约 20*0.04=0.8s）不应占写锁：另一个连接应当立刻写成功
        time.sleep(0.2)
        other = sqlite3.connect(db_path, timeout=2, isolation_level=None)
        started = time.time()
        other.execute("BEGIN IMMEDIATE")
        other.execute("INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('probe_write', '1')")
        other.execute("COMMIT")
        wait = time.time() - started
        other.close()
        thread.join(30)

        check("解析期间其它连接可写（不占写锁）", wait < 1.0, round(wait, 2))
        check("替换在解析后完成", thread.is_alive() is False and result.get("total") == 20, result)
        check("pms_line 已灌满",
              conn.execute("SELECT COUNT(*) FROM pms_line").fetchone()[0] == 20)
        meta = dict(conn.execute("SELECT k, v FROM pms_meta").fetchall())
        check("pms_meta export_date 已写", meta.get("export_date") == "2026-12-05", meta.get("export_date"))
        check("pms_meta line_count 已写", meta.get("line_count") == "20", meta.get("line_count"))
        check("其它连接的写入被保留", meta.get("probe_write") == "1", meta.get("probe_write"))
        check("暂存文件已清理", not glob.glob(os.path.join(scratch, "pms_stage_*.jsonl")))

        # 解析中断：事务未开始，旧数据与 meta 必须原样保留
        pms_ingest.parse_file = slow_parse(20, delay=0.002, fail_after=5)
        try:
            pms_ingest.load_file(conn, "fake.xlsx", "2026-12-06", chunk=7)
            check("解析中断会抛错", False)
        except ValueError:
            check("解析中断会抛错", True)
        check("失败后 pms_line 保持旧快照",
              conn.execute("SELECT COUNT(*) FROM pms_line").fetchone()[0] == 20)
        meta_after = dict(conn.execute("SELECT k, v FROM pms_meta").fetchall())
        check("失败后 export_date 未变", meta_after.get("export_date") == "2026-12-05")
        check("失败后暂存文件也清理", not glob.glob(os.path.join(scratch, "pms_stage_*.jsonl")))
    finally:
        pms_ingest.parse_file = original_parse
        conn.close()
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
