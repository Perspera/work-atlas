# -*- coding: utf-8 -*-
"""只读并行对账测试：settle 后现算=事实；源表变化→diff；不写库、不改状态/版本。

只建临时 SQLite，不联网、不碰正式库。
"""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.settlement import engine, facts_inbound, facts_order, reconcile as rec  # noqa: E402
from tools.settle import reconcile as cli  # noqa: E402

D = "2026-12-28"
WH1 = "WMWHSE1"
WH2 = "WMWHSE8"


def _ins(conn, wh, recv_no, part, qty_recv, qty_put, recv_date, recv_time, put_date, put_time, recv_person, put_person):
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, qty_put, recv_date, recv_time, "
        "put_date, put_time, recv_person, put_person) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (wh, recv_no, part, qty_recv, qty_put, recv_date, recv_time, put_date, put_time, recv_person, put_person),
    )


def _make():
    tmp = tempfile.mkdtemp(prefix="settle_reconcile_")
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute(db.DEALER_LOOKUP_DDL)
    conn.execute("ALTER TABLE ship_lines ADD COLUMN pick_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN check_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN wave_person TEXT")
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0), ('A2', 50.0)")
    conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
    _ins(conn, WH1, "R1", "A1", 1, 0, D, "2026-12-28 09:00:00", None, None, "张三", None)
    _ins(conn, WH1, "R2", "A1", 1, 0, D, "2026-12-28 09:10:00", None, None, "张三", None)
    _ins(conn, WH1, "R3", "A2", 1, 0, D, "2026-12-28 09:20:00", None, None, "张三", None)
    _ins(conn, WH1, "R4", "A2", 1, 0, D, "2026-12-28 10:00:00", None, None, "李四", None)
    _ins(conn, WH1, "P1", "A1", 0, 1, None, None, D, "2026-12-28 10:00:00", None, "张三")
    _ins(conn, WH1, "P2", "A2", 0, 2, None, None, D, "2026-12-28 10:20:00", None, "李四")
    _ins(conn, WH2, "O1", "A1", 5, 0, D, "2026-12-28 08:00:00", None, None, "张三", None)
    conn.commit()
    return tmp, path, conn


def _ro(path):
    uri = "file:%s?mode=ro" % urllib.parse.quote(path.replace("\\", "/"))
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    # 不用 PRAGMA query_only：现算 kpi 要在 TEMP 建作用域视图；主库只读由 mode=ro 保证。
    return conn


def test_reconcile_matches_after_settle_and_is_read_only():
    tmp, path, conn = _make()
    res = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester", now="2026-12-30 02:30:00")
    assert res["ok"] is True, res
    before = {
        "facts_order": conn.execute("SELECT COUNT(*) c FROM fact_order_day").fetchone()["c"],
        "facts_inbound": conn.execute("SELECT COUNT(*) c FROM fact_inbound_day").fetchone()["c"],
        "facts_people": conn.execute("SELECT COUNT(*) c FROM fact_inbound_person_day").fetchone()["c"],
        "runs": conn.execute("SELECT COUNT(*) c FROM settle_run").fetchone()["c"],
    }
    state_before = dict(conn.execute("SELECT status, current_revision FROM settle_state").fetchone())
    conn.close()

    ro = _ro(path)
    try:
        out = rec.reconcile(ro)
        assert out["summary"] == {"pairs": 1, "match": 1, "diff": 0, "missing_fact": 0}, out["summary"]
        row = out["rows"][0]
        assert (row["warehouse_code"], row["biz_date"]) == (WH1, D)
        assert row["ok"] is True and row["status"] == "match" and row["revision"] == 1
        assert row["settle_status"] == "settled" and row["diff_count"] == 0
        assert [row["sections"][k]["status"] for k in ("order", "inbound", "people")] == ["match", "match", "match"]
        # 对账不得改事实/账本/状态
        after = {
            "facts_order": ro.execute("SELECT COUNT(*) c FROM fact_order_day").fetchone()["c"],
            "facts_inbound": ro.execute("SELECT COUNT(*) c FROM fact_inbound_day").fetchone()["c"],
            "facts_people": ro.execute("SELECT COUNT(*) c FROM fact_inbound_person_day").fetchone()["c"],
            "runs": ro.execute("SELECT COUNT(*) c FROM settle_run").fetchone()["c"],
        }
        assert after == before, (after, before)
        assert dict(ro.execute("SELECT status, current_revision FROM settle_state").fetchone()) == state_before
        try:
            ro.execute("UPDATE settle_state SET status='finalized'")
            raise AssertionError("read-only connection accepted a write")
        except sqlite3.OperationalError:
            pass
    finally:
        ro.close()


def test_reconcile_detects_late_source_change_as_diff():
    tmp, path, conn = _make()
    res = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester", now="2026-12-30 02:30:00")
    assert res["ok"] is True, res
    fact_before = dict(facts_inbound.get_inbound_day(conn, WH1, D, 1))
    # 结算之后源表新增一条收货（带收货人王五）；事实与状态不变
    _ins(conn, WH1, "R9", "A1", 1, 0, D, "2026-12-28 11:30:00", None, None, "王五", None)
    conn.commit()
    conn.close()

    ro = _ro(path)
    try:
        row = rec.reconcile_day(ro, WH1, D)
        assert row["ok"] is False and row["status"] == "diff", row
        inbound = row["sections"]["inbound"]
        assert inbound["status"] == "diff"
        diffs = dict((d["metric"], d) for d in inbound["diffs"])
        assert {"receive_lines", "receive_qty", "receive_amount", "receive_orders"} <= set(diffs), diffs
        assert "putaway_lines" not in diffs and "putaway_qty" not in diffs
        assert diffs["receive_lines"]["live"] == inbound["live"]["receive_lines"]
        assert diffs["receive_lines"]["fact"] == inbound["fact"]["receive_lines"]
        assert diffs["receive_lines"]["diff"] == 1
        assert inbound["live"]["receive_lines"] == inbound["fact"]["receive_lines"] + 1
        assert row["sections"]["order"]["status"] == "match"
        people = row["sections"]["people"]
        assert people["status"] == "diff"
        pd = dict((d["metric"], d) for d in people["diffs"])
        assert pd["count"]["diff"] == 1 and pd["rows"]["diff"] == 1
        # 事实仍是旧 revision 的快照
        assert dict(facts_inbound.get_inbound_day(ro, WH1, D, 1)) == fact_before
    finally:
        ro.close()


def test_missing_fact_reported_and_cli_exports_evidence():
    tmp, path, conn = _make()
    # 尚未结算：没有 state/facts → missing_fact，不能算 match
    row = rec.reconcile_day(conn, WH1, D)
    assert row["ok"] is False and row["status"] == "missing_fact"
    assert row["revision"] is None and row["missing"] == ["order", "inbound", "people"]
    res = engine.run_settle(conn, WH1, D, trigger="manual", operator="tester", now="2026-12-30 02:30:00")
    assert res["ok"] is True, res
    conn.close()

    out_json = os.path.join(tmp, "reconcile.json")
    out_csv = os.path.join(tmp, "reconcile.csv")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(["--db", path, "--date", D, "--json", out_json, "--csv", out_csv])
    assert code == 0
    printed = json.loads(buf.getvalue())
    assert printed["summary"] == {"pairs": 1, "match": 1, "diff": 0, "missing_fact": 0}, printed
    assert printed["diff_rows"] == []
    with io.open(out_json, encoding="utf-8") as fh:
        saved = json.loads(fh.read())
    assert saved["rows"][0]["ok"] is True and saved["rows"][0]["revision"] == 1
    with io.open(out_csv, encoding="utf-8") as fh:
        csv_text = fh.read()
    assert "warehouse_code,biz_date,settle_status,revision,section,status" in csv_text
    assert "%s,%s,settled,1,order,match" % (WH1, D) in csv_text
    # 只接受 --from/--to 范围（单日）
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        code2 = cli.main(["--db", path, "--from", D, "--to", D, "--fail-on-diff"])
    assert code2 == 0 and json.loads(buf2.getvalue())["summary"]["pairs"] == 1


def main():
    tests = [test_reconcile_matches_after_settle_and_is_read_only,
             test_reconcile_detects_late_source_change_as_diff,
             test_missing_fact_reported_and_cli_exports_evidence]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
