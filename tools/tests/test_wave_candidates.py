# -*- coding: utf-8 -*-
"""波次候选单元测试：只列有组波人、仍有未结束未出库行、不含排除库区、且从未登记过的波次。

用法：
    python tools/tests/test_wave_candidates.py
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
    tmp = tempfile.mkdtemp(prefix="wave_cand_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    db._migrate(conn)
    db.ensure_views(conn)
    return conn


def _line(conn, wave, group, person="张三", out_time=None, zone="C", amount=100, status="已发运"):
    conn.execute(
        "INSERT INTO ship_lines(order_date, wave_no, wms_no, line_no, group_no, dealer_full, "
        "zone, doc_type, qty, amount, status, out_time, wave_person) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (DAY, wave, "WMS-%s-%s" % (wave, group), "1", group, "测试经销商全称",
         zone, "普通出库", 1, amount, status, out_time, person),
    )


def main():
    conn = _fresh_db()
    # 合格波次：两条行都有组波人、都未出库
    _line(conn, "W-OK", "G-1", person="张三", amount=100)
    _line(conn, "W-OK", "G-2", person="李四", amount=200)
    # 有行缺组波人 → 排除（组波时整波写入，缺人=还没组完）
    _line(conn, "W-NOPERSON", "G-3", person="")
    _line(conn, "W-NOPERSON", "G-4", person="王五")
    # 整波全部出库 → 排除
    _line(conn, "W-OUT", "G-5", person="张三", out_time="2099-01-02 10:00:00")
    _line(conn, "W-OUT", "G-9", person="张三", out_time="2099-01-02 11:00:00")
    # 部分出库、仍有未出库行 → 保留（边拣边发的波次当天仍要能登记）
    _line(conn, "W-PART", "G-10", person="张三", amount=100, out_time="2099-01-02 09:00:00")
    _line(conn, "W-PART", "G-11", person="张三", amount=200)
    # 含排除库区 GDZZQ → 排除
    _line(conn, "W-ZONE", "G-6", person="张三", zone="GDZZQ")
    _line(conn, "W-ZONE", "G-7", person="张三", zone="C")
    # 整波全部终态：即使 out_time 为空也不再作为候选
    for idx, terminal_status in enumerate(("已全部发运", "关闭", "作废", "外部取消", "内部取消")):
        _line(conn, "W-TERM-%d" % idx, "G-T%d" % idx, person="张三", status=terminal_status)
    # 部分行终态、仍有未结束且未出库的行 → 保留，且统计整波行数
    _line(conn, "W-AMIX", "G-12", person="张三", status="关闭")
    _line(conn, "W-AMIX", "G-13", person="张三", status="已发放")
    # 终态行缺出库时间，但其他非终态行已出库 → 没有未出库的未结束行，排除
    _line(conn, "W-MIXOUT", "G-14", person="张三", status="已全部发运")
    _line(conn, "W-MIXOUT", "G-15", person="张三", status="已发放", out_time="2099-01-02 12:00:00")
    # 无波次号的行不参与
    _line(conn, "W-OK", "G-8", person="张三")  # 复用 W-OK，再次确认计数
    conn.execute("UPDATE ship_lines SET wave_no = NULL WHERE group_no = 'G-8'")

    rows = rules.wave_candidates(conn)
    waves = [row["wave_no"] for row in rows]
    check("只保留有组波人且仍有未结束未出库行、不含 GDZZQ 的波次",
          waves == ["W-PART", "W-OK", "W-AMIX"], waves)
    ok = next((row for row in rows if row["wave_no"] == "W-OK"), {})
    check("行数/订单组数/金额按波次汇总",
          ok.get("lines") == 2 and ok.get("groups") == 2 and abs(float(ok.get("amount") or 0) - 300) < 0.01,
          dict(ok))
    check("部分出库波次仍保留整波行数",
          [row["lines"] for row in rows if row["wave_no"] == "W-PART"] == [2], rows)
    check("整波全终态（即便缺 out_time）不作为候选",
          not any(w.startswith("W-TERM-") or w == "W-MIXOUT" for w in waves), waves)
    amix = next((row for row in rows if row["wave_no"] == "W-AMIX"), {})
    check("部分终态但仍有未结束未出库行的波次保留整波统计",
          amix.get("lines") == 2 and amix.get("groups") == 2, dict(amix))
    check("无波次号的行不计入候选", ok.get("lines") == 2 and "G-8" not in [
          row["group_no"] for row in conn.execute("SELECT group_no FROM ship_lines WHERE wave_no='W-OK'")],
          dict(ok))
    check("候选带订单日期与状态字段",
          ok.get("order_date") == DAY and ok.get("status") == "已发运", dict(ok))

    # 候选备注：独立保存，候选列表带出；清空后恢复空串。
    conn.execute(
        "INSERT INTO wave_candidate_notes(wave_no, note, updated_by, updated_at) VALUES(?,?,?,?)",
        ("W-OK", "加急", 1, db.now_str()),
    )
    rows = rules.wave_candidates(conn)
    ok = next((row for row in rows if row["wave_no"] == "W-OK"), {})
    check("候选波次带出备注", ok.get("note") == "加急", dict(ok))
    conn.execute(
        "UPDATE wave_candidate_notes SET note=? WHERE wave_no=?", ("改期", "W-OK")
    )
    rows = rules.wave_candidates(conn)
    ok = next((row for row in rows if row["wave_no"] == "W-OK"), {})
    check("候选波次备注可修改", ok.get("note") == "改期", dict(ok))
    conn.execute("DELETE FROM wave_candidate_notes WHERE wave_no=?", ("W-OK",))
    rows = rules.wave_candidates(conn)
    ok = next((row for row in rows if row["wave_no"] == "W-OK"), {})
    check("清空备注后返回空串", ok.get("note") == "", dict(ok))

    # 已登记过的波次不再是候选：任意业务日登记都算，软删除后恢复。
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, created_at) VALUES(?,?,?)",
        ("2099-01-01", "W-PART", db.now_str()),
    )
    waves = [row["wave_no"] for row in rules.wave_candidates(conn)]
    check("跨业务日已登记的波次不再出现在候选", waves == ["W-OK", "W-AMIX"], waves)
    conn.execute(
        "UPDATE wave_registry SET deleted_at=? WHERE biz_date=? AND wave_no=?",
        (db.now_str(), "2099-01-01", "W-PART"),
    )
    waves = [row["wave_no"] for row in rules.wave_candidates(conn)]
    check("登记软删除后波次回到候选", waves == ["W-PART", "W-OK", "W-AMIX"], waves)
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, created_at) VALUES(?,?,?)",
        (DAY, "W-OK", db.now_str()),
    )
    waves = [row["wave_no"] for row in rules.wave_candidates(conn)]
    check("同日已登记的波次不再出现在候选", waves == ["W-PART", "W-AMIX"], waves)

    # 空库不报错
    empty = _fresh_db()
    check("空库返回空列表", rules.wave_candidates(empty) == [])

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
