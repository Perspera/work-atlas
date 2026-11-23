# -*- coding: utf-8 -*-
"""完成率 KPI 的预计完成时间（completion_eta）口径。

用法：
    python tools/tests/test_completion_eta.py
"""
import os
import sqlite3
import sys
import tempfile
import shutil
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []
BIZ = db.today_str()


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def _conn(tmp):
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, carrier_override) VALUES(?,?,?)",
        (BIZ, "W1", "线路A"),
    )
    return conn


def _line(conn, wms, group, pick="", check="", out="", warehouse="WH1"):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, warehouse, "
        "pick_time, check_time, out_time, amount) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (BIZ, "W1", wms, "1", group, warehouse, pick, check, out, 10),
    )


def main():
    tmp = tempfile.mkdtemp(prefix="eta_test_")
    try:
        conn = _conn(tmp)
        for i in range(10):
            _line(conn, "M%d" % i, "G1",
                  pick=(BIZ + " 08:00:00") if i < 4 else "",
                  check=(BIZ + " 08:30:00") if i < 2 else "",
                  out=(BIZ + " 09:00:00") if i == 2 else "")

        now = datetime.strptime(BIZ + " 09:00:00", "%Y-%m-%d %H:%M:%S")
        eta = rules.completion_eta(conn, BIZ, None, "pick", now=now)
        check("拣货：剩余 6 行", eta["remaining"] == 6, eta)
        check("拣货：按首条 08:00 均速估算为 10:30", eta["eta"] == "10:30", eta)
        check("拣货：速率 4 行/小时", eta["rate_per_hour"] == 4.0, eta)

        check_eta = rules.completion_eta(conn, BIZ, None, "check", now=now)
        check("复核：已复核=check_time 或 out_time", check_eta["remaining"] == 7, check_eta)
        check("复核：预计完成时间晚于当前", check_eta["eta"] > "09:00", check_eta)

        # 跨天作业：波次里包含前一天完成的行时，均速只按今天完成的行算；
        # 否则隔夜时间会被当成作业时长，预计完成时间被推到次日甚至两天后。
        tmp5 = tempfile.mkdtemp(prefix="eta_carryover_")
        try:
            conn5 = _conn(tmp5)
            prev_day = (datetime.strptime(BIZ, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            for i in range(10):
                _line(conn5, "K%d" % i, "G1",
                      pick=(prev_day + " 13:00:00") if i < 4 else (BIZ + " 08:00:00") if i == 4 else "",
                      check=(prev_day + " 13:30:00") if i < 4 else (BIZ + " 08:30:00") if i < 6 else "")
            carry_pick = rules.completion_eta(conn5, BIZ, None, "pick", now=now)
            check("跨天补拣：剩余仍按全量行算", carry_pick["remaining"] == 5, carry_pick)
            check("跨天补拣：均速只算今天完成的行", carry_pick["rate_per_hour"] == 1.0, carry_pick)
            check("跨天补拣：不再被推到次日", carry_pick["eta"] == "15:00", carry_pick)

            carry_check = rules.completion_eta(conn5, BIZ, None, "check", now=now)
            check("跨天补复核：剩余仍按全量行算", carry_check["remaining"] == 4, carry_check)
            check("跨天补复核：均速只算今天完成的行", carry_check["rate_per_hour"] == 4.0, carry_check)
            check("跨天补复核：当天 10:00 完成", carry_check["eta"] == "10:00", carry_check)
        finally:
            shutil.rmtree(tmp5, ignore_errors=True)

        # 休息时段（默认 12:00-13:00）不计入已作业时长，预计时间也要跳过未到的午休
        tmp2 = tempfile.mkdtemp(prefix="eta_break_past_")
        tmp3 = tempfile.mkdtemp(prefix="eta_break_ahead_")
        tmp4 = tempfile.mkdtemp(prefix="eta_break_inside_")
        try:
            conn2 = _conn(tmp2)
            for i in range(10):
                _line(conn2, "B%d" % i, "G1", pick=(BIZ + " 10:00:00") if i < 4 else "")
            past = rules.completion_eta(
                conn2, BIZ, None, "pick",
                now=datetime.strptime(BIZ + " 12:30:00", "%Y-%m-%d %H:%M:%S"))
            check("已发生的午休不计入已作业时长", past["rate_per_hour"] == 2.0, past)
            check("当前正处于午休：从 13:00 起算，预计 16:00", past["eta"] == "16:00", past)

            conn3 = _conn(tmp3)
            for i in range(10):
                _line(conn3, "C%d" % i, "G1", pick=(BIZ + " 11:00:00") if i < 4 else "")
            ahead = rules.completion_eta(
                conn3, BIZ, None, "pick",
                now=datetime.strptime(BIZ + " 11:50:00", "%Y-%m-%d %H:%M:%S"))
            check("跨过尚未开始的午休，预计 14:05", ahead["eta"] == "14:05", ahead)

            conn4 = _conn(tmp4)
            for i in range(10):
                _line(conn4, "D%d" % i, "G1", pick=(BIZ + " 12:10:00") if i < 4 else "")
            inside = rules.completion_eta(
                conn4, BIZ, None, "pick",
                now=datetime.strptime(BIZ + " 12:20:00", "%Y-%m-%d %H:%M:%S"))
            check("全部作业都发生在午休内：给「—」", inside["eta"] == "—", inside)
        finally:
            for path in (tmp2, tmp3, tmp4):
                shutil.rmtree(path, ignore_errors=True)

        early = rules.completion_eta(conn, BIZ, None, "pick",
                                     now=datetime.strptime(BIZ + " 08:03:00", "%Y-%m-%d %H:%M:%S"))
        check("开工不足 5 分钟给「—」", early["eta"] == "—", early)

        yesterday = (datetime.strptime(BIZ, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        check("非当天不计算", rules.completion_eta(conn, yesterday, None, "pick", now=now) is None)

        for i in range(4, 10):
            conn.execute("UPDATE ship_lines SET pick_time=? WHERE wms_no=?", (BIZ + " 08:10:00", "M%d" % i))
        done = rules.completion_eta(conn, BIZ, None, "pick", now=now)
        check("全部拣完显示已完成", done["eta"] == "已完成" and done["remaining"] == 0, done)

        empty = tempfile.mkdtemp(prefix="eta_empty_")
        try:
            conn2 = sqlite3.connect(os.path.join(empty, "dashboard.db"), timeout=20, isolation_level=None)
            conn2.row_factory = sqlite3.Row
            conn2.executescript(db.SCHEMA)
            db._migrate(conn2)
            db.ensure_views(conn2)
            check("无数据返回「—」", rules.completion_eta(conn2, BIZ, None, "pick", now=now)["eta"] == "—")
            conn2.close()
        finally:
            shutil.rmtree(empty, ignore_errors=True)

        if FAILS:
            print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
            return 1
        print("\n全部通过。")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
