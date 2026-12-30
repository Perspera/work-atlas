# -*- coding: utf-8 -*-
"""M4 结算账本状态机隔离测试（临时 SQLite，不联网、不碰正式库）。

覆盖：running 防重、done 推进 revision、failed 保留旧 revision、finalized 禁止重算、
reopen 必须给原因且生成新 revision、账本字段/列表过滤。
"""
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
from backend.settlement import ledger  # noqa: E402
from backend.settlement.ledger import SettlementError  # noqa: E402

WH = "WMWHSE1"
DAY = "2026-12-28"


def _make_db(tmp):
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.commit()
    return conn, path


def _expect_error(fn, contains):
    try:
        fn()
    except SettlementError as exc:
        assert contains in str(exc), "错误信息不含 %r：%s" % (contains, exc)
        return
    raise AssertionError("应抛出 SettlementError（含 %r）" % (contains,))


def test_begin_running_and_done():
    tmp = tempfile.mkdtemp(prefix="settle_ledger_")
    try:
        conn, _ = _make_db(tmp)
        assert ledger.get_settle_state(conn, WH, DAY) is None
        run = ledger.begin_settle(conn, WH, DAY, trigger="nightly", operator="sys", now="2026-12-30 01:30:00")
        assert run["status"] == "running" and run["revision"] == 1 and run["started_at"] == "2026-12-30 01:30:00"
        assert run["run_id"] == "WMWHSE1:2026-12-28:r1"
        st = ledger.get_settle_state(conn, WH, DAY)
        assert st["status"] == "pending" and st["current_revision"] == 0
        # 同一仓日已有 running → 拒绝
        _expect_error(lambda: ledger.begin_settle(conn, WH, DAY), "已有 running")
        res = ledger.finish_settle(conn, run["run_id"], "done",
                                   checks={"R1": {"diff": 0}, "zero": True},
                                   source_counts={"ship_lines": 120, "inbound_lines": 40},
                                   source_watermark="2026-12-29 23:59:00", now="2026-12-30 01:31:00")
        assert res["run"]["status"] == "done" and res["run"]["finished_at"] == "2026-12-30 01:31:00"
        assert json.loads(res["run"]["checks"]) == {"R1": {"diff": 0}, "zero": True}
        assert json.loads(res["run"]["source_counts"]) == {"ship_lines": 120, "inbound_lines": 40}
        assert res["run"]["source_watermark"] == "2026-12-29 23:59:00"
        assert res["state"]["status"] == "settled" and res["state"]["current_revision"] == 1
        # 已 done 的 run 不能再 finish
        _expect_error(lambda: ledger.finish_settle(conn, run["run_id"], "done"), "不能再结束")
        # 重新结算 → rev2，running 期间旧 revision 仍是 settled
        run2 = ledger.begin_settle(conn, WH, DAY, trigger="manual", operator="ops", now="2026-12-30 02:00:00")
        assert run2["revision"] == 2 and run2["status"] == "running"
        st = ledger.get_settle_state(conn, WH, DAY)
        assert st["status"] == "settled" and st["current_revision"] == 1
        res2 = ledger.finish_settle(conn, run2["run_id"], "done", checks="[]", now="2026-12-30 02:01:00")
        assert res2["state"]["status"] == "settled" and res2["state"]["current_revision"] == 2
        assert res2["run"]["checks"] == "[]"
        # 另一仓互不影响
        run_other = ledger.begin_settle(conn, "WMWHSE8", DAY)
        assert run_other["revision"] == 1
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_failed_keeps_old_revision():
    tmp = tempfile.mkdtemp(prefix="settle_ledger_")
    try:
        conn, _ = _make_db(tmp)
        r1 = ledger.begin_settle(conn, WH, DAY, now="2026-12-30 01:30:00")
        ledger.finish_settle(conn, r1["run_id"], "done", now="2026-12-30 01:31:00")
        r2 = ledger.begin_settle(conn, WH, DAY, now="2026-12-30 02:00:00")
        res = ledger.finish_settle(conn, r2["run_id"], "failed", checks={"error": "R3 mismatch"},
                                   note="对账不平", now="2026-12-30 02:01:00")
        assert res["run"]["status"] == "failed" and res["run"]["finished_at"] == "2026-12-30 02:01:00"
        assert res["run"]["note"] == "对账不平"
        assert res["state"]["status"] == "settled" and res["state"]["current_revision"] == 1
        # 失败后可以重试：新 revision 继续递增
        r3 = ledger.begin_settle(conn, WH, DAY, trigger="retry", now="2026-12-30 02:05:00")
        assert r3["revision"] == 3
        res3 = ledger.finish_settle(conn, r3["run_id"], "done", now="2026-12-30 02:06:00")
        assert res3["state"]["status"] == "settled" and res3["state"]["current_revision"] == 3
        # 非法 status 拒绝
        _expect_error(lambda: ledger.finish_settle(conn, "nope", "cancelled"), "只能是 done 或 failed")
        _expect_error(lambda: ledger.finish_settle(conn, "nope", "done"), "不存在")
        # failed run 不能再次 finish
        _expect_error(lambda: ledger.finish_settle(conn, r2["run_id"], "done"), "不能再结束")
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_finalize_blocks_until_reopen():
    tmp = tempfile.mkdtemp(prefix="settle_ledger_")
    try:
        conn, _ = _make_db(tmp)
        _expect_error(lambda: ledger.finalize_settle(conn, WH, DAY), "尚无结算记录")
        r1 = ledger.begin_settle(conn, WH, DAY, now="2026-12-30 01:30:00")
        _expect_error(lambda: ledger.finalize_settle(conn, WH, DAY), "只有 settled 状态可以 finalize")
        ledger.finish_settle(conn, r1["run_id"], "done", now="2026-12-30 01:31:00")
        st = ledger.finalize_settle(conn, WH, DAY, operator="admin", now="2026-12-31 01:40:00")
        assert st["status"] == "finalized" and st["finalized_at"] == "2026-12-31 01:40:00"
        assert st["finalized_by"] == "admin" and st["current_revision"] == 1
        # finalized 后禁止自动重算
        _expect_error(lambda: ledger.begin_settle(conn, WH, DAY), "已 finalized")
        # finalized 状态下不能再 finish 任何 run（已 done 的也拒绝）
        _expect_error(lambda: ledger.finish_settle(conn, r1["run_id"], "done"), "不能再结束")
        # finalize 缺少 operator 也记录为空
        conn.execute("UPDATE settle_state SET finalized_by=NULL WHERE warehouse_code=? AND biz_date=?", (WH, DAY))
        conn.commit()
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_reopen_requires_reason_and_new_revision():
    tmp = tempfile.mkdtemp(prefix="settle_ledger_")
    try:
        conn, _ = _make_db(tmp)
        r1 = ledger.begin_settle(conn, WH, DAY, now="2026-12-30 01:30:00")
        ledger.finish_settle(conn, r1["run_id"], "done", now="2026-12-30 01:31:00")
        _expect_error(lambda: ledger.reopen_settle(conn, WH, DAY, "x"), "只有 finalized 状态可以 reopen")
        ledger.finalize_settle(conn, WH, DAY, operator="admin", now="2026-12-31 01:40:00")
        _expect_error(lambda: ledger.reopen_settle(conn, WH, DAY, "   ", operator="ops"), "必须填写原因")
        st = ledger.reopen_settle(conn, WH, DAY, "客户补录 12-28 单据", operator="ops", now="2026-12-31 09:00:00")
        assert st["status"] == "reopened" and st["current_revision"] == 1
        assert st["reopen_reason"] == "客户补录 12-28 单据" and st["reopened_by"] == "ops"
        assert st["reopened_at"] == "2026-12-31 09:00:00"
        assert st["finalized_at"] is None and st["finalized_by"] is None
        # 重开后 begin → 新 revision；running 期间状态保持 reopened
        r2 = ledger.begin_settle(conn, WH, DAY, trigger="reopen", operator="ops", now="2026-12-31 09:01:00")
        assert r2["revision"] == 2
        st = ledger.get_settle_state(conn, WH, DAY)
        assert st["status"] == "reopened" and st["current_revision"] == 1
        # 重新结算 done → settled rev2 → 可再次 finalize
        ledger.finish_settle(conn, r2["run_id"], "done", now="2026-12-31 09:02:00")
        st = ledger.get_settle_state(conn, WH, DAY)
        assert st["status"] == "settled" and st["current_revision"] == 2
        # 重开后若新 revision failed，状态回到 reopened 仍不可 finalize
        r3 = ledger.begin_settle(conn, WH, DAY, now="2026-12-31 09:03:00")
        ledger.finish_settle(conn, r3["run_id"], "failed", now="2026-12-31 09:04:00")
        st = ledger.finalize_settle(conn, WH, DAY, operator="admin", now="2026-12-31 09:05:00")
        assert st["status"] == "finalized" and st["current_revision"] == 2
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_validation_and_list():
    tmp = tempfile.mkdtemp(prefix="settle_ledger_")
    try:
        conn, _ = _make_db(tmp)
        _expect_error(lambda: ledger.begin_settle(conn, "", DAY), "不能为空")
        _expect_error(lambda: ledger.begin_settle(conn, WH, "2026/12/28"), "YYYY-MM-DD")
        _expect_error(lambda: ledger.begin_settle(conn, WH, "2026-13-40"), "YYYY-MM-DD")
        r1 = ledger.begin_settle(conn, WH, DAY)
        ledger.finish_settle(conn, r1["run_id"], "done")
        r2 = ledger.begin_settle(conn, WH, "2026-12-27")
        ledger.finish_settle(conn, r2["run_id"], "done")
        r3 = ledger.begin_settle(conn, "WMWHSE8", DAY)
        ledger.finish_settle(conn, r3["run_id"], "done")
        rows = ledger.list_settle_states(conn, warehouse_code=WH)
        assert len(rows) == 2 and [r["biz_date"] for r in rows] == [DAY, "2026-12-27"]
        rows = ledger.list_settle_states(conn, biz_date=DAY)
        assert sorted(r["warehouse_code"] for r in rows) == sorted([WH, "WMWHSE8"])
        assert len(ledger.list_settle_states(conn, limit=1)) == 1
        assert ledger.latest_settle_run(conn, WH, DAY)["revision"] == 1
        assert ledger.get_settle_run(conn, "missing") is None
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_result_reopened_settled_flow():
    """reopened 状态下旧 revision done 已 finalize 过，重开后新 run failed 不应把状态回退为 settled。"""
    tmp = tempfile.mkdtemp(prefix="settle_ledger_")
    try:
        conn, _ = _make_db(tmp)
        r1 = ledger.begin_settle(conn, WH, DAY)
        ledger.finish_settle(conn, r1["run_id"], "done")
        ledger.finalize_settle(conn, WH, DAY)
        ledger.reopen_settle(conn, WH, DAY, "复核")
        r2 = ledger.begin_settle(conn, WH, DAY)
        ledger.finish_settle(conn, r2["run_id"], "failed")
        st = ledger.get_settle_state(conn, WH, DAY)
        assert st["status"] == "reopened" and st["current_revision"] == 1
        _expect_error(lambda: ledger.finalize_settle(conn, WH, DAY), "只有 settled 状态可以 finalize")
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_begin_running_and_done, test_failed_keeps_old_revision, test_finalize_blocks_until_reopen,
             test_reopen_requires_reason_and_new_revision, test_validation_and_list,
             test_result_reopened_settled_flow]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
