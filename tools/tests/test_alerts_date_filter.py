# -*- coding: utf-8 -*-
"""预警消息按业务日过滤：页面只看当天，未读总数仍按全量统计。

用法：
    python tools/tests/test_alerts_date_filter.py
"""
import os
import sqlite3
import sys
import tempfile
import shutil

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import alerts  # noqa: E402

FAILS = []
USER = 7


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _insert(conn, biz_date, title, read=False, dedupe=None):
    conn.execute(
        "INSERT INTO notifications(user_id, kind, level, biz_date, route, title, body, "
        "created_at, read_at, dedupe_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (USER, "route_overdue", "danger", biz_date, "线路A", title, "", biz_date + " 10:00:00",
         biz_date + " 11:00:00" if read else None, dedupe),
    )


def main():
    tmp = tempfile.mkdtemp(prefix="alerts_date_test_")
    try:
        conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA)
        db._migrate(conn)

        _insert(conn, "2099-01-01", "昨天-未读", dedupe="d1")
        _insert(conn, "2099-01-02", "今天-未读", dedupe="d2")
        _insert(conn, "2099-01-02", "今天-已读", read=True, dedupe="d3")

        rows = alerts.list_notifications(conn, USER, biz_date="2099-01-02")
        check("只返回当天消息", [r["title"] for r in rows] == ["今天-已读", "今天-未读"],
              [r["title"] for r in rows])
        check("当天未读数", alerts.unread_count(conn, USER, biz_date="2099-01-02") == 1,
              alerts.unread_count(conn, USER, biz_date="2099-01-02"))
        check("全局未读数不受日期影响", alerts.unread_count(conn, USER) == 2,
              alerts.unread_count(conn, USER))
        check("不传日期仍返回全部", len(alerts.list_notifications(conn, USER)) == 3,
              len(alerts.list_notifications(conn, USER)))

        if FAILS:
            print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
            return 1
        print("\n全部通过。")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
