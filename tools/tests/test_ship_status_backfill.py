# -*- coding: utf-8 -*-
"""发运单头终态/明细未作业状态回填测试（临时 SQLite，不联网、不写生产库）。"""
import datetime as dt
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.dm_sync import backfill_ship_status as backfill  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print("OK   " + name)
    else:
        FAILED += 1
        print("FAIL " + name + ((" :: " + str(detail)) if detail else ""))


def make_db(path):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE data_versions (scope_key TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1, updated_at TEXT);
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, user_id INTEGER,
                                username TEXT, ip TEXT, action TEXT, target TEXT, detail TEXT);
        CREATE TABLE ship_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            warehouse_code TEXT, wms_no TEXT, line_no TEXT, status TEXT, order_date TEXT
        );
        INSERT INTO meta(key, value) VALUES('data_version', '1');
        INSERT INTO ship_lines(warehouse_code, wms_no, line_no, status, order_date) VALUES
            ('WMWHSE1', 'S1', 'L1', '外部创建', '2026-11-01'),
            ('WMWHSE1', 'S1', 'L2', '已全部发运', '2026-11-01'),
            ('WMWHSE1', 'S2', 'L1', '未开始', '2026-11-02'),
            ('WMWHSE2', 'S4', 'L1', '已发放', '2026-12-01'),
            ('WMWHSE2', 'S5', 'L1', '关闭', '2026-12-01');
        """
    )
    conn.commit()
    conn.close()


def read_db(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        rows = {r["wms_no"] + "/" + r["line_no"]: r["status"]
                for r in conn.execute("SELECT wms_no, line_no, status FROM ship_lines")}
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
        versions = {r["scope_key"]: r["version"]
                    for r in conn.execute("SELECT scope_key, version FROM data_versions")}
        audits = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id")]
        return rows, meta, versions, audits
    finally:
        conn.close()


def test_source_sql():
    start = dt.datetime(2026, 10, 1, 0, 0, 0)
    end = dt.datetime(2027, 1, 2, 0, 0, 0)
    sql = backfill.build_source_sql("WMSWH1", start, end)
    check("源 SQL 使用指定 schema", "WMSWH1.SODETAIL" in sql and "WMSWH1.SO " in sql)
    check("源 SQL 半开时间窗", "o.ENTRYDT >=" in sql and "o.ENTRYDT <" in sql
          and "2026-10-01 00:00:00" in sql and "2027-01-02 00:00:00" in sql)
    check("源 SQL 限定终态单头", "o.status IN ('120','125','98','99')" in sql)
    check("源 SQL 限定未作业明细", "od.status IN ('00','02','04','08','09'" in sql)
    check("源 SQL 保留任务过滤", "TD.status = 9" in sql and "OR NOT EXISTS" in sql)
    check("源 SQL 按单号+行号分组", "GROUP BY o.SONO, od.SOLINENUMBER" in sql)
    check("源 SQL 不新增报表列", "COUNT(*) OVER()" not in sql and "MAX(" in sql.upper())


class FakeClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query_direct(self, sql, ds_id, max_rows, timeout=None):
        self.calls.append((sql, ds_id, max_rows, timeout))
        return list(self.rows)


def test_fetch_slice():
    start = dt.datetime(2026, 11, 1)
    end = dt.datetime(2026, 11, 30)
    rows = [
        {"WMS_NO": "S1", "LINE_NO": "L1", "ORDER_DATE": "2026-11-01", "STATUS": "关闭"},
        {"wms_no": "S2", "line_no": "L1", "order_date": "2026-11-02", "status": "作废"},
    ]
    out = {}
    fake = FakeClient(rows)
    backfill._fetch_slice(fake, "WMSWH1", 5, start, end, out)
    check("小于满页只查询一次", len(fake.calls) == 1)
    check("单次查询限制 5000 行", fake.calls[0][2] == 5000)
    check("映射两个业务键", set(out) == {("S1", "L1"), ("S2", "L1")})
    check("映射保存单头状态", out[("S2", "L1")]["status"] == "作废")

    bad = dict(rows[0])
    bad["STATUS"] = "关闭"
    conflict_rows = [dict(rows[0]), dict(rows[0], STATUS="作废")]
    try:
        backfill._fetch_slice(FakeClient(conflict_rows), "WMSWH1", 5, start, end, {})
        check("同键不同状态被拒绝", False, "未抛错")
    except backfill.BackfillError as exc:
        check("同键不同状态被拒绝", "不同单头状态" in str(exc), exc)


def test_apply():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "ship.db")
        make_db(path)
        changes = [
            {"warehouse_code": "WMWHSE1", "wms_no": "S1", "line_no": "L1", "new_status": "关闭"},
            {"warehouse_code": "WMWHSE1", "wms_no": "S2", "line_no": "L1", "new_status": "关闭"},
            {"warehouse_code": "WMWHSE2", "wms_no": "S4", "line_no": "L1", "new_status": "关闭"},
            {"warehouse_code": "WMWHSE1", "wms_no": "S1", "line_no": "L2", "new_status": "关闭"},
            {"warehouse_code": "WMWHSE1", "wms_no": "MISSING", "line_no": "L1", "new_status": "关闭"},
        ]
        preview = backfill._apply_changes(path, changes, apply=False)
        check("dry-run 只读不改", preview["applied"] is False)
        check("dry-run 候选计数正确", preview["target_candidates"] == 3, preview)
        check("dry-run 命中键只算未作业候选", preview["matched_keys"] == 3, preview)
        check("dry-run 只更新未作业行", preview["rows_to_update"] == 3, preview)
        check("dry-run 不更新已作业行", read_db(path)[0]["S1/L2"] == "已全部发运")
        check("dry-run 不推进版本", read_db(path)[1]["data_version"] == "1")
        check("dry-run 不写审计", read_db(path)[3] == [])

        result = backfill._apply_changes(path, changes, apply=True)
        rows, meta, versions, audits = read_db(path)
        check("apply 返回 applied", result["applied"] is True)
        check("apply 更新三条状态", rows["S1/L1"] == "关闭" and rows["S2/L1"] == "关闭"
              and rows["S4/L1"] == "关闭", rows)
        check("apply 不动已全部发运行", rows["S1/L2"] == "已全部发运")
        check("apply 不动关闭行", rows["S5/L1"] == "关闭")
        check("apply 全局版本 +1", meta["data_version"] == "2", meta)
        check("apply 分仓版本各 +1", versions.get("warehouse:WMWHSE1") == 2
              and versions.get("warehouse:WMWHSE2") == 2, versions)
        check("apply 写一条审计", len(audits) == 1 and audits[0]["action"] == "ship.backfill_status", audits)
        check("审计记录行数", audits and "rows=3" in audits[0]["detail"], audits)

        again = backfill._apply_changes(path, changes, apply=True)
        rows2, meta2, versions2, audits2 = read_db(path)
        check("重复 apply 不更新行", again["rows_to_update"] == 0, again)
        check("重复 apply 不再推进版本", meta2["data_version"] == "2", meta2)
        check("重复 apply 不再写审计", len(audits2) == 1, audits2)
        check("重复 apply 状态保持不变", rows2 == rows)

        try:
            backfill._apply_changes(path, [
                {"warehouse_code": "WMWHSE1", "wms_no": "S1", "line_no": "L1", "new_status": "关闭"},
                {"warehouse_code": "WMWHSE1", "wms_no": "S1", "line_no": "L1", "new_status": "作废"},
            ], apply=False)
            check("映射同键冲突被拒绝", False, "未抛错")
        except backfill.BackfillError as exc:
            check("映射同键冲突被拒绝", "冲突" in str(exc), exc)

        try:
            backfill._apply_changes(path, [
                {"warehouse_code": "WMWHSE1", "wms_no": "S1", "line_no": "L1", "new_status": "外部创建"},
            ], apply=False)
            check("映射非单头终态被拒绝", False, "未抛错")
        except backfill.BackfillError as exc:
            check("映射非单头终态被拒绝", "不是单头终态" in str(exc), exc)


def main():
    test_source_sql()
    test_fetch_slice()
    test_apply()
    print("\n结果：PASSED=%d FAILED=%d" % (PASSED, FAILED))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
