# -*- coding: utf-8 -*-
"""M5 冷归档清理隔离测试：只读检查/全门禁/只删 DM 行/审计日志（临时 SQLite，不联网、不碰正式库）。"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from tools.cold_archive import (  # noqa: E402
    ack_archive,
    cleanup_days,
    export_month,
    get_policy,
    set_policy,
)

TODAY = "2026-12-30"


def _make_db(tmp):
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.execute(
        "INSERT INTO wh_warehouse(code,name,schema_name,enabled) VALUES('WMWHSE1','广州','DS_TestWMS3',1)"
    )
    rows = [
        # 老日期：1 条 legacy + 2 条 dm，应只删 dm
        ("WMWHSE1", "2026-11-01", "L1", 500.0, 9, "legacy"),
        ("WMWHSE1", "2026-11-01", "D1", 100.0, 2, "dm"),
        ("WMWHSE1", "2026-11-01", "D2", 200.0, 3, "dm"),
        # 在重放保护期内（今天-14=12-16），不能删
        ("WMWHSE1", "2026-12-20", "D3", 50.0, 1, "dm"),
        # 老日期但未结算 finalized
        ("WMWHSE1", "2026-11-15", "D4", 10.0, 1, "dm"),
    ]
    for wh, day, wms, amount, qty, auth in rows:
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,source,authority,"
            "status,erp_required,erp_status,updated_at) "
            "VALUES(?,?,?,?,?,?,?,'已全部发运','否','',?)", (wh, day, wms, amount, qty, auth, auth, day + " 09:00:00"))
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code,biz_date,recv_no,qty_recv,qty_put,source,authority) "
        "VALUES('WMWHSE1','2026-11-01','R1',5.0,4.0,'dm','dm')"
    )
    for day, status, fin in (("2026-11-01", "finalized", "2026-11-05 03:00:00"),
                             ("2026-11-15", "settled", "2026-11-20 03:00:00"),
                             ("2026-12-20", "finalized", "2026-12-21 03:00:00")):
        conn.execute(
            "INSERT INTO settle_state(warehouse_code,biz_date,current_revision,status,finalized_at,updated_at) "
            "VALUES('WMWHSE1',?,1,?,?,'2026-12-29 03:00:00')", (day, status, fin))
    conn.commit()
    conn.close()
    return path


def _archived(db_path, tmp, month="2026-11", ack=True):
    out_dir = os.path.join(tmp, "cold_archive")
    m = export_month(db_path, "WMWHSE1", "ship_lines", month, out_dir=out_dir,
                     created_by="tester", now="2026-12-01 02:00:00")
    if ack:
        ack_archive(db_path, m["archive_id"], "外接盘/2026-11", ack_by="tester", now="2026-12-02 10:00:00")
    return m


def _ship_dm_count(db_path, day="2026-11-01"):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM ship_lines WHERE warehouse_code='WMWHSE1' AND biz_date=? AND authority='dm'",
            (day,)).fetchone()[0]
    finally:
        conn.close()


def _audit_count(db_path, action="cold_archive_cleanup"):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM audit_log WHERE action=?", (action,)).fetchone()[0]
    finally:
        conn.close()


def _find(report, table, day):
    for wh in report["warehouses"]:
        for tb in wh["tables"]:
            if tb["table"] == table:
                for item in tb["days"]:
                    if item["date"] == day:
                        return item
    return None


def test_default_disabled_then_enable_and_delete_only_dm():
    tmp = tempfile.mkdtemp(prefix="cold_cleanup_")
    try:
        db_path = _make_db(tmp)
        _archived(db_path, tmp)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        pol = get_policy(conn, "WMWHSE1")
        conn.close()
        assert pol["enabled"] == 0 and pol["replay_floor_ship"] == 14 and pol["min_settled_age_ship"] == 3
        # 未启用：dry-run 仍能看候选；apply 不删
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        it = _find(rep, "ship_lines", "2026-11-01")
        assert it["eligible"] is True and it["dm_rows"] == 2, it
        assert rep["dry_run"] is True and rep["apply"] is False
        rep2 = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY, apply=True)
        tb = rep2["warehouses"][0]["tables"][0]
        assert tb["skipped_disabled"] is True and tb["deleted"] == 0
        assert _ship_dm_count(db_path) == 2 and _audit_count(db_path) == 0
        # 启用后 dry-run 仍不删、不写审计
        after = set_policy(db_path, "WMWHSE1", enabled=True, by="tester", now="2026-12-30 03:00:00")
        assert after["enabled"] == 1 and after["updated_by"] == "tester"
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        assert _find(rep, "ship_lines", "2026-11-01")["eligible"] is True
        assert _ship_dm_count(db_path) == 2 and _audit_count(db_path) == 0
        # apply：删除 2 条 dm，保留 legacy、保护期内、未 finalized 的行
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY,
                           apply=True, by="tester", batch_rows=1)
        it = _find(rep, "ship_lines", "2026-11-01")
        assert it.get("status") == "deleted" and it["deleted"] == 2, it
        assert _ship_dm_count(db_path) == 0 and _ship_dm_count(db_path, "2026-12-20") == 1
        assert _ship_dm_count(db_path, "2026-11-15") == 1
        conn = sqlite3.connect(db_path)
        assert conn.execute(
            "SELECT COUNT(*) FROM ship_lines WHERE warehouse_code='WMWHSE1' AND biz_date='2026-11-01' "
            "AND authority='legacy'").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM inbound_lines WHERE warehouse_code='WMWHSE1' AND biz_date='2026-11-01'"
        ).fetchone()[0] == 1
        conn.close()
        assert _audit_count(db_path) == 1
        # 保护期/未 finalized 的原因
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        assert "within_replay_floor" in _find(rep, "ship_lines", "2026-12-20")["reasons"]
        assert "not_finalized:settled" in _find(rep, "ship_lines", "2026-11-15")["reasons"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_blocked_when_not_acked_or_mismatched():
    tmp = tempfile.mkdtemp(prefix="cold_cleanup_")
    try:
        db_path = _make_db(tmp)
        _archived(db_path, tmp, ack=False)
        set_policy(db_path, "WMWHSE1", enabled=True, by="tester")
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY, apply=True)
        it = _find(rep, "ship_lines", "2026-11-01")
        assert "archive_not_acked_offsite" in it["reasons"] and it["eligible"] is False, it
        assert _ship_dm_count(db_path) == 2
        # 人工确认盘外后，归档日期数值被改（与归档不一致）→ 不可删
        m = ack_archive(db_path, it["archive_id"], "外接盘/2026-11", ack_by="tester", now="2026-12-02 10:00:00")
        assert m["offsite_ack_at"]
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE ship_lines SET amount=999 WHERE wms_no='D1'")
        conn.commit()
        conn.close()
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY, apply=True)
        it = _find(rep, "ship_lines", "2026-11-01")
        assert "archive_numeric_sums_mismatch" in it["reasons"], it
        assert _ship_dm_count(db_path) == 2 and _audit_count(db_path) == 0
        # 行数变化也拦：新增一条同日行
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE ship_lines SET amount=100 WHERE wms_no='D1'")
        conn.execute("INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,source,authority) "
                     "VALUES('WMWHSE1','2026-11-01','D9',1.0,1,'dm','dm')")
        conn.commit()
        conn.close()
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        reasons = _find(rep, "ship_lines", "2026-11-01")["reasons"]
        assert any(r.startswith("archive_rows_mismatch") for r in reasons), reasons
        # 撤销 finalized → 拦
        conn = sqlite3.connect(db_path)
        conn.execute("DELETE FROM ship_lines WHERE wms_no='D9'")
        conn.execute("UPDATE settle_state SET status='settled' WHERE biz_date='2026-11-01'")
        conn.commit()
        conn.close()
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        assert "not_finalized:settled" in _find(rep, "ship_lines", "2026-11-01")["reasons"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_policy_and_cleanup_outputs_json():
    tmp = tempfile.mkdtemp(prefix="cold_cleanup_cli_")
    try:
        db_path = _make_db(tmp)
        _archived(db_path, tmp)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        r = subprocess.run([sys.executable, "-m", "tools.cold_archive", "policy", "--db", db_path,
                            "--warehouse", "WMWHSE1", "--enable", "--by", "cli"],
                           cwd=ROOT, capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["enabled"] == 1
        r = subprocess.run([sys.executable, "-m", "tools.cold_archive", "cleanup", "--db", db_path,
                            "--warehouse", "WMWHSE1", "--table", "ship_lines", "--today", TODAY,
                            "--apply", "--by", "cli"],
                           cwd=ROOT, capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        rep = json.loads(r.stdout)
        assert rep["apply"] is True and rep["warehouses"][0]["tables"][0]["deleted"] == 2
        assert _ship_dm_count(db_path) == 0 and _audit_count(db_path) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_nonterminal_or_recent_change_blocks_whole_day():
    tmp = tempfile.mkdtemp(prefix="cold_cleanup_")
    try:
        db_path = _make_db(tmp)
        _archived(db_path, tmp)
        set_policy(db_path, "WMWHSE1", enabled=True, by="tester")
        # 同日出现一条未终态 DM 行（ERP 未满足）→ 整天不删
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,source,authority,"
            "status,erp_required,erp_status,updated_at) "
            "VALUES('WMWHSE1','2026-11-01','D8',1.0,1,'dm','dm','已全部发运','是','未回传','2026-11-02 09:00:00')")
        conn.commit()
        conn.close()
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        reasons = _find(rep, "ship_lines", "2026-11-01")["reasons"]
        assert "has_nonterminal:1" in reasons, reasons
        # 移走未终态行；把一条终态行的 updated_at 改成最近（7 天尾期内）→ 仍整天不删
        conn = sqlite3.connect(db_path)
        conn.execute("DELETE FROM ship_lines WHERE wms_no='D8'")
        conn.execute("UPDATE ship_lines SET updated_at='2026-12-29 10:00:00' WHERE wms_no='D2'")
        conn.commit()
        conn.close()
        # 行变更后归档行数/金额也不再一致；变化时间门禁仍应先报出来
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY)
        reasons = _find(rep, "ship_lines", "2026-11-01")["reasons"]
        assert "recent_terminal_change:1" in reasons, reasons
        assert _ship_dm_count(db_path) == 2
        # 恢复为整天可删后应正常删 2 条并写审计
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE ship_lines SET updated_at='2026-11-02 09:00:00' WHERE wms_no='D2'")
        conn.commit()
        conn.close()
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today=TODAY,
                           apply=True, by="tester")
        it = _find(rep, "ship_lines", "2026-11-01")
        assert it.get("status") == "deleted" and it["deleted"] == 2, it
        assert _ship_dm_count(db_path) == 0 and _audit_count(db_path) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    for fn in (test_default_disabled_then_enable_and_delete_only_dm,
               test_blocked_when_not_acked_or_mismatched,
               test_cli_policy_and_cleanup_outputs_json,
               test_nonterminal_or_recent_change_blocks_whole_day):
        fn()
        print("PASS", fn.__name__)
