# -*- coding: utf-8 -*-
"""订单组覆盖单元测试：经销商名称 / 行数 / 金额的人工覆盖。

覆盖点：
- 老库升级能补出 dealer_override / lines_override / amount_override 三列；
- 台账、KPI、单量表都按覆盖值取「已登记」口径；
- 行数改小后，完成率不会超过 100%、待出库不会为负；
- 存档快照落的是覆盖后的值；
- 经销商覆盖在行级事实（BASE_LINES）里同样生效。

用法：
    python tools/tests/test_order_overrides.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.archives import archive  # noqa: E402
from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []
DAY = "2099-01-02"
WAVE = "WAVE-OV-1"
GROUP = "GROUP-OV-1"
DEALER = "测试经销商全称"


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _insert_line(conn, no, amount, picked=False):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
        "zone, doc_type, qty, amount, status, pick_time, check_time, out_time) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            DAY, WAVE, "WMS-OV-%s" % no, str(no), GROUP, DEALER,
            "C", "普通出库", 1, amount, "已发运",
            "2099-01-02 09:0%s:00" % no if picked else None,
            "2099-01-02 10:0%s:00" % no if picked else None,
            "2099-01-02 11:0%s:00" % no if picked else None,
        ),
    )


def main():
    src = os.path.join(BASE, "data", "dashboard.db")
    if not os.path.exists(src):
        print("缺少 data/dashboard.db，跳过（首次启动服务后本测试才有意义）。")
        return 0
    tmp = tempfile.mkdtemp(prefix="override_test_")
    dst = os.path.join(tmp, "dashboard.db")
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(src + suffix):
            shutil.copy2(src + suffix, dst + suffix)
    conn = sqlite3.connect(dst, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        # 老库升级：补三列（幂等）
        db._migrate(conn)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(order_overrides)")}
        check("老库补出经销商/行数/金额覆盖列",
              {"dealer_override", "lines_override", "amount_override"} <= cols, str(sorted(cols)))

        now = db.now_str()
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, created_by, created_at, updated_by, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (DAY, WAVE, 1, now, 1, now),
        )
        _insert_line(conn, 1, 100.0, picked=True)
        _insert_line(conn, 2, 200.0, picked=True)
        _insert_line(conn, 3, 50.0, picked=False)

        data = rules.order_groups(conn, DAY, None, True, included="all", page=1, size=100)
        row = data["rows"][0]
        check("默认经销商取源数据", row["dealer"] == DEALER, row["dealer"])
        check("默认行数按发运表", row["lines"] == 3, row["lines"])
        check("默认金额按发运表", abs(row["amount"] - 350.0) < 0.001, row["amount"])
        check("默认回填覆盖字段为空",
              row["dealer_override"] is None and row["lines_override"] is None
              and row["amount_override"] is None,
              str((row["dealer_override"], row["lines_override"], row["amount_override"])))

        conn.execute(
            "INSERT INTO order_overrides(biz_date, group_no, dealer_override, lines_override, "
            "amount_override, include_flag, updated_by, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (DAY, GROUP, "金鑫实业（改）", 5, 999.99, 1, 1, now),
        )
        data = rules.order_groups(conn, DAY, None, True, included="all", page=1, size=100)
        row = data["rows"][0]
        check("台账经销商按覆盖值", row["dealer"] == "金鑫实业（改）", row["dealer"])
        check("台账行数按覆盖值", row["lines"] == 5, row["lines"])
        check("台账金额按覆盖值", abs(row["amount"] - 999.99) < 0.001, row["amount"])
        check("台账回填原始覆盖值",
              row["dealer_override"] == "金鑫实业（改）" and row["lines_override"] == 5
              and abs(row["amount_override"] - 999.99) < 0.001,
              str((row["dealer_override"], row["lines_override"], row["amount_override"])))
        check("台账合计按覆盖值",
              data["summary"]["lines"] == 5 and abs(data["summary"]["amount"] - 999.99) < 0.001,
              str(data["summary"]))
        check("组件筛选（按经销商）命中覆盖名",
              rules.order_groups(conn, DAY, None, True, q="金鑫", included="all")["total"] == 1,
              "q=金鑫")

        # 移出订单组后，页面 KPI 用「已登记口径」，应立即不再计入该组。
        conn.execute(
            "UPDATE order_overrides SET include_flag=0 WHERE biz_date=? AND group_no=?",
            (DAY, GROUP),
        )
        data = rules.order_groups(conn, DAY, None, True, included="all", page=1, size=100)
        check("移出后台账全部视图仍能看到该组", data["total"] == 1, str(data["total"]))
        check("移出后 KPI 订单组归零", data["summary"]["groups"] == 0, str(data["summary"]))
        check("移出后 KPI 行数归零", data["summary"]["lines"] == 0, str(data["summary"]))
        check("移出后 KPI 金额归零",
              abs(data["summary"]["amount"]) < 0.001, str(data["summary"]))
        conn.execute(
            "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
            "zone, doc_type, qty, amount, status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (DAY, WAVE, "WMS-OV-NEW", "99", "GROUP-OV-2", DEALER, "C", "普通出库", 1, 10.0, "已发运"),
        )
        data = rules.order_groups(conn, DAY, None, True, included="0", page=1, size=100)
        check("只看已移出时 KPI 仍按计入合计（不含已移出组）",
              data["summary"]["groups"] == 1 and data["summary"]["lines"] == 1
              and abs(data["summary"]["amount"] - 10.0) < 0.001,
              str(data["summary"]))
        conn.execute("DELETE FROM ship_lines WHERE wms_no='WMS-OV-NEW'")
        conn.execute(
            "UPDATE order_overrides SET include_flag=1 WHERE biz_date=? AND group_no=?",
            (DAY, GROUP),
        )

        line_sql, lp = rules.lines_sql(conn, DAY, None)
        dealers = {
            r["dealer_short"]
            for r in conn.execute("SELECT DISTINCT dealer_short FROM (%s) f" % line_sql, lp)
        }
        check("行级事实也使用覆盖后的经销商", dealers == {"金鑫实业（改）"}, str(dealers))

        k = rules.kpi(conn, DAY, None, True)
        check("KPI 行数按覆盖值", k["lines"] == 5, k["lines"])
        check("KPI 金额按覆盖值", abs(k["amount"] - 999.99) < 0.001, k["amount"])
        check("完成率不超过 100%", 0.0 <= k["out_rate"] <= 1.0, k["out_rate"])
        check("待出库不为负", k["pending"] >= 0, k["pending"])

        # 行数改到比已出库还小：完成率封顶、待出库归零
        conn.execute(
            "UPDATE order_overrides SET lines_override=1, amount_override=12.5 WHERE biz_date=? AND group_no=?",
            (DAY, GROUP),
        )
        k = rules.kpi(conn, DAY, None, True)
        check("行数小于已出库时完成率封顶 100%", k["out_rate"] == 1.0, k["out_rate"])
        check("行数小于已出库时待出库为 0", k["pending"] == 0, k["pending"])
        detail = rules.order_groups(conn, DAY, None, True, included="all", page=1, size=100)["rows"][0]
        check("台账行进度不超 100%", 0.0 <= detail["progress"] <= 1.0, detail["progress"])

        matrix = rules.summary_matrix(conn, DAY, None, True)
        check("单量表行数按覆盖值", matrix["totals"]["lines"] == 1, str(matrix["totals"]))
        expected_wan = round(12.5 / 10000.0, 2)
        check("单量表金额按覆盖值",
              abs(matrix["totals"]["amount"] - expected_wan) < 1e-9, str(matrix["totals"]))

        saved = archive.snapshot(conn, DAY, {"id": 1}, force=True)
        check("覆盖后可存档", saved.get("ok") and saved.get("count") == 1, str(saved))
        archived = rules.order_groups(conn, DAY, None, True, mode="archive", included="all",
                                      page=1, size=100)["rows"][0]
        check("存档快照落覆盖后的经销商", archived["dealer"] == "金鑫实业（改）", archived["dealer"])
        check("存档快照落覆盖后的行数", archived["lines"] == 1, archived["lines"])
        check("存档快照落覆盖后的金额", abs(archived["amount"] - 12.5) < 0.001, archived["amount"])

        print("")
        if FAILS:
            print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
            return 1
        print("全部通过。")
        return 0
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
