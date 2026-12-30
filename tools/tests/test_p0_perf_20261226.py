# -*- coding: utf-8 -*-
"""P0 性能修复回归测试（2026-12-26）。

覆盖：
- 会话续期节流：auth.session_user 不在每次请求都 UPDATE sessions，快到期才续期；
- 连接默认关闭 WAL 自动 checkpoint（wal_autocheckpoint=0）；
- ship_lines 发运时间索引存在（/api/meta 的 MAX(updated_at) 可走索引）；
- DM 落账：批次内容与库内完全一致时不写任何行（counts.unchanged），但推进
  ship_applied_at 元数据；落账成功即删除 dm_sync_rows 正文；
- cleanup_applied_rows 只清已落账批次的历史正文。
"""
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import dm_incremental, dm_ledger  # noqa: E402
from backend.core import auth, db  # noqa: E402
from backend.dm_sync import ledger as sync_ledger  # noqa: E402
from tools.dm_sync import registry  # noqa: E402

PASSED = 0
FAILED = 0
SHIP = registry.load_query("ship_tracking")["manifest"]
WH = {"warehouse_code": "WMWHSE1", "schema_name": "wmswh1", "ds_id": 5}
COMMITTED_AT = "2026-12-26 01:00:00"


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print("OK   " + name)
    else:
        FAILED += 1
        print("FAIL " + name + ((" :: " + str(detail)) if detail else ""))


def ship_row(wms_no, line_no, status="拣货中", part_code="P-SHIP", qty=1):
    row = {column: "" for column in SHIP["columns"]}
    row.update({
        "wms单号": wms_no,
        "wms单行号": line_no,
        "状态": status,
        "是否需要回传erp": "是",
        "回传erp状态": "",
        "备件编码": part_code,
        "备件名称": "备件-" + part_code,
        "订单数量": qty,
        "拣货数量": qty,
        "出库数量": 0,
        "金额": 10.5,
        "订单日期": "2026-12-25 10:00:00",
        "订单生成日期": "2026-12-25 09:00:00",
    })
    return row


def create_committed(conn, rows, run_id, window_end):
    body = {
        "run_id": run_id,
        "query_code": dm_ledger.QUERY_SHIP,
        "warehouse_code": WH["warehouse_code"],
        "schema_name": WH["schema_name"],
        "ds_id": WH["ds_id"],
        "mode": SHIP["mode"],
        "target_table": SHIP["target_table"],
        "window_start": "2026-12-26 00:00:00",
        "window_end": window_end,
        "expected_rows": len(rows),
        "total_chunks": 1,
        "rows_sha256": sync_ledger.rows_digest(rows),
        "columns": SHIP["columns"],
        "key_fields": SHIP["key_fields"],
        "catalog": SHIP,
    }
    sync_ledger.create_batch(conn, body)
    sync_ledger.add_chunk(conn, run_id, {"chunk_index": 0, "row_start": 0, "rows": rows})
    sync_ledger.finalize_batch(conn, run_id, {
        "row_count": len(rows), "total_chunks": 1,
        "rows_sha256": sync_ledger.rows_digest(rows),
    })
    conn.execute("UPDATE dm_sync_batches SET committed_at=? WHERE run_id=?", (COMMITTED_AT, run_id))


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def main():
    tmp = tempfile.mkdtemp(prefix="p0_perf_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        # ---- 1. 索引与连接参数 ------------------------------------------------
        names = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='ship_lines'")}
        check("ship_lines 发运时间索引已建", {"ix_ship_updated", "ix_ship_wh_updated"} <= names, names)
        plan = " ".join(r["detail"] for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT MAX(updated_at) FROM ship_lines"))
        check("MAX(updated_at) 可走 ix_ship_updated 覆盖索引",
              "ix_ship_updated" in plan, plan)
        auto = conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
        check("连接默认 wal_autocheckpoint=0（由后台 keeper 收敛）", auto == 0, auto)

        # ---- 2. 会话续期节流 --------------------------------------------------
        uid = auth.create_user(conn, "p0_user", "性能测试", "P0pass@123", role="viewer")
        token = "tok-p0-throttle"
        now = datetime.now()
        fresh = fmt(now + timedelta(hours=11, minutes=50))
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, expires_at, ip, ua) VALUES(?,?,?,?,?,?)",
            (token, uid, fmt(now), fresh, "", ""),
        )
        user = auth.session_user(conn, token)
        after = conn.execute("SELECT expires_at FROM sessions WHERE token=?", (token,)).fetchone()["expires_at"]
        check("剩余有效期充足时不写库续期", user is not None and after == fresh, after)

        near = fmt(now + timedelta(minutes=30))
        conn.execute("UPDATE sessions SET expires_at=? WHERE token=?", (near, token))
        user = auth.session_user(conn, token)
        after = conn.execute("SELECT expires_at FROM sessions WHERE token=?", (token,)).fetchone()["expires_at"]
        check("临近过期时才续期到约 12 小时后",
              user is not None and after > near and after >= fmt(now + timedelta(hours=11)),
              after)

        conn.execute("UPDATE sessions SET expires_at=? WHERE token=?",
                     (fmt(now - timedelta(minutes=1)), token))
        check("已过期会话返回空", auth.session_user(conn, token) is None)
        check("已过期会话被删除",
              conn.execute("SELECT COUNT(*) AS c FROM sessions WHERE token=?", (token,)).fetchone()["c"] == 0)

        # ---- 3. DM 落账：无变化批次不写行 + 清理暂存正文 ----------------------
        conn.execute("INSERT INTO wh_branch(name, code) VALUES ('测试分公司', 'TEST')")
        bid = conn.execute("SELECT id FROM wh_branch WHERE code='TEST'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (bid,))
        conn.execute(
            "INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
            "operator, started_at, completed_at) VALUES ('WMWHSE1', '2026-12-16 00:00:00', "
            "'2026-12-26 00:00:00', 'completed', 'online', 'unit-test', "
            "'2026-12-25 23:29:00', '2026-12-25 23:29:08')"
        )

        row1 = ship_row("P0-001", "1")
        create_committed(conn, [row1], "p0-run-1", "2026-12-26 05:00:00")
        first = dm_incremental.apply_committed_batch(conn, "p0-run-1", applied_by="unit-test")
        check("首批落账 inserted=1", first["counts"].get("inserted") == 1, first["counts"])
        stage = db.staging_connect()
        check("落账成功即删除该批 dm_sync_rows 暂存正文",
              stage.execute("SELECT COUNT(*) AS c FROM dm_sync_rows WHERE run_id='p0-run-1'").fetchone()["c"] == 0)
        shipped = conn.execute(
            "SELECT id, updated_at FROM ship_lines WHERE wms_no='P0-001' AND line_no='1'").fetchone()
        check("发运落账写入 ship_applied_at 元数据",
              db.get_meta(conn, "ship_applied_at:WMWHSE1", "") == first["applied_at"]
              and db.get_meta(conn, "ship_applied_at", "") == first["applied_at"],
              (db.get_meta(conn, "ship_applied_at:WMWHSE1", ""), first["applied_at"]))

        # 第二次同内容批次：库内值完全一致 → 不写行，但推进落账时间。
        sentinel = "2000-01-01 00:00:00"
        conn.execute("UPDATE ship_lines SET updated_at=? WHERE id=?", (sentinel, shipped["id"]))
        conn.execute("DELETE FROM meta WHERE key IN ('ship_applied_at','ship_applied_at:WMWHSE1')")
        create_committed(conn, [ship_row("P0-001", "1")], "p0-run-2", "2026-12-26 06:00:00")
        second = dm_incremental.apply_committed_batch(conn, "p0-run-2", applied_by="unit-test")
        c2 = second["counts"]
        check("无变化批次计入 unchanged 且 updated=0/inserted=0",
              c2.get("unchanged") == 1 and c2.get("updated") == 0 and c2.get("inserted") == 0, c2)
        still = conn.execute("SELECT updated_at FROM ship_lines WHERE id=?", (shipped["id"],)).fetchone()["updated_at"]
        check("无变化行不写 ship_lines（updated_at 未被改写）", still == sentinel, still)
        check("无变化批次仍推进 ship_applied_at",
              db.get_meta(conn, "ship_applied_at:WMWHSE1", "") == second["applied_at"]
              and db.get_meta(conn, "ship_applied_at", "") == second["applied_at"],
              db.get_meta(conn, "ship_applied_at:WMWHSE1", ""))
        check("第二批暂存正文也已删除",
              stage.execute("SELECT COUNT(*) AS c FROM dm_sync_rows WHERE run_id='p0-run-2'").fetchone()["c"] == 0)

        # ---- 4. 存量清理：只删已落账批次，未落账/孤立批次保留 -----------------
        for i in range(5):
            stage.execute("INSERT INTO dm_sync_rows(run_id, row_index, row_json) VALUES('p0-run-1', ?, '{}')", (i,))
        for i in range(3):
            stage.execute("INSERT INTO dm_sync_rows(run_id, row_index, row_json) VALUES('p0-zombie', ?, '{}')", (i,))
        stage.commit()
        result = sync_ledger.cleanup_applied_rows(conn, chunk=2)
        check("cleanup_applied_rows 只删已落账批次正文",
              result.get("deleted") == 5
              and stage.execute("SELECT COUNT(*) AS c FROM dm_sync_rows WHERE run_id='p0-run-1'").fetchone()["c"] == 0
              and stage.execute("SELECT COUNT(*) AS c FROM dm_sync_rows WHERE run_id='p0-zombie'").fetchone()["c"] == 3,
              result)
    finally:
        db.close_staging()
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db._local.conn = old[2]
        shutil.rmtree(tmp, ignore_errors=True)

    print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
