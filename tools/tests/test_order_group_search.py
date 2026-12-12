# -*- coding: utf-8 -*-
"""订单组筛选单元测试：波次号/承运商线路/区域按模糊匹配（实时与存档口径）。

用法：
    python tools/tests/test_order_group_search.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []
DAY = "2099-01-02"


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _fresh_db():
    tmp = tempfile.mkdtemp(prefix="group_search_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    return conn


def _line(conn, wave, group, dealer):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
        "zone, doc_type, qty, amount, status) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (DAY, wave, "WMS-%s" % group, "1", group, dealer, "C", "普通出库", 1, 100, "已发运"),
    )


def _register(conn, wave):
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, created_at) VALUES(?,?,?)",
        (DAY, wave, "2099-01-02 09:00:00"),
    )


def _archive(conn, seq, group, wave, region, route):
    conn.execute(
        "INSERT INTO daily_archive(biz_date, seq, group_no, wave_no, dealer_short, lines, amount, "
        "zone, doc_type, freight_free, region, route, tms_status, assignee, note, included, archived_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (DAY, seq, group, wave, "经销商-%s" % group, 1, 100, "C", "普通出库", "否",
         region, route, "已发运", "张三", "", 1, "2099-01-02 23:00:00"),
    )


def main():
    conn = _fresh_db()
    _line(conn, "WAVE-AAA", "G-1", "华东经销商全称")
    _line(conn, "WAVE-AAA", "G-2", "华东经销商全称")
    _line(conn, "WAVE-AAA2", "G-3", "华东经销商全称")
    _line(conn, "WAVE-BBB", "G-4", "华南经销商全称")
    for wave in ("WAVE-AAA", "WAVE-AAA2", "WAVE-BBB"):
        _register(conn, wave)
    conn.execute("INSERT INTO dealer_map(full_name, short_name, region, route, updated_at) VALUES(?,?,?,?,?)",
                 ("华东经销商全称", "华东经销商", "华东", "顺丰速运", "2099-01-02 09:00:00"))
    conn.execute("INSERT INTO dealer_map(full_name, short_name, region, route, updated_at) VALUES(?,?,?,?,?)",
                 ("华南经销商全称", "华南经销商", "华南", "德邦", "2099-01-02 09:00:00"))
    db.ensure_views(conn)

    def total(**kw):
        return rules.order_groups(conn, DAY, mode="live", **kw)["total"]

    check("不筛选时返回全部订单组", total() == 4, total())
    check("波次号精确匹配（单值）", total(wave="WAVE-AAA") == 2, total(wave="WAVE-AAA"))
    check("波次号多选（逗号分隔）", total(wave="WAVE-AAA,WAVE-BBB") == 3,
          total(wave="WAVE-AAA,WAVE-BBB"))
    check("波次号多选忽略空格与空项", total(wave=" WAVE-AAA , , WAVE-BBB ,") == 3,
          total(wave=" WAVE-AAA , , WAVE-BBB ,"))
    check("波次号多选含不存在的波次", total(wave="WAVE-AAA,NOPE") == 2,
          total(wave="WAVE-AAA,NOPE"))
    check("波次号多选不匹配前缀", total(wave="WAVE-AAA2,WAVE-BBB") == 2,
          total(wave="WAVE-AAA2,WAVE-BBB"))
    check("波次号无匹配返回 0", total(wave="ZZZ") == 0, total(wave="ZZZ"))
    check("承运商线路模糊匹配", total(route="顺丰") == 3, total(route="顺丰"))
    check("区域模糊匹配（单字）", total(region="华") == 4, total(region="华"))
    check("多个条件同时生效", total(wave="WAVE-AAA", route="顺丰", region="东") == 2,
          total(wave="WAVE-AAA", route="顺丰", region="东"))
    check("关键字仍覆盖经销商简称", total(q="华东") == 3, total(q="华东"))
    check("承运商精确多选（列表）", total(route=["顺丰速运"]) == 3, total(route=["顺丰速运"]))
    check("区域精确多选（列表）", total(region=["华东", "华南"]) == 4, total(region=["华东", "华南"]))

    _archive(conn, 1, "A-1", "WAVE-AAA", "华东", "顺丰速运")
    _archive(conn, 2, "A-2", "WAVE-BBB", "华南", "德邦")

    def arc(**kw):
        args = dict(wave="", route="", region="", q="", included="all", sort="seq", page=1, size=100, offset=0)
        args.update(kw)
        return rules._order_groups_archive(conn, DAY, True, **args)["total"]

    check("存档口径：不筛选返回全部", arc() == 2, arc())
    check("存档口径：波次号精确匹配", arc(wave="WAVE-AAA") == 1, arc(wave="WAVE-AAA"))
    check("存档口径：波次号多选", arc(wave="WAVE-AAA,WAVE-BBB") == 2,
          arc(wave="WAVE-AAA,WAVE-BBB"))
    check("存档口径：线路模糊匹配", arc(route="顺丰") == 1, arc(route="顺丰"))
    check("存档口径：区域模糊匹配", arc(region="华") == 2, arc(region="华"))
    check("存档口径：无匹配返回 0", arc(region="西南") == 0, arc(region="西南"))
    check("存档口径：承运商多选（列表）", arc(route=["顺丰速运"]) == 1, arc(route=["顺丰速运"]))
    check("存档口径：区域多选（列表）", arc(region=["华东", "华南"]) == 2, arc(region=["华东", "华南"]))

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
