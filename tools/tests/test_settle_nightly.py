# -*- coding: utf-8 -*-
"""夜间结算批处理测试：窗口/开关/锁/幂等（同一晚只自动尝试一次）/finalized 跳过。

只建临时 SQLite，不联网、不碰正式库。
"""
import datetime
import os
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.settlement import engine, ledger, nightly  # noqa: E402

WH1 = "WMWHSE1"
WH2 = "WMWHSE8"
D1 = "2026-12-28"
D2 = "2026-12-29"


def _ins(conn, wh, recv_no, date, person="张三", qty=1):
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, recv_date, recv_time, recv_person, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (wh, recv_no, "A1", qty, date, date + " 09:00:00", person, date + " 09:00:00"),
    )


def _make():
    tmp = tempfile.mkdtemp(prefix="settle_nightly_")
    old_dir = db.DATA_DIR
    db.DATA_DIR = tmp
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute(db.DEALER_LOOKUP_DDL)
    conn.execute("ALTER TABLE ship_lines ADD COLUMN pick_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN check_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN wave_person TEXT")
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0)")
    conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
    conn.execute("INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority) VALUES (?,?,?,1,1)", (WH1, "广州", "s_wmwhse1"))
    conn.execute("INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority) VALUES (?,?,?,1,2)", (WH2, "贵州", "s_wmwhse8"))
    _ins(conn, WH1, "R1", D1)
    _ins(conn, WH1, "R2", D1)
    _ins(conn, WH1, "R3", D2)
    _ins(conn, WH2, "R4", D2)
    conn.commit()
    # 这些用例关注夜间编排/幂等/范围；业务日窗口策略用显式最小年龄 1 天固定，
    # 专门的滞后/静默/水位用例见 test_settle_source_policy.py。
    db.set_meta(conn, "settle_lag_days", "1")
    conn.commit()
    return tmp, conn, old_dir


def _now(day, hhmm="02:00:00"):
    return datetime.datetime.strptime(day + " " + hhmm, "%Y-%m-%d %H:%M:%S")


def _restore(old_dir):
    db.DATA_DIR = old_dir


def test_nightly_settles_recent_days_and_is_idempotent_per_night():
    tmp, conn, old_dir = _make()
    try:
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is True, res
        assert res["settled"] == 3 and res["failed"] == 0, res
        assert res["skipped"]["no_data"] >= 10, res  # 16 个(仓,日)槽位里只有 3 个有数据
        states = {(s["warehouse_code"], s["biz_date"]): s for s in ledger.list_settle_states(conn)}
        assert set(states) == {(WH1, D1), (WH1, D2), (WH2, D2)}, states
        assert all(s["status"] == "settled" and s["current_revision"] == 1 for s in states.values())
        runs = {(r["warehouse"], r["date"]): r for r in res["runs"]}
        assert runs[(WH1, D1)]["ok"] is True and runs[(WH1, D1)]["revision"] == 1
        assert runs[(WH1, D1)]["status"] == "done"

        # 同一晚再跑：已尝试过的 (仓,日) 一律跳过，不产生新 revision
        res2 = nightly.nightly_tick(conn, now=_now("2026-12-30", "03:00:00"))
        assert res2["ran"] is True and res2["settled"] == 0 and res2["failed"] == 0, res2
        assert res2["skipped"]["attempted_tonight"] == 3, res2
        assert res2["runs"] == []
        assert len(ledger.list_settle_states(conn)) == 3
        assert ledger.get_settle_state(conn, WH1, D1)["current_revision"] == 1
        # 锁已释放
        assert not os.path.exists(os.path.join(tmp, "settle_nightly.lock"))
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_next_day_skips_finalized_and_reruns_only_changed_sources():
    tmp, conn, old_dir = _make()
    try:
        assert nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))["settled"] == 3
        # 把 WH1/D2 标成 finalized（模拟以后 scope 完整后的定格）
        conn.execute(
            "UPDATE settle_state SET status='finalized', finalized_at='2026-12-30 03:00:00' "
            "WHERE warehouse_code=? AND biz_date=?",
            (WH1, D2),
        )
        conn.commit()
        # 次晚来源未变：settled 仓日不再每晚空转造新 revision；finalized 仍跳过。
        res = nightly.nightly_tick(conn, now=_now("2026-12-31", "02:00:00"))
        assert res["ran"] is True, res
        assert res["settled"] == 0 and res["failed"] == 0 and res["runs"] == [], res
        assert res["skipped"]["finalized"] == 1, res
        assert res["skipped"]["unchanged"] == 2, res
        assert ledger.get_settle_state(conn, WH1, D2)["current_revision"] == 1
        assert ledger.get_settle_state(conn, WH1, D2)["status"] == "finalized"
        assert ledger.get_settle_state(conn, WH1, D1)["current_revision"] == 1
        assert ledger.get_settle_state(conn, WH2, D2)["current_revision"] == 1

        # 来源发生晚到/更正（数量与 updated_at 变化）：只重算非 finalized 的已变仓日。
        conn.execute(
            "UPDATE inbound_lines SET qty_recv=qty_recv+1, updated_at='2026-12-30 10:00:00' "
            "WHERE warehouse_code=? AND recv_no IN ('R1','R4')", (WH1,))
        conn.execute(
            "UPDATE inbound_lines SET qty_recv=qty_recv+1, updated_at='2026-12-30 10:00:00' "
            "WHERE warehouse_code=? AND recv_no='R4'", (WH2,))
        conn.commit()
        res2 = nightly.nightly_tick(conn, now=_now("2026-12-31", "03:00:00"))
        assert res2["ran"] is True, res2
        assert res2["settled"] == 2 and res2["failed"] == 0, res2
        assert {(r["warehouse"], r["date"]) for r in res2["runs"]} == {(WH1, D1), (WH2, D2)}, res2["runs"]
        assert ledger.get_settle_state(conn, WH1, D1)["current_revision"] == 2
        assert ledger.get_settle_state(conn, WH2, D2)["current_revision"] == 2
        assert ledger.get_settle_state(conn, WH1, D2)["current_revision"] == 1
        assert ledger.get_settle_state(conn, WH1, D2)["status"] == "finalized"
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_window_switch_lock_and_attempt_once_after_failure():
    tmp, conn, old_dir = _make()
    try:
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "09:00:00"))
        assert res["ran"] is False and res["reason"] == "outside_window", res
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "01:29:59"))
        assert res["ran"] is False and res["reason"] == "outside_window", res
        db.set_meta(conn, "settle_enabled", "0")
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is False and res["reason"] == "disabled", res
        db.set_meta(conn, "settle_enabled", "1")

        # 文件锁被占用 → locked
        lock = os.path.join(tmp, "settle_nightly.lock")
        with open(lock, "w") as fh:
            fh.write("other")
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is False and res["reason"] == "locked", res
        os.remove(lock)
        db.set_meta(conn, "settle_enabled", "1")

        # 失败一次后，同一晚不再每分钟重试
        orig_builders = engine.BUILDERS
        orig_sleep = time.sleep

        def boom(conn_, wh, biz_date, revision, now):
            raise RuntimeError("boom")

        engine.BUILDERS = [("fact_inbound_day", boom)]
        try:
            res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
            assert res["ran"] is True and res["failed"] == 3 and res["settled"] == 0, res
            assert all(r["ok"] is False and r["status"] == "failed" for r in res["runs"]), res["runs"]
            assert ledger.get_settle_state(conn, WH1, D1)["status"] == "pending"
            failed_run = conn.execute("SELECT status FROM settle_run WHERE warehouse_code=? AND biz_date=? ORDER BY revision DESC", (WH1, D1)).fetchone()
            assert failed_run["status"] == "failed"
        finally:
            engine.BUILDERS = orig_builders
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:01:00"))
        assert res["ran"] is True and res["settled"] == 0 and res["failed"] == 0, res
        assert res["skipped"]["attempted_tonight"] == 3, res
        assert ledger.get_settle_state(conn, WH1, D1)["current_revision"] == 0
        # 窗口默认 01:30-08:05
        assert nightly.DEFAULT_START == "01:30" and nightly.DEFAULT_END == "08:05"
        assert orig_sleep is time.sleep
    finally:
        engine.BUILDERS = [("fact_inbound_day", engine._build_inbound_day), ("fact_inbound_person_day", engine._build_inbound_person)]
        conn.close()
        _restore(old_dir)


def test_cli_status_and_nightly_once(tmp=None):
    tmp, conn, old_dir = _make()
    conn.close()
    old_connect = db.connect
    db.connect = lambda: sqlite3.connect(os.path.join(tmp, "dashboard.db")) if False else _make_cli_conn(tmp)
    try:
        from tools.settle import run as cli
        rc = cli.main(["--nightly-once", "--today", "2026-12-30"])
        assert rc == 0, rc
        rc = cli.main(["--status", "--warehouse", WH1, "--date", D1])
        assert rc == 0, rc
        rc = cli.main(["--date", D1, "--warehouse", WH1, "--today", "2026-12-30"])
        assert rc == 0, rc
        rc = cli.main(["--date", D1, "--warehouse", WH1, "--finalize", "--today", "2027-01-10"])
        assert rc == 0, rc  # 三张 fact 的 scope 内门禁全过，可真实 finalize
        state = ledger.get_settle_state(db.connect(), WH1, D1)
        assert state["status"] == "finalized", state
        # 归档对不上时只拦 finalize：provisional 结算仍可完成，finalize 必须被拒。
        conn2 = db.connect()
        with conn2:
            conn2.execute(
                "INSERT INTO daily_archive(biz_date, seq, group_no, lines, amount, included, warehouse_code) "
                "VALUES (?, 1, 'G1', 1, 9.9, 1, ?)", (D2, WH2))
        rc = cli.main(["--date", D2, "--warehouse", WH2, "--today", "2026-12-30"])
        assert rc == 0, rc
        state2 = ledger.get_settle_state(conn2, WH2, D2)
        assert state2["status"] == "settled" and state2["current_revision"] == 2, state2
        rc = cli.main(["--date", D2, "--warehouse", WH2, "--finalize", "--today", "2027-01-10"])
        assert rc == 1, rc
        assert ledger.get_settle_state(conn2, WH2, D2)["status"] == "settled"
    finally:
        db.connect = old_connect
        _restore(old_dir)


def test_nightly_auto_finalizes_only_ready_states():
    """夜间批处理在结算后自动 finalize 门禁全过的 provisional 仓日；不满足尾期的留 settled。"""
    tmp, conn, old_dir = _make()
    try:
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is True and res["settled"] == 3, res
        # 12-30 当期：三仓日都未满 5 天入库尾期，自动 finalize 只能记为 blocked，状态保持 settled。
        assert res["finalize"]["finalized"] == 0, res["finalize"]
        assert all(ledger.get_settle_state(conn, w, d)["status"] == "settled"
                   for w, d in ((WH1, D1), (WH1, D2), (WH2, D2))), ledger.list_settle_states(conn)
        # 2027-01-10：跨过尾期，夜间批处理自动 finalize 全部 3 个 settled 仓日
        res2 = nightly.nightly_tick(conn, now=_now("2027-01-10", "02:00:00"))
        assert res2["ran"] is True, res2
        assert res2["finalize"]["finalized"] == 3 and res2["finalize"]["errors"] == 0, res2["finalize"]
        assert all(ledger.get_settle_state(conn, w, d)["status"] == "finalized"
                   for w, d in ((WH1, D1), (WH1, D2), (WH2, D2))), ledger.list_settle_states(conn)
        # 已 finalize 的不会重复 finalize；重复 tick 是幂等的
        res3 = nightly.nightly_tick(conn, now=_now("2027-01-10", "02:10:00"))
        assert res3["finalize"]["finalized"] == 0, res3["finalize"]
        # 临时库没有启用任何清理策略，清理不会删除数据
        assert res3["cleanup"]["ran"] is True and res3["cleanup"]["deleted"] == 0, res3["cleanup"]
        # 关闭自动 finalize 开关后不再推进
        conn.execute("UPDATE settle_state SET status='settled' WHERE warehouse_code=? AND biz_date=?", (WH1, D1))
        conn.commit()
        db.set_meta(conn, "settle_auto_finalize", "0")
        res4 = nightly.nightly_tick(conn, now=_now("2027-01-10", "02:20:00"))
        assert res4["finalize"]["finalized"] == 0, res4["finalize"]
        assert ledger.get_settle_state(conn, WH1, D1)["status"] == "settled"
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_scope_limits_settle():
    """settle_warehouses 限定夜间自动结算范围：范围外仓不生成 settled 状态。"""
    tmp, conn, old_dir = _make()
    try:
        # 只允许广州，且验证大小写/空白规范化
        db.set_meta(conn, "settle_warehouses", " wmwhse1 ")
        assert nightly._configured_warehouses(conn) == [WH1]
        assert nightly._warehouses(conn) == [WH1]
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is True and res["failed"] == 0, res
        assert res["settled"] == 2, res
        assert {(r["warehouse"], r["date"]) for r in res["runs"]} == {(WH1, D1), (WH1, D2)}, res["runs"]
        states = {(s["warehouse_code"], s["biz_date"]) for s in ledger.list_settle_states(conn)}
        assert states == {(WH1, D1), (WH1, D2)}, states
        assert ledger.get_settle_state(conn, WH2, D2) is None
        assert all(s["status"] == "settled" for s in ledger.list_settle_states(conn))
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_scope_limits_auto_finalize():
    """settle_warehouses 同时限定 auto-finalize：范围外已 settled 的仓日不推进。"""
    tmp, conn, old_dir = _make()
    try:
        # 先不设范围，让 WH1/WH2 的 3 个仓日都成为 settled 存量
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is True and res["settled"] == 3, res
        db.set_meta(conn, "settle_warehouses", WH1)
        # 跨过尾期后的 2027-01-10 已不在最近 7 天滚动结算窗口内，只触发 auto-finalize
        res2 = nightly.nightly_tick(conn, now=_now("2027-01-10", "02:00:00"))
        assert res2["ran"] is True, res2
        assert res2["settled"] == 0 and res2["failed"] == 0 and res2["runs"] == [], res2
        assert res2["finalize"]["finalized"] == 2 and res2["finalize"]["errors"] == 0, res2["finalize"]
        for d in (D1, D2):
            st = ledger.get_settle_state(conn, WH1, d)
            assert st["status"] == "finalized" and st["current_revision"] == 1, st
        # 范围外已 settled 的 WH2 不 finalize
        st2 = ledger.get_settle_state(conn, WH2, D2)
        assert st2["status"] == "settled" and st2["current_revision"] == 1, st2
        assert not st2.get("finalized_at"), st2
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_scope_unknown_or_empty_warehouse_is_fail_closed():
    """配置了范围但仓不存在/未启用时，不得回退为全部启用仓。"""
    tmp, conn, old_dir = _make()
    try:
        db.set_meta(conn, "settle_warehouses", "WMWHSE404")
        assert nightly._configured_warehouses(conn) == ["WMWHSE404"]
        assert nightly._warehouses(conn) == []
        res = nightly.nightly_tick(conn, now=_now("2026-12-30", "02:00:00"))
        assert res["ran"] is True, res
        assert res["settled"] == 0 and res["failed"] == 0, res
        assert res["runs"] == [], res["runs"]
        assert res["finalize"]["finalized"] == 0, res["finalize"]
        assert ledger.list_settle_states(conn) == []
        # 逗号分隔但没有任何有效编码也应按空范围处理
        db.set_meta(conn, "settle_warehouses", " , ，")
        assert nightly._warehouses(conn) == []
    finally:
        conn.close()
        _restore(old_dir)


def test_auto_cleanup_scope_filters_enabled_policies():
    """夜间自动清理也只处理范围内仓，即使范围外仓的清理策略已启用。"""
    tmp, conn, old_dir = _make()
    try:
        for code in (WH1, WH2):
            conn.execute("INSERT INTO cold_archive_policy(warehouse_code, enabled) VALUES (?,1)", (code,))
        conn.commit()
        from tools.cold_archive import cleanup as cleanup_mod
        calls = []
        orig = cleanup_mod.cleanup_days

        def fake_cleanup(path, **kwargs):
            calls.append(kwargs["warehouse_code"])
            return {"warehouses": []}

        cleanup_mod.cleanup_days = fake_cleanup
        try:
            today = datetime.date(2027, 1, 10)
            now = _now("2027-01-10", "02:00:00")
            out = nightly._auto_cleanup(conn, "nightly", today, now, warehouses={WH1})
            assert out["ran"] is True, out
            assert calls == [WH1], calls
            calls[:] = []
            nightly._auto_cleanup(conn, "nightly", today, now, warehouses=None)
            assert calls == [WH1, WH2], calls
        finally:
            cleanup_mod.cleanup_days = orig
    finally:
        conn.close()
        _restore(old_dir)


def _make_cli_conn(tmp):
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    return conn


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                import traceback
                traceback.print_exc()
                print("FAIL", name, exc)
    print("ALL PASS" if not failed else "FAILED %d" % failed)
    sys.exit(1 if failed else 0)
