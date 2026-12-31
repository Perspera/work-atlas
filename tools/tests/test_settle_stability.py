# -*- coding: utf-8 -*-
"""finalize 来源稳定观察窗门禁测试（隔离临时 SQLite，不联网、不碰正式库）。

覆盖：
- 2 个完整自然日边界（最后变更 12-30：today 01-01 拦、today 01-02 放行）；
- 发运按 biz_date、入库按 recv_date OR put_date 归集，取 updated_at 而非业务时间；
- updated_at 缺失/不可解析保守拦截；空来源通过；其他仓/其他日不串；
- engine.finalize_blockers / finalize_checked 吃稳定门禁，证据写入 run.checks.finalize；
- audit_finalized 只读复核、reopen_unstable_finalized 只重开不合规 finalized 仓日且必填原因。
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
from backend.settlement import engine, ledger, stability  # noqa: E402
from backend.settlement.engine import SettlementEngineError  # noqa: E402

WH1 = "WMWHSE1"
WH2 = "WMWHSE8"
D1 = "2026-12-26"
D2 = "2026-12-27"


def _make():
    tmp = tempfile.mkdtemp(prefix="settle_stability_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute(db.DEALER_LOOKUP_DDL)
    conn.execute("ALTER TABLE ship_lines ADD COLUMN pick_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN check_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN wave_person TEXT")
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0)")
    conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
    # 本文件聚焦来源稳定/重开门禁；业务日窗口与静默门在 test_settle_source_policy.py 专测。
    # 显式把最小业务日年龄固定为 1 天，避免默认 manifest 窗口(10+1)挡住这些用例。
    db.set_meta(conn, "settle_lag_days", "1")
    return tmp, conn


def _ins_inbound(conn, wh, recv_no, part="A1", qty=1, recv_date=D1, put_date=None,
                 recv_time=None, updated_at=None, recv_person="张三", put_person=None):
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, recv_time, "
        "put_date, put_time, recv_person, put_person, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (wh, recv_no, part, qty, 0, recv_date, recv_time or ((recv_date + " 09:00:00") if recv_date else None),
         put_date, (put_date + " 10:00:00") if put_date else None, recv_person, put_person, updated_at),
    )


def _ins_ship(conn, wh, order_no, biz_date, updated_at, qty=1):
    conn.execute(
        "INSERT INTO ship_lines(warehouse_code, wms_no, biz_date, part_code, qty, amount, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (wh, order_no, biz_date, "A1", qty, 100.0, updated_at),
    )


def test_boundaries_inbound_recency_scope_and_bad_timestamps():
    tmp, conn = _make()
    try:
        # 1) 空日通过
        ev = stability.evaluate(conn, WH1, D1, today="2027-01-01")
        assert ev["ok"] is True and ev["cutoff_date"] == "2026-12-30", ev
        assert ev["sources"]["ship_lines"]["status"] == "empty"
        assert ev["sources"]["inbound_lines"]["status"] == "empty"
        assert ev["check"]["name"] == "FINALIZE_source_stability" and ev["check"]["stage"] == "finalize"

        # 2) 发运按 biz_date 归集：12-30 的变更对 12-26 业务日同样算“近 2 个自然日内仍有变更”
        _ins_ship(conn, WH1, "O1", D1, "2026-12-30 23:59:59")
        _ins_ship(conn, WH1, "O2", "2026-12-27", "2027-01-01 08:00:00")  # 其他业务日不得串入
        _ins_ship(conn, WH2, "O3", D1, "2027-01-01 09:00:00")  # 其他仓不得串入
        conn.commit()
        ev = stability.evaluate(conn, WH1, D1, today="2027-01-01")
        assert ev["ok"] is False, ev
        assert ev["sources"]["ship_lines"]["last_change"] == "2026-12-30 23:59:59"
        assert ev["sources"]["ship_lines"]["status"] == "changed_in_window"
        assert any("要求早于 2026-12-30" in b for b in ev["blockers"]), ev["blockers"]
        # today 01-01：cutoff=12-30，最后变更日 12-30 不早于 cutoff → 拦
        # today 01-02：cutoff=12-31，12-30 < 12-31 → 放行
        ev2 = stability.evaluate(conn, WH1, D1, today=datetime.date(2027, 1, 2))
        assert ev2["ok"] is True, ev2
        assert ev2["sources"]["ship_lines"]["last_change_day"] == "2026-12-30"

        # 3) 入库按 recv_date OR put_date；取 updated_at。仅 put_date 命中也纳入，且晚到更新会拦。
        _ins_inbound(conn, WH1, "R1", recv_date=None, put_date=D1, updated_at="2027-01-01 07:00:00",
                     recv_person=None, put_person="李四")
        conn.commit()
        ev = stability.evaluate(conn, WH1, D1, today="2027-01-02")
        assert ev["ok"] is False and ev["sources"]["inbound_lines"]["status"] == "changed_in_window", ev
        assert any("入库来源 inbound_lines" in b for b in ev["blockers"]), ev["blockers"]
        assert any("要求早于 2026-12-31" in b for b in ev["blockers"]), ev["blockers"]
        # recv_date 命中但 updated_at 已足够旧：稳定
        conn.execute("UPDATE inbound_lines SET updated_at='2026-12-30 09:00:00' WHERE recv_no='R1'")
        conn.commit()
        ev = stability.evaluate(conn, WH1, D1, today="2027-01-02")
        assert ev["ok"] is True and ev["sources"]["inbound_lines"]["status"] == "stable", ev

        # 4) updated_at 为空 = 从未被跟踪写入：不当作最近变更，但计入 untracked_rows 明示
        _ins_inbound(conn, WH1, "R2", updated_at=None)
        conn.commit()
        conn.execute("UPDATE inbound_lines SET updated_at=NULL WHERE recv_no='R1'")
        conn.commit()
        ev = stability.evaluate(conn, WH1, D1, today="2027-01-02")
        assert ev["ok"] is True and ev["sources"]["inbound_lines"]["status"] == "untracked", ev
        assert ev["untracked_rows"] == 2 and ev["sources"]["inbound_lines"]["untracked_rows"] == 2, ev
        assert "untracked_rows=2" in ev["check"]["detail"], ev["check"]["detail"]
        # 非空但不可解析：保守拦截
        conn.execute("UPDATE inbound_lines SET updated_at='2026-12-30 09:00:00' WHERE recv_no='R1'")
        conn.execute("UPDATE inbound_lines SET updated_at='not-a-date' WHERE recv_no='R2'")
        conn.commit()
        ev = stability.evaluate(conn, WH1, D1, today="2027-01-02")
        assert ev["ok"] is False and ev["sources"]["inbound_lines"]["status"] == "invalid_timestamp", ev
        assert any("无法解析" in b for b in ev["blockers"]), ev["blockers"]
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_engine_finalize_stability_evidence_and_audit_reopen_only_unstable():
    tmp, conn = _make()
    try:
        # WH1/D1 入库 updated_at=2026-12-30 08:31；WH2/D2 updated_at=2026-12-28 09:00
        _ins_inbound(conn, WH1, "R1", recv_date=D1, updated_at="2026-12-30 08:31:00")
        _ins_inbound(conn, WH2, "R2", recv_date=D2, updated_at="2026-12-28 09:00:00")
        conn.commit()

        res = engine.run_settle(conn, WH1, D1, now="2026-12-30 09:00:00")
        assert res["ok"] is True, res
        res2 = engine.run_settle(conn, WH2, D2, now="2026-12-30 09:01:00")
        assert res2["ok"] is True, res2

        # today 01-01：D1 已满 5 天尾期（差 6 天），R6/现算对账均通过，只被稳定窗拦住
        blockers = engine.finalize_blockers(conn, WH1, D1, today="2027-01-01")
        assert len(blockers) == 1 and "FINALIZE_source_stability" in blockers[0], blockers
        assert "FINALIZE_live_reconcile" not in blockers[0] and "R6_" not in blockers[0], blockers
        try:
            engine.finalize_checked(conn, WH1, D1, operator="tester", today="2027-01-01")
            raise AssertionError("稳定观察窗未满不应放行 finalize")
        except SettlementEngineError as exc:
            assert "FINALIZE_source_stability" in str(exc), str(exc)

        # today 01-02：cutoff 12-31，最后变更 12-30 早于 cutoff → 放行并固化动态证据
        assert engine.finalize_blockers(conn, WH1, D1, today="2027-01-02") == []
        st = engine.finalize_checked(conn, WH1, D1, operator="tester", today="2027-01-02",
                                     now="2027-01-02 02:00:00")
        assert st["status"] == "finalized", dict(st)
        run = ledger.latest_settle_run(conn, WH1, D1)
        fin = json.loads(run["checks"])["finalize"]
        names = [c["name"] for c in fin["checks"]]
        assert names == ["R6_cross_warehouse_additivity", "FINALIZE_live_reconcile",
                         "FINALIZE_source_stability", "FINALIZE_source_window"], names
        stab = fin["checks"][2]
        assert stab["ok"] is True and "idle_days=2" in stab["detail"] and "inbound_rows=1" in stab["detail"], stab

        # WH2/D2 在 today 01-02：尾期差 6 天、最后变更 12-28 稳定 → 也可 finalize
        assert engine.finalize_blockers(conn, WH2, D2, today="2027-01-02") == []
        st2 = engine.finalize_checked(conn, WH2, D2, operator="tester", today="2027-01-02",
                                      now="2027-01-02 02:01:00")
        assert st2["status"] == "finalized", dict(st2)

        # 之后 WH1 的入库行在 01-02 又发生写入 → 只读 audit 应准确指出 WH1 不合规、WH2 仍合规
        conn.execute("UPDATE inbound_lines SET updated_at='2027-01-02 10:00:00' WHERE recv_no='R1'")
        conn.commit()
        audit = stability.audit_finalized(conn, today="2027-01-02")
        assert audit["total"] == 2 and audit["stable"] == 1 and audit["unstable"] == 1, audit
        bad = [i for i in audit["items"] if not i["ok"]]
        assert [(i["warehouse_code"], i["biz_date"]) for i in bad] == [(WH1, D1)], bad
        assert any("最后变更 2027-01-02 10:00:00" in b for b in bad[0]["blockers"]), bad[0]["blockers"]
        # audit 是只读：状态仍为 finalized
        assert ledger.get_settle_state(conn, WH1, D1)["status"] == "finalized"

        # reopen 必填原因，不能把空原因写进审计
        try:
            stability.reopen_unstable_finalized(conn, operator="tester", reason="   ", today="2027-01-02")
            raise AssertionError("重开不稳定 finalized 仓日必须填写原因")
        except ValueError:
            pass

        reopened = stability.reopen_unstable_finalized(
            conn, operator="tester", reason="稳定窗复核：来源仍有近期写入", today="2027-01-02")
        assert reopened["audited"] == 2 and reopened["stable"] == 1 and reopened["unstable"] == 1, reopened
        assert reopened["reopened"] == 1 and reopened["items"][0]["warehouse_code"] == WH1, reopened
        s1 = ledger.get_settle_state(conn, WH1, D1)
        assert s1["status"] == "reopened" and s1["reopen_reason"] == "稳定窗复核：来源仍有近期写入", dict(s1)
        assert s1["current_revision"] == 1 and s1["finalized_at"] is None, dict(s1)
        s2 = ledger.get_settle_state(conn, WH2, D2)
        assert s2["status"] == "finalized" and s2["finalized_by"] == "tester", dict(s2)
        # audit 复核：已没有 finalized 的不合规项（WH1 不再计入 finalized 列表）
        audit2 = stability.audit_finalized(conn, today="2027-01-02")
        assert audit2["total"] == 1 and audit2["stable"] == 1 and audit2["unstable"] == 0, audit2
    finally:
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_boundaries_inbound_recency_scope_and_bad_timestamps,
             test_engine_finalize_stability_evidence_and_audit_reopen_only_unstable]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
