# -*- coding: utf-8 -*-
"""结算引擎隔离测试：run_settle（入库日汇+人日）→ 对账 → done/failed → finalize 门。

只建临时 SQLite，不联网、不碰正式库。
"""
import datetime
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.settlement import engine, facts_inbound, ledger  # noqa: E402
from backend.settlement.engine import SettlementEngineError  # noqa: E402

D = "2026-12-28"
WH1 = "WMWHSE1"
WH2 = "WMWHSE8"


def _ins(conn, wh, recv_no, part, qty_recv, qty_put, recv_date, recv_time, put_date, put_time, recv_person, put_person):
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, recv_time, "
        "put_date, put_time, recv_person, put_person, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (wh, recv_no, part, qty_recv, qty_put, recv_date, recv_time, put_date, put_time, recv_person, put_person,
         recv_time or put_time),
    )


def _make():
    tmp = tempfile.mkdtemp(prefix="settle_engine_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute(db.DEALER_LOOKUP_DDL)
    # 生产库由 init_db 迁移补齐的列；本测试直接 executescript(SCHEMA)，需手动补上 rules.kpi 引用到的三列。
    conn.execute("ALTER TABLE ship_lines ADD COLUMN pick_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN check_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN wave_person TEXT")
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0), ('A2', 50.0)")
    conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
    # 收货：张三 3 行（09:00/09:10/09:20 → 20 分钟 = 0.33h，3×100元=0.03万元）；李四 1 行 50元；1 行无收货人
    _ins(conn, WH1, "R1", "A1", 1, 0, D, "2026-12-28 09:00:00", None, None, "张三", None)
    _ins(conn, WH1, "R2", "A1", 1, 0, D, "2026-12-28 09:10:00", None, None, "张三", None)
    _ins(conn, WH1, "R3", "A1", 1, 0, D, "2026-12-28 09:20:00", None, None, "张三", None)
    _ins(conn, WH1, "R4", "A2", 1, 0, D, "2026-12-28 10:00:00", None, None, "李四", None)
    _ins(conn, WH1, "R5", "A1", 2, 0, D, "2026-12-28 11:00:00", None, None, "", None)
    # 上架：张三 2 行（10:00/10:10 → 10 分钟 = 0.17h，2×100元=0.02万元）；李四 1 行 2×50元
    _ins(conn, WH1, "P1", "A1", 0, 1, None, None, D, "2026-12-28 10:00:00", None, "张三")
    _ins(conn, WH1, "P2", "A1", 0, 1, None, None, D, "2026-12-28 10:10:00", None, "张三")
    _ins(conn, WH1, "P3", "A2", 0, 2, None, None, D, "2026-12-28 10:20:00", None, "李四")
    # 另一仓/次日的数据不得混入
    _ins(conn, WH2, "O1", "A1", 5, 0, D, "2026-12-28 08:00:00", None, None, "张三", None)
    _ins(conn, WH1, "N1", "A1", 1, 0, "2026-12-29", "2026-12-29 09:00:00", None, None, "张三", None)
    conn.commit()
    return tmp, conn


def _ok(res, rev, status="settled"):
    assert res["ok"] is True, res
    assert res["reconciled"] is True and res["finalize_ready"] is True, res
    assert res["run"]["status"] == "done", res["run"]
    assert res["run"]["revision"] == rev, res["run"]
    assert res["state"]["status"] == status, res["state"]
    assert res["state"]["current_revision"] == rev, res["state"]
    checks = res["checks"]
    assert checks["ok"] is True and checks["complete"] is True and checks["settle_ok"] is True, checks["summary"]
    summary = checks["summary"]
    assert summary["passed"] == summary["applicable"] and summary["applicable"] > 0, summary
    assert (summary["skipped"] == 0 and summary["deferred"] == 2
            and summary["out_of_scope"] == 0), summary
    assert summary["not_applicable"] >= 1, summary
    names = [c["name"] for c in checks["checks"]]
    assert "R1_kpi_vs_fact_order_day" in names
    r1 = [c for c in checks["checks"] if c["name"] == "R1_kpi_vs_fact_order_day"][0]
    assert r1["ok"] is True and r1["skipped"] is False, r1
    by_name = {c["name"]: c for c in checks["checks"]}
    r2 = by_name["R2_daily_archive_vs_fact"]
    assert r2["ok"] is None and r2["not_applicable"] is True and r2["stage"] == "finalize", r2
    # R3/R4 已进入分仓对账范围：该仓该日无归档时明确标 not_applicable，不再固定 out_of_scope
    for n in ("R3_labor_archive_vs_fact", "R4_battery_archive_vs_fact"):
        assert by_name[n]["not_applicable"] is True and by_name[n]["ok"] is None, by_name[n]
        assert not by_name[n].get("out_of_scope"), by_name[n]
    r5 = by_name["R5_pms_metric_daily"]
    assert r5["not_applicable"] is True and r5["ok"] is None and r5["stage"] == "finalize", r5
    assert not r5.get("deferred") and not r5.get("out_of_scope"), r5
    r6 = by_name["R6_cross_warehouse_additivity"]
    assert r6["deferred"] is True and r6["ok"] is None and r6["stage"] == "finalize", r6
    r7 = by_name["R7_cleanup_gate"]
    assert r7["deferred"] is True and r7["ok"] is None and r7["stage"] == "cleanup", r7
    r8 = [c for c in checks["checks"] if c["name"] == "R8_empty_data_protection"][0]
    assert r8["ok"] is True
    return checks


def test_run_settle_success_revisions_and_r8_empty_guard():
    tmp, conn = _make()
    try:
        res1 = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester", now="2026-12-30 02:30:00")
        checks = _ok(res1, 1)
        day1 = facts_inbound.get_inbound_day(conn, WH1, D, 1)
        assert day1["receive_lines"] == 5 and day1["putaway_lines"] == 3, dict(day1)
        assert day1["receive_qty"] == 6.0 and day1["putaway_qty"] == 4.0, dict(day1)
        assert day1["receive_amount"] == 3 * 100 + 50 + 2 * 100, dict(day1)  # 元：R1-3 300 + R4 50 + R5 200
        assert day1["putaway_amount"] == 2 * 100 + 2 * 50, dict(day1)
        ppl1 = facts_inbound.get_inbound_person_day(conn, WH1, D, 1)
        assert [(p["person"], p["role"], p["rows"], p["hours_auto"], p["amount"]) for p in ppl1] == [
            ("张三", "putaway", 2, 0.17, 0.02),
            ("李四", "putaway", 1, 0.0, 0.01),
            ("张三", "receive", 3, 0.33, 0.03),
            ("李四", "receive", 1, 0.0, 0.01),  # 50 元 = 0.005 万元；浮点表示略大于 0.005 → 两位小数 0.01
        ], [dict(p) for p in ppl1]
        row_checks = {c["name"]: c for c in checks["checks"]}
        assert row_checks["person_vs_day_rows_receive"]["detail"] == "person=4 unattributed=1 day=5"
        assert row_checks["person_vs_day_amount_receive"]["ok"] is True
        assert row_checks["fact_inbound_day_row"]["ok"] is True
        assert row_checks["fact_inbound_person_rows"]["detail"] == "stored=4 computed=4"
        assert res1["source_counts"]["receive_lines"] == 5 and res1["source_counts"]["fact_inbound_person_day"] == 4

        # 第二次结算：新 revision，旧 revision 保留
        res2 = engine.run_settle(conn, WH1, D, trigger="manual", now="2026-12-30 02:31:00")
        _ok(res2, 2)
        assert res2["state"]["finalized_at"] is None
        assert facts_inbound.get_inbound_day(conn, WH1, D, 1) is not None
        assert facts_inbound.get_inbound_day(conn, WH1, D, 2) is not None
        assert len(facts_inbound.get_inbound_person_day(conn, WH1, D, 1)) == 4
        assert len(facts_inbound.get_inbound_person_day(conn, WH1, D, 2)) == 4

        # R8：源数据突然变空（人为删除当日源行）→ 不能把非空结算覆盖成 0；rev3 failed、fact 被清
        with conn:
            conn.execute("DELETE FROM inbound_lines WHERE warehouse_code=? AND (recv_date=? OR put_date=?)", (WH1, D, D))
        res3 = engine.run_settle(conn, WH1, D, trigger="manual", now="2026-12-30 02:32:00")
        assert res3["ok"] is False and res3["run"]["status"] == "failed" and res3["run"]["revision"] == 3, res3
        r8 = [c for c in res3["checks"]["checks"] if c["name"] == "R8_empty_data_protection"][0]
        assert r8["ok"] is False and "new_lines=0 new_person=0 prev_lines=8 prev_person=4" in r8["detail"], r8
        assert res3["state"]["status"] == "settled" and res3["state"]["current_revision"] == 2, res3["state"]
        assert facts_inbound.get_inbound_day(conn, WH1, D, 3) is None
        assert facts_inbound.get_inbound_person_day(conn, WH1, D, 3) == []
        assert facts_inbound.get_inbound_day(conn, WH1, D, 2)["receive_lines"] == 5

        # 首次结算就是空日（没有旧数据）→ 允许写入 0 事实并 done（空日合法）
        res_empty = engine.run_settle(conn, WH1, "2026-12-20", trigger="manual", now="2026-12-30 02:33:00")
        assert res_empty["ok"] is True, res_empty
        assert facts_inbound.get_inbound_day(conn, WH1, "2026-12-20", 1)["receive_lines"] == 0
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_failure_purges_new_revision_and_keeps_old():
    tmp, conn = _make()
    try:
        res1 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:30:00")
        _ok(res1, 1)
        orig = engine.BUILDERS

        def boom(conn_, wh, d, rev, now):
            raise RuntimeError("模拟人日 builder 写入后失败")

        engine.BUILDERS = [orig[0], ("fact_inbound_person_day", boom)]
        try:
            res2 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:31:00")
        finally:
            engine.BUILDERS = orig
        assert res2["ok"] is False and res2["run"]["status"] == "failed", res2
        assert "RuntimeError" in res2["error"] and "模拟人日" in res2["error"], res2["error"]
        # 本次已写入的 rev2 日汇被补偿删除；旧 rev1 保持
        assert facts_inbound.get_inbound_day(conn, WH1, D, 2) is None
        assert facts_inbound.get_inbound_person_day(conn, WH1, D, 2) == []
        assert facts_inbound.get_inbound_day(conn, WH1, D, 1)["receive_lines"] == 5
        assert len(facts_inbound.get_inbound_person_day(conn, WH1, D, 1)) == 4
        state = ledger.get_settle_state(conn, WH1, D)
        assert state["status"] == "settled" and state["current_revision"] == 1, dict(state)
        run = ledger.get_settle_run(conn, res2["run"]["run_id"])
        assert "RuntimeError" in (run["note"] or "")
        # failed 之后重试成功 → revision 3（revision 不复用）
        res3 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:32:00")
        _ok(res3, 3)
        conn.close()
    finally:
        engine.BUILDERS = [c for c in engine.BUILDERS
                           if c[0] in ("fact_order_day", "fact_inbound_day", "fact_inbound_person_day")]
        shutil.rmtree(tmp, ignore_errors=True)


def test_finalize_gate_and_reopen_flow():
    tmp, conn = _make()
    try:
        res1 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:30:00")
        _ok(res1, 1)
        # 当前 scope 内的门禁全部通过且业务日已满入库尾期：可以 finalize，无需手改 checks。
        blockers = engine.finalize_blockers(conn, WH1, D, today=datetime.date(2027, 1, 10))
        assert blockers == [], blockers
        # 字符串日期（CLI --today / 运维脚本常见入参）与 date 行为一致
        assert engine.finalize_blockers(conn, WH1, D, today="2027-01-10") == []
        # 业务日未满 5 天（inbound tail）也要拦
        early = engine.finalize_blockers(conn, WH1, D, today=datetime.date(2026, 12, 30))
        assert any("未满入库尾期 5 天" in b for b in early), early
        early_str = engine.finalize_blockers(conn, WH1, D, today="2026-12-30")
        assert any("未满入库尾期 5 天" in b for b in early_str), early_str
        st = engine.finalize_checked(conn, WH1, D, operator="tester", today=datetime.date(2027, 1, 10), now="2027-01-10 02:00:00")
        assert st["status"] == "finalized" and st["finalized_by"] == "tester", dict(st)
        run = ledger.latest_settle_run(conn, WH1, D)
        fin_checks = json.loads(run["checks"])["finalize"]
        assert fin_checks["ok"] is True and fin_checks["operator"] == "tester", fin_checks
        assert [c["name"] for c in fin_checks["checks"]] == [
            "R6_cross_warehouse_additivity", "FINALIZE_live_reconcile",
            "FINALIZE_source_stability", "FINALIZE_source_window"]
        # finalized 后禁止自动重算；必须先 reopen
        try:
            engine.run_settle(conn, WH1, D, now="2027-01-10 02:01:00")
            raise AssertionError("finalized 后不应允许直接结算")
        except ledger.SettlementError as exc:
            assert "finalized" in str(exc)
        st = ledger.reopen_settle(conn, WH1, D, reason="测试：业务补录后重开", operator="tester", now="2027-01-10 02:02:00")
        assert st["status"] == "reopened"
        res2 = engine.run_settle(conn, WH1, D, trigger="reopen", now="2027-01-10 02:03:00")
        _ok(res2, 2)
        # 重开后若原始数据又发生变化，finalize 当刻的现算对账必须发现并拦住，不能只信 settle 当时的结果。
        _ins(conn, WH1, "R9", "A1", 1, 0, D, "2026-12-28 12:00:00", None, None, "张三", None)
        conn.commit()
        blockers2 = engine.finalize_blockers(conn, WH1, D, today=datetime.date(2027, 1, 10))
        assert any("FINALIZE_live_reconcile" in b for b in blockers2), blockers2
        try:
            engine.finalize_checked(conn, WH1, D, operator="tester", today=datetime.date(2027, 1, 10))
            raise AssertionError("原始数据已变，不应能 finalize")
        except SettlementEngineError as exc:
            assert "FINALIZE_live_reconcile" in str(exc)
        # 重新结算出新 revision 后恢复一致，可以再次 finalize
        res3 = engine.run_settle(conn, WH1, D, trigger="manual", now="2027-01-10 02:04:00")
        _ok(res3, 3)
        assert engine.finalize_blockers(conn, WH1, D, today=datetime.date(2027, 1, 10)) == []
        st3 = engine.finalize_checked(conn, WH1, D, operator="tester", today=datetime.date(2027, 1, 10), now="2027-01-10 02:05:00")
        assert st3["status"] == "finalized" and st3["current_revision"] == 3, dict(st3)
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_daily_archive_mismatch_blocks_finalize_only_not_settle():
    tmp, conn = _make()
    try:
        res1 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:30:00")
        _ok(res1, 1)
        with conn:
            conn.execute(
                "INSERT INTO daily_archive(biz_date, seq, group_no, lines, amount, included, warehouse_code) "
                "VALUES (?, 1, 'G1', 2, 12.5, 1, ?)", (D, WH1))
        # R2 对不上只拦 finalize，不把已正确的 provisional fact 判成结算失败。
        res2 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:31:00")
        assert res2["ok"] is True and res2["run"]["status"] == "done", res2
        assert res2["reconciled"] is False and res2["finalize_ready"] is False, res2
        by_name = {c["name"]: c for c in res2["checks"]["checks"]}
        r2 = by_name["R2_daily_archive_vs_fact"]
        assert r2["ok"] is False and "included_groups=1 lines=2 amount=12.50 | fact groups=0 lines=0 amount=0.00" in r2["detail"], r2
        assert res2["state"]["status"] == "settled" and res2["state"]["current_revision"] == 2, res2["state"]
        blockers = engine.finalize_blockers(conn, WH1, D, today=datetime.date(2027, 1, 10))
        assert any("R2_daily_archive_vs_fact" in b for b in blockers), blockers
        try:
            engine.finalize_checked(conn, WH1, D, operator="tester", today=datetime.date(2027, 1, 10))
            raise AssertionError("归档对不上不应放行 finalize")
        except SettlementEngineError as exc:
            assert "R2_daily_archive_vs_fact" in str(exc)
        # 修正归档后再结算：R2 恢复一致，可 finalize。
        with conn:
            conn.execute("DELETE FROM daily_archive WHERE biz_date=? AND warehouse_code=?", (D, WH1))
        res3 = engine.run_settle(conn, WH1, D, now="2026-12-30 02:32:00")
        _ok(res3, 3)
        assert engine.finalize_blockers(conn, WH1, D, today=datetime.date(2027, 1, 10)) == []
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_run_settle_success_revisions_and_r8_empty_guard,
             test_failure_purges_new_revision_and_keeps_old,
             test_finalize_gate_and_reopen_flow,
             test_daily_archive_mismatch_blocks_finalize_only_not_settle]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
