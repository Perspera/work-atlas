# -*- coding: utf-8 -*-
"""动力电池月度统计：历史导入、实时去重、月份透视、导出。"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import battery  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def seed(conn):
    conn.execute("DELETE FROM battery_parts")
    conn.execute("DELETE FROM battery_sales_history")
    conn.execute("DELETE FROM ship_lines")
    conn.executemany(
        "INSERT INTO battery_parts(part_code, part_name, updated_at) VALUES(?,?,?)",
        [("E1", "电池编码一", "2026-11-01"), ("E2", "电池编码二", "2026-11-01")],
    )
    conn.executemany(
        "INSERT INTO ship_lines(order_date, group_no, part_code, part_name, qty, wms_no, line_no) "
        "VALUES(?,?,?,?,?,?,?)",
        [
            ("2026-11-20", "G1", "E1", "动力电池总成", 2, "W1", "1"),
            ("2026-11-21", "G2", "E1", "动力电池总成", 3, "W2", "1"),
            ("2026-10-15", "G3", "E2", "动力电池总成Ⅱ", 1, "W3", "1"),
        ],
    )
    conn.commit()


def write_history_csv(path):
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write("单号,配件偏码,配件名称,登记日期,行数,金额,经销商\n")
        fh.write("H1,E1,动力电池总成,2026-10-01,4,400.5,经销商甲\n")
        # 与实时发运同「单号+编码」：统计时必须只算实时那一份
        fh.write("G1,E1,动力电池总成,2026-11-20,2,200,经销商甲\n")
        # Excel 日期序列号 45461 = 2024-06-18
        fh.write("H2,E2,动力电池总成Ⅱ,45461,5,500,经销商乙\n")
        fh.write("H9,,动力电池总成,2026-10-02,3,300,经销商丙\n")


def main():
    tmpdir = tempfile.mkdtemp(prefix="battery_monthly_")
    csv_path = os.path.join(tmpdir, "history.csv")
    old_db = db.DB_PATH
    db.DB_PATH = os.path.join(tmpdir, "test.db")
    conn = db.connect()
    try:
        conn.executescript(db.SCHEMA)
        db._migrate(conn)
        db.ensure_views(conn)
        seed(conn)
        write_history_csv(csv_path)

        result = battery.import_history(conn, csv_path, source_name="测试")
        check("首次导入新增 3 行", result.get("inserted") == 3, str(result))
        check("缺编码的行被跳过", result.get("skipped") == 1, str(result))
        check("导入月份范围正确", (result.get("min_month"), result.get("max_month")) == ("2024-06", "2026-11"),
              str(result))
        status = battery.history_status(conn)
        check("历史状态行数/编码数", status.get("rows") == 3 and status.get("codes") == 2, str(status))
        check("登记日期序列号归一", bool(conn.execute(
            "SELECT 1 FROM battery_sales_history WHERE order_no='H2' AND reg_date='2024-06-18'").fetchone()))

        again = battery.import_history(conn, csv_path, source_name="测试")
        check("重复导入不翻倍", (again.get("inserted"), again.get("updated")) == (0, 3), str(again))
        check("重复导入后总行数不变",
              conn.execute("SELECT COUNT(*) FROM battery_sales_history").fetchone()[0] == 3)

        data = battery.monthly_table(conn)
        check("月份列升序", data["months"] == ["2024-06", "2026-10", "2026-11"], str(data["months"]))
        rows = {item["part_code"]: item for item in data["rows"]}
        check("实时+历史合计 E1 11 月=5", rows["E1"]["counts"].get("2026-11") == 5, str(rows["E1"]))
        check("历史 E1 10 月=4", rows["E1"]["counts"].get("2026-10") == 4, str(rows["E1"]))
        check("历史 E2 2024-06=5", rows["E2"]["counts"].get("2024-06") == 5, str(rows["E2"]))
        check("实时 E2 10 月=1", rows["E2"]["counts"].get("2026-10") == 1, str(rows["E2"]))
        check("合计 =15", data["grand_total"] == 15, str(data["grand_total"]))
        check("月份小计正确",
              data["month_totals"] == {"2024-06": 5, "2026-10": 5, "2026-11": 5}, str(data["month_totals"]))

        filled = battery.monthly_table(conn, "2026-01", "2026-12")
        check("指定范围零填充 12 个月", len(filled["months"]) == 12, len(filled["months"]))
        check("范围外月份不出现", "2024-06" not in filled["months"], str(filled["months"]))
        only = battery.monthly_table(conn, q="E2")
        check("关键字过滤编码", [item["part_code"] for item in only["rows"]] == ["E2"],
              str([item["part_code"] for item in only["rows"]]))

        header, export_rows = battery.export_monthly(conn)
        check("导出表头列数 = 2 + 月份 + 合计", len(header) == 2 + len(data["months"]) + 1, str(header))
        check("导出末行为合计", export_rows and export_rows[-1][0] == "合计" and export_rows[-1][-1] == 15,
              str(export_rows[-1] if export_rows else None))

        print("")
        if FAILS:
            print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
            return 1
        print("全部通过。")
        return 0
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH = old_db
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
