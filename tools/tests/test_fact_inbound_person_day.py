# -*- coding: utf-8 -*-
"""M4 `fact_inbound_person_day`（仓×业务日×人×role 收货/上架人日事实）隔离测试。

临时 SQLite，不联网、不碰正式库。工时口径对齐 `rules._labor_stats_compute` 的收货/上架分支：
时间点排序 → work_minutes(gap_cap=labor_gap_minutes)→ 扣休息时段 → ÷60 → 4 位 → 2 位；
amount 单位万元，保留 2 位（与 labor_archive.amount 一致）。
"""
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402
from backend.settlement import facts_inbound  # noqa: E402
from backend.settlement.facts_inbound import InboundFactError  # noqa: E402

D = "2026-12-28"
D1 = "2026-12-29"
WH1 = "WMWHSE1"
WH2 = "WMWHSE8"


def _ins(conn, wh, recv_no, part, qty_recv, qty_put, recv_date, recv_time, put_date, put_time, recv_person, put_person, supplier=None):
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, recv_time, "
        "put_date, put_time, recv_person, put_person, supplier) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (wh, recv_no, part, qty_recv, qty_put, recv_date, recv_time, put_date, put_time, recv_person, put_person, supplier),
    )


def _make_db(tmp):
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0)")
    # 休息时段 12:00–13:00
    conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
    # 张三收货 5 行：09:00/09:20/12:10/12:40/13:10（其中一行带前后空格）；qty 各 1 × 100 元
    _ins(conn, WH1, "R1", "A1", 1, 0, D, "2026-12-28 09:00:00", None, None, "张三", None)
    _ins(conn, WH1, "R2", "A1", 1, 0, D, "2026-12-28 09:20:00", None, None, "张三", None)
    _ins(conn, WH1, "R3", "A1", 1, 0, D, "2026-12-28 12:10:00", None, None, " 张三 ", None)
    _ins(conn, WH1, "R4", "A1", 1, 0, D, "2026-12-28 12:40:00", None, None, "张三", None)
    _ins(conn, WH1, "R5", "A1", 1, 0, D, "2026-12-28 13:10:00", None, None, "张三", None)
    # 李四收货：10:00 正常一行 qty2 + 时间不可解析一行 qty1（仍算行数，不参与工时）
    _ins(conn, WH1, "R6", "A1", 2, 0, D, "2026-12-28 10:00:00", None, None, "李四", None)
    _ins(conn, WH1, "R7", "A1", 1, 0, D, "bad-time", None, None, "李四", None)
    # 王五收货：只有 1 个时间点 → 工时 0
    _ins(conn, WH1, "R8", "A1", 1, 0, D, "2026-12-28 23:50:00", None, None, "王五", None)
    # 无收货人的行：不计入人日（但日结会算行数）
    _ins(conn, WH1, "R9", "A1", 1, 0, D, "2026-12-28 11:00:00", None, None, "", None)
    # 张三上架 3 行：09:05/09:25/12:30 → 只有 09:05–09:25 的 20 分钟计入
    _ins(conn, WH1, "P1", "A1", 0, 1, None, None, D, "2026-12-28 09:05:00", None, "张三")
    _ins(conn, WH1, "P2", "A1", 0, 1, None, None, D, "2026-12-28 09:25:00", None, "张三")
    _ins(conn, WH1, "P3", "A1", 0, 1, None, None, D, "2026-12-28 12:30:00", None, "张三")
    # 李四上架 1 行
    _ins(conn, WH1, "P4", "A1", 0, 1, None, None, D, "2026-12-28 09:30:00", None, "李四")
    # 另一仓：同一天同一人「张三」2 行 → 不得混入 wh1
    _ins(conn, WH2, "O1", "A1", 1, 0, D, "2026-12-28 08:00:00", None, None, "张三", None)
    _ins(conn, WH2, "O2", "A1", 1, 0, D, "2026-12-28 08:10:00", None, None, "张三", None)
    # 次日张三一行：只归 D1
    _ins(conn, WH1, "N1", "A1", 1, 0, D1, "2026-12-29 00:10:00", None, None, "张三", None)
    # 人工校正：张三 receive=1.5h；张三 putaway 的 role='all' 不应扩散到 putaway
    conn.execute("INSERT INTO labor_adjust(biz_date, person, role, hours) VALUES (?,?,?,?)", (D, "张三", "receive", 1.5))
    conn.execute("INSERT INTO labor_adjust(biz_date, person, role, hours) VALUES (?,?,?,?)", (D, "张三", "all", 9.0))
    conn.commit()
    return conn, path


def _by_key(rows):
    return {(r["person"], r["role"]): r for r in rows}


def test_compute_person_day_and_adjust():
    tmp = tempfile.mkdtemp(prefix="fact_inbound_person_")
    try:
        conn, _ = _make_db(tmp)
        # 先确认 warehouse filter 生效：wh1 的收货行数不含 WH2
        stats = rules.inbound_day_stats(conn, D, warehouse_code=WH1)
        assert sum(v["rows"] for v in stats["receive"].values()) == 8  # 5+2+1(王五)+? 空人已在 stats 中不计
        rows = facts_inbound.compute_inbound_person_day(conn, WH1, D)
        assert [(r["role"], r["person"]) for r in rows] == [
            ("putaway", "张三"), ("putaway", "李四"), ("receive", "张三"), ("receive", "李四"), ("receive", "王五"),
        ], rows
        k = _by_key(rows)
        zs_r = k[("张三", "receive")]
        assert zs_r["rows"] == 5 and zs_r["amount"] == 0.05
        # 09:00→09:20=20；09:20→12:10 超阈值不计；12:10→12:40 的 30 分钟全在午休内→0；12:40→13:10=10
        # 合计 30 分钟 → 0.5h；人工校正 1.5h 覆盖 hours_used
        assert zs_r["hours_auto"] == 0.5 and zs_r["hours_used"] == 1.5, zs_r
        ls_r = k[("李四", "receive")]
        assert ls_r["rows"] == 2 and ls_r["hours_auto"] == 0.0 and ls_r["hours_used"] == 0.0
        assert ls_r["amount"] == 0.03
        ww_r = k[("王五", "receive")]
        assert ww_r["rows"] == 1 and ww_r["hours_auto"] == 0.0 and ww_r["amount"] == 0.01
        zs_p = k[("张三", "putaway")]
        assert zs_p["rows"] == 3 and zs_p["amount"] == 0.03
        assert zs_p["hours_auto"] == 0.33 and zs_p["hours_used"] == 0.33, zs_p  # 'all' 不扩散
        ls_p = k[("李四", "putaway")]
        assert ls_p["rows"] == 1 and ls_p["hours_auto"] == 0.0 and ls_p["amount"] == 0.01
        # wh2 独立：2 行 10 分钟 → 0.1667h → 0.17
        rows2 = facts_inbound.compute_inbound_person_day(conn, WH2, D)
        assert len(rows2) == 1 and rows2[0]["person"] == "张三" and rows2[0]["role"] == "receive"
        assert rows2[0]["rows"] == 2 and rows2[0]["hours_auto"] == 0.17 and rows2[0]["amount"] == 0.02
        # D1：张三只有 1 行，无工时
        rows_d1 = facts_inbound.compute_inbound_person_day(conn, WH1, D1)
        assert len(rows_d1) == 1 and rows_d1[0]["rows"] == 1 and rows_d1[0]["hours_auto"] == 0.0
        # 空日/未知仓 → []
        assert facts_inbound.compute_inbound_person_day(conn, WH1, "2026-01-01") == []
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_person_store_and_revisions():
    tmp = tempfile.mkdtemp(prefix="fact_inbound_person_")
    try:
        conn, _ = _make_db(tmp)
        assert facts_inbound.get_inbound_person_day(conn, WH1, D) == []
        r1 = facts_inbound.rebuild_inbound_person_day(conn, WH1, D)
        assert len(r1) == 5 and all(r["revision"] == 1 for r in r1)
        assert r1[0]["warehouse_code"] == WH1 and r1[0]["biz_date"] == D
        # 新增一行收货 → 自动 revision 2，rev1 保留
        _ins(conn, WH1, "R10", "A1", 1, 0, D, "2026-12-28 09:40:00", None, None, "张三", None)
        conn.commit()
        r2 = facts_inbound.rebuild_inbound_person_day(conn, WH1, D)
        assert all(r["revision"] == 2 for r in r2)
        zs_r2 = _by_key(r2)[("张三", "receive")]
        # 09:40 落在 09:20 与 12:10 之间：20+20+10 = 50 分钟 → 0.83h
        assert zs_r2["rows"] == 6 and zs_r2["amount"] == 0.06 and zs_r2["hours_auto"] == 0.83
        old = facts_inbound.get_inbound_person_day(conn, WH1, D, revision=1)
        assert len(old) == 5 and _by_key(old)[("张三", "receive")]["rows"] == 5
        assert any(r["revision"] == 2 for r in facts_inbound.get_inbound_person_day(conn, WH1, D))
        # 同 revision 重写：行数不变
        again = facts_inbound.rebuild_inbound_person_day(conn, WH1, D, revision=2)
        assert len(again) == 5 and all(r["revision"] == 2 for r in again)
        cnt = conn.execute("SELECT COUNT(*) FROM fact_inbound_person_day WHERE warehouse_code=? AND biz_date=?", (WH1, D)).fetchone()[0]
        assert cnt == 10, cnt
        # 写坏行：整版回滚，rev2 保持原样
        try:
            facts_inbound.store_inbound_person_day(
                conn, WH1, D, 2, [{"person": "x", "role": "pick", "rows": 1, "hours_auto": 0, "hours_used": 0, "amount": 0}])
            raise AssertionError("非法 role 应被拒绝")
        except InboundFactError as exc:
            assert "role" in str(exc), str(exc)
        still = facts_inbound.get_inbound_person_day(conn, WH1, D, revision=2)
        assert len(still) == 5 and _by_key(still)[("张三", "receive")]["rows"] == 6
        # 显式写 rev3（单行）→ 合法，get 无 revision 时取最大 revision 的那版
        r3 = facts_inbound.store_inbound_person_day(
            conn, WH1, D, 3,
            [{"person": "李四", "role": "putaway", "rows": 1, "hours_auto": 0.0, "hours_used": 0.0, "amount": 0.01}])
        assert len(r3) == 1 and r3[0]["revision"] == 3 and r3[0]["person"] == "李四"
        assert facts_inbound.get_inbound_person_day(conn, WH1, D) == r3
        # 某一 revision 没有任何人日行时（如全员缺失）该版在表中无行，get 无 revision 会落到有行的最大 revision
        assert facts_inbound.store_inbound_person_day(conn, WH1, D, 4, []) == []
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_person_validation():
    tmp = tempfile.mkdtemp(prefix="fact_inbound_person_")
    try:
        conn, _ = _make_db(tmp)
        for fn in (
            lambda: facts_inbound.compute_inbound_person_day(conn, "", D),
            lambda: facts_inbound.compute_inbound_person_day(conn, WH1, "2026/12/28"),
        ):
            try:
                fn()
                raise AssertionError("应拒绝")
            except InboundFactError:
                pass
        try:
            facts_inbound.rebuild_inbound_person_day(conn, WH1, D, revision=0)
            raise AssertionError("应拒绝 revision=0")
        except InboundFactError:
            pass
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_compute_person_day_and_adjust, test_person_store_and_revisions, test_person_validation]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
