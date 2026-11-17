# -*- coding: utf-8 -*-
"""波次承运商覆盖单元测试：空串不能顶掉经销商线路映射。

背景（线上事故）：波次登记页编辑弹窗恒提交字符串，留空时落库 ''；
COALESCE 里空串不是 NULL，于是 BASE_LINES 的 route/assignee 都取了 ''，
订单组台账「承运商」列整列显示「未映射」。

覆盖点：
- wave_registry.carrier_override 为空串/空白时，route 回落经销商映射、assignee 回落 TMS；
- 调拨出库行在同样情况下回落「顺丰速运」；
- carrier_override 有值时仍覆盖经销商映射；
- order_overrides 的 route/assign 覆盖字段为空白时同样不生效；
- API 侧 _clean_text 把空白文本归一成 NULL（写入不再产生空串）。

用法：
    python tools/tests/test_wave_carrier_override.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []
DAY = "2099-02-01"
WAVE = "WAVE-CARR-1"
GROUP = "GROUP-CARR-1"
DEALER = "测试承运商经销商全称"
DEALER_ROUTE = "安得智联"
DEALER_REGION = "皖北"


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _insert_line(conn, no, doc_type="普通出库", group_no=GROUP):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
        "zone, doc_type, qty, amount, status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (DAY, WAVE, "WMS-CARR-%s" % no, str(no), group_no, DEALER, "C", doc_type, 1, 100.0, "已发运"),
    )


def _route_of(conn, group_no=GROUP):
    data = rules.order_groups(conn, DAY, None, True, included="all", page=1, size=100)
    for row in data["rows"]:
        if row["group_no"] == group_no:
            return row["route"], row["assignee"]
    return None, None


def main():
    src = os.path.join(BASE, "data", "dashboard.db")
    if not os.path.exists(src):
        print("缺少 data/dashboard.db，跳过（首次启动服务后本测试才有意义）。")
        return 0
    tmp = tempfile.mkdtemp(prefix="carrier_override_test_")
    dst = os.path.join(tmp, "dashboard.db")
    shutil.copy2(src, dst)
    conn = sqlite3.connect(dst, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        db._migrate(conn)
        now = db.now_str()
        conn.execute("DELETE FROM ship_lines WHERE order_date=?", (DAY,))
        conn.execute("DELETE FROM wave_registry WHERE biz_date=?", (DAY,))
        conn.execute("DELETE FROM order_overrides WHERE biz_date=?", (DAY,))
        conn.execute("DELETE FROM tms_status WHERE wave_no=?", (WAVE,))
        conn.execute("DELETE FROM dealer_lookup WHERE key=?", (DEALER,))

        conn.execute(
            "INSERT INTO dealer_lookup(key, short_name, region, route) VALUES(?,?,?,?)",
            (DEALER, "测试承运商", DEALER_REGION, DEALER_ROUTE),
        )
        conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, created_by, created_at, updated_by, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (DAY, WAVE, 1, now, 1, now),
        )
        conn.execute(
            "INSERT INTO tms_status(wave_no, status, carrier, group_no, imported_at) VALUES(?,?,?,?,?)",
            (WAVE, "已签收", "TMS承运商", GROUP, now),
        )
        _insert_line(conn, 1)

        # 1) 正常：无覆盖 → 经销商映射 / TMS 承运商
        route, assignee = _route_of(conn)
        check("无覆盖时承运商取经销商映射", route == DEALER_ROUTE, route)
        check("无覆盖时指派取 TMS 承运商", assignee == "TMS承运商", assignee)

        # 2) 事故现场：历史脏数据 carrier_override=''
        for dirty in ("", "   "):
            conn.execute(
                "UPDATE wave_registry SET carrier_override=? WHERE biz_date=? AND wave_no=?",
                (dirty, DAY, WAVE),
            )
            route, assignee = _route_of(conn)
            check("空串/空白覆盖不顶掉经销商映射 (%r)" % dirty, route == DEALER_ROUTE, route)
            check("空串/空白覆盖不顶掉 TMS 指派 (%r)" % dirty, assignee == "TMS承运商", assignee)

        # 3) 有值仍覆盖
        conn.execute(
            "UPDATE wave_registry SET carrier_override=? WHERE biz_date=? AND wave_no=?",
            ("  顺丰速运  ", DAY, WAVE),
        )
        route, assignee = _route_of(conn)
        check("有值覆盖生效且去空白", route == "顺丰速运", route)
        check("有值覆盖同时作用于指派", assignee == "顺丰速运", assignee)

        # 4) 调拨出库 + 空串覆盖 → 顺丰速运
        conn.execute(
            "UPDATE wave_registry SET carrier_override='' WHERE biz_date=? AND wave_no=?", (DAY, WAVE)
        )
        conn.execute("DELETE FROM ship_lines WHERE order_date=?", (DAY,))
        _insert_line(conn, 2, doc_type="调拨出库")
        route, _assignee = _route_of(conn)
        check("调拨出库空串覆盖回落顺丰速运", route == "顺丰速运", route)

        # 5) order_overrides 空白覆盖同样不生效
        conn.execute("DELETE FROM ship_lines WHERE order_date=?", (DAY,))
        _insert_line(conn, 3)
        conn.execute(
            "INSERT INTO order_overrides(biz_date, group_no, route_override, assign_override, "
            "include_flag, updated_by, updated_at) VALUES(?,?,?,?,?,?,?)",
            (DAY, GROUP, "  ", "", 1, 1, now),
        )
        route, assignee = _route_of(conn)
        check("订单组空白线路覆盖不生效", route == DEALER_ROUTE, route)
        check("订单组空白指派覆盖不生效", assignee == "TMS承运商", assignee)

        # 6) API 文本归一化
        sys.path.insert(0, BASE)
        from api.data_mixin import _clean_text
        check("空串归一为 NULL", _clean_text("") is None, "''")
        check("纯空白归一为 NULL", _clean_text("  \t ") is None, "空白")
        check("None 保持 NULL", _clean_text(None) is None, "None")
        check("有值去首尾空白", _clean_text("  顺丰速运 ") == "顺丰速运", _clean_text(" 顺丰速运 "))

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
