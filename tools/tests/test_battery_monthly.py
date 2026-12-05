# -*- coding: utf-8 -*-
"""动力电池月度统计：历史导入、实时去重、月份透视、导出。"""
import os
import shutil
import sys
import tempfile
from datetime import date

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

        # 加权月均：近 6 个月、权重 1..k、当月按覆盖天数折算
        month_end = date(2026, 11, 30)
        avg_data = battery.monthly_table(conn, today=month_end)
        avg_rows = {item["part_code"]: item for item in avg_data["rows"]}
        check("加权月均 E1 = 3.83", round(avg_rows["E1"]["avg"], 2) == 3.83, str(avg_rows["E1"]["avg"]))
        check("加权月均 E2 = 1.17", round(avg_rows["E2"]["avg"], 2) == 1.17, str(avg_rows["E2"]["avg"]))
        check("加权月均合计 = 5.0", round(avg_data["avg_total"], 2) == 5.0, str(avg_data["avg_total"]))
        check("参与加权月份 = 全部 3 个月", avg_data["avg_months"] == data["months"], str(avg_data["avg_months"]))

        partial = battery.monthly_table(conn, "2026-11", "2026-11", today=date(2026, 11, 15))
        partial_rows = {item["part_code"]: item for item in partial["rows"]}
        check("当月按 15/30 天折算后 E1 月均 = 10.0",
              round(partial_rows["E1"]["avg"], 2) == 10.0, str(partial_rows["E1"]["avg"]))
        check("当月窗口内无数据的编码不出现在结果里", "E2" not in partial_rows, str(sorted(partial_rows)))

        series = battery.monthly_series(conn, "E1", today=date(2026, 12, 5))
        check("折线：近 12 个月窗口", len(series["months"]) == 12
              and series["months"][0] == "2026-01" and series["months"][-1] == "2026-12",
              str(series["months"]))
        check("折线：窗口内数值", series["values"][9] == 4 and series["values"][10] == 5
              and series["total"] == 9, str(series["values"]))
        check("折线：加权月均 1.95", round(series["avg"], 2) == 1.95, str(series["avg"]))
        check("折线：峰值 2026-11 / 5",
              (series["peak_month"], series["peak_qty"]) == ("2026-11", 5), str(series))

        forecast = series["forecast"]
        check("预测：预测值为非负整数且样本不足时标记回退",
              len(forecast["values"]) == 3
              and all(isinstance(value, int) and value >= 0 for value in forecast["values"])
              and forecast["fallback"] is True, str(forecast))
        check("预测：回测线与窗口等长（12 个月）",
              len(forecast["backtest"]) == 12, str(forecast["backtest"]))
        check("预测：E1 当月也补一个整数点", forecast["current"]["month"] == "2026-12"
              and isinstance(forecast["current"]["value"], int), str(forecast["current"]))

        series_e2 = battery.monthly_series(conn, "E2", today=date(2026, 12, 5))
        check("折线：E2 窗口内 10 月=1、合计 1",
              len(series_e2["months"]) == 12 and series_e2["values"][9] == 1
              and series_e2["total"] == 1, str(series_e2))

        empty_series = battery.monthly_series(conn, "NOPE", today=date(2026, 12, 5))
        check("未知编码：12 个 0 且无预测", len(empty_series["months"]) == 12
              and empty_series["total"] == 0 and empty_series["avg"] == 0
              and empty_series["forecast"]["months"] == [], str(empty_series))

        # 预测：完美线性 10,20,…,120（到当月）→ 未来 130/140/150，回测 MAE = 0
        linear_today = date(2027, 1, 15)
        linear_window = battery._series_window(linear_today)
        linear_history = [(month, float((index + 1) * 10))
                          for index, month in enumerate(linear_window)]
        linear = battery.forecast_sales(linear_history, today=linear_today)
        check("线性预测 130/140/150", linear["values"] == [130, 140, 150], str(linear["values"]))
        check("线性回测 MAE=0 选中线性类方法",
              linear["method_key"] in ("weighted_linear", "linear")
              and linear["accuracy"]["mae"] == 0, str(linear))
        check("当月也有一个整数预测点", linear["current"] == {"month": "2027-01", "value": 120},
              str(linear["current"]))

        # 预测：两年同月同值 → 同比法 MAE=0，未来取上一年同月
        seasonal_history = []
        for year in (2025, 2026):
            for index in range(12):
                seasonal_history.append(("%04d-%02d" % (year, index + 1), float((index + 1) * 10)))
        seasonal = battery.forecast_sales(seasonal_history, today=date(2026, 12, 5))
        check("同比法 MAE=0 被选中", seasonal["method_key"] == "seasonal"
              and seasonal["accuracy"]["mae"] == 0, str(seasonal))
        check("同比法未来三个月 = 上一年同月",
              seasonal["values"] == [10, 20, 30], str(seasonal["values"]))
        check("同比法当月预测 = 上一年当月",
              seasonal["current"] == {"month": "2026-12", "value": 120}, str(seasonal["current"]))

        thin = battery.forecast_sales([("2026-11", 5.0)], today=date(2026, 12, 5))
        check("单月数据：回退上一月延续并标记回退",
              thin["values"] == [5, 5, 5] and thin["method_key"] == "last"
              and thin["fallback"] is True, str(thin))

        check("预测值四舍五入成非负整数",
              battery._round_int(4.5) == 5 and battery._round_int(5.49) == 5
              and battery._round_int(-1) == 0, "")

        header, export_rows = battery.export_monthly(conn)
        check("导出表头含月均（加权）", "月均（加权）" in header and header[-1] == "合计", str(header))
        check("导出表头列数 = 2 + 月份 + 2", len(header) == 2 + len(data["months"]) + 2, str(header))
        check("导出末行为合计且含月均", export_rows and export_rows[-1][0] == "合计"
              and export_rows[-1][-1] == 15 and export_rows[-1][-2] == 5.0,
              str(export_rows[-1] if export_rows else None))

        filled = battery.monthly_table(conn, "2026-01", "2026-12")
        check("指定范围零填充 12 个月", len(filled["months"]) == 12, len(filled["months"]))
        check("范围外月份不出现", "2024-06" not in filled["months"], str(filled["months"]))
        only = battery.monthly_table(conn, q="E2")
        check("关键字过滤编码", [item["part_code"] for item in only["rows"]] == ["E2"],
              str([item["part_code"] for item in only["rows"]]))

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
