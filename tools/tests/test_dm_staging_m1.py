# -*- coding: utf-8 -*-
"""M1 暂存独立库 / 两阶段落账 / 暂存治理 离线测试（临时目录，不联网、不碰正式库）。"""
import datetime
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TESTS = os.path.dirname(os.path.abspath(__file__))
if TESTS not in sys.path:
    sys.path.insert(0, TESTS)

import test_dm_incremental as base  # noqa: E402
from backend import dm_incremental, dm_ledger  # noqa: E402
from backend.core import db  # noqa: E402
from backend.dm_sync import ledger as sync_ledger  # noqa: E402


def _ago(**kw):
    return (datetime.datetime.now() - datetime.timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")


def _count(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()[0]


def main():
    tmp = tempfile.mkdtemp(prefix="dm_staging_m1_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    ok = True
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        db.close_staging()
        conn = db.init_db()
        stage = db.staging_connect()
        base.check("暂存库与主库分离且建在独立文件", stage is not conn
                   and os.path.dirname(os.path.abspath(db.staging_db_path())) == os.path.abspath(tmp)
                   and os.path.exists(db.staging_db_path()))

        conn.execute("INSERT INTO wh_branch(name, code) VALUES ('测试分公司', 'TEST')")
        bid = conn.execute("SELECT id FROM wh_branch WHERE code='TEST'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (bid,))
        conn.execute(
            "INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
            "operator, started_at, completed_at) VALUES ('WMWHSE1', '2026-12-16 00:00:00', "
            "'2026-12-26 00:00:00', 'completed', 'online', 'unit-test', "
            "'2026-12-25 23:29:00', '2026-12-25 23:29:08')"
        )

        row1 = base.ship_row("M1-001", "1")
        base.create_committed(conn, dm_ledger.QUERY_SHIP, [row1], "m1-run-1")
        base.check("提交后主库不再有暂存 rows/chunks",
                   _count(conn, "SELECT COUNT(*) FROM dm_sync_rows") == 0
                   and _count(conn, "SELECT COUNT(*) FROM dm_sync_chunks") == 0)
        base.check("暂存库有 rows；提交后分片原文清空但分片元数据保留",
                   _count(stage, "SELECT COUNT(*) FROM dm_sync_rows WHERE run_id='m1-run-1'") == 1
                   and _count(stage, "SELECT COUNT(*) FROM dm_sync_chunks WHERE run_id='m1-run-1' AND rows_json=''") == 1)

        first = dm_incremental.apply_committed_batch(conn, "m1-run-1", applied_by="unit-test")
        base.check("两步落账成功且写入正式行", first.get("status") == "applied"
                   and _count(conn, "SELECT COUNT(*) FROM ship_lines WHERE wms_no='M1-001'") == 1)
        base.check("落账成功即删除暂存 rows/chunks",
                   _count(stage, "SELECT COUNT(*) FROM dm_sync_rows WHERE run_id='m1-run-1'") == 0
                   and _count(stage, "SELECT COUNT(*) FROM dm_sync_chunks WHERE run_id='m1-run-1'") == 0)

        # 守卫：prepare 之后、写入之前该行被并发修改 → write_dm_plan 抛错且整批回滚。
        base.create_committed(conn, dm_ledger.QUERY_SHIP,
                              [base.ship_row("M1-001", "1", status="复核中", qty=9)], "m1-guard")
        batch = dm_incremental._load_batch(conn, "m1-guard")
        rows = dm_incremental._load_rows(conn, batch)
        manifest = dm_incremental._validate_manifest(batch)
        plan = dm_ledger.prepare_dm_apply(conn, "WMWHSE1", dm_ledger.QUERY_SHIP, rows, manifest,
                                          takeover_legacy=False)
        base.check("prepare 不写正式行（只生成计划）",
                   plan["counts"].get("updated") == 1
                   and conn.execute("SELECT status FROM ship_lines WHERE wms_no='M1-001'").fetchone()[0] == "拣货中")
        conn.execute("UPDATE ship_lines SET updated_at=? WHERE wms_no='M1-001'", ("1999-01-01 00:00:00",))
        try:
            with db.transaction(conn):
                dm_ledger.write_dm_plan(conn, plan)
            guard_raised = False
        except dm_ledger.LedgerError as exc:
            guard_raised = "并发修改" in str(exc)
        base.check("写阶段并发守卫不匹配 → 抛错回滚", guard_raised)
        base.check("守卫失败后正式行未变",
                   conn.execute("SELECT status FROM ship_lines WHERE wms_no='M1-001'").fetchone()[0] == "拣货中")
        base.check("守卫失败后暂存正文仍在，可重试",
                   _count(stage, "SELECT COUNT(*) FROM dm_sync_rows WHERE run_id='m1-guard'") == 1)
        retried = dm_incremental.apply_committed_batch(conn, "m1-guard", applied_by="unit-test")
        base.check("重试成功并更新正式行", retried.get("status") == "applied"
                   and conn.execute("SELECT status FROM ship_lines WHERE wms_no='M1-001'").fetchone()[0] == "复核中")

        # ---- cleanup_staging：已落账残渣 / 失败 / 超时 staging / 过期 committed ----
        # 1) 已落账批次的残留正文
        stage.execute("INSERT INTO dm_sync_rows(run_id,row_index,row_json) VALUES('m1-run-1',0,'{}')")
        stage.execute("INSERT INTO dm_sync_chunks(run_id,chunk_index,row_start,row_count,rows_sha256,rows_json,received_at) "
                      "VALUES('m1-run-1',0,0,1,'x','{}','2026-12-30 00:00:00')")
        # 2) 失败批次残留
        base.create_committed(conn, dm_ledger.QUERY_SHIP, [base.ship_row("M1-FAIL", "1")], "m1-fail-01", finalize=False)
        conn.execute("UPDATE dm_sync_batches SET status='failed', error='x' WHERE run_id='m1-fail-01'")
        # 3) 超过 2 小时仍在 staging 的批次：标 failed 并删正文
        base.create_committed(conn, dm_ledger.QUERY_SHIP, [base.ship_row("M1-STALE", "1")], "m1-stale", finalize=False)
        conn.execute("UPDATE dm_sync_batches SET created_at=? WHERE run_id='m1-stale'", (_ago(hours=3),))
        # 4) committed 超过 7 天未落账且窗口已过：正文清理但批次仍 committed
        base.create_committed(conn, dm_ledger.QUERY_SHIP, [base.ship_row("M1-EXPIRED", "1")], "m1-expired",
                              window_end="2026-12-27 00:00:00", committed_at="2026-12-20 00:00:00")
        # 5) 正常未过期 committed：必须保留
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        base.create_committed(conn, dm_ledger.QUERY_SHIP, [base.ship_row("M1-KEEP", "1")], "m1-keep-01",
                              window_end="2099-01-01 00:00:00", committed_at=now)
        swept = sync_ledger.cleanup_staging(conn, chunk=2, sleep_s=0.0)
        base.check("cleanup_staging 清理已落账/失败/超时暂存行",
                   _count(stage, "SELECT COUNT(*) FROM dm_sync_rows WHERE run_id IN ('m1-run-1','m1-stale','m1-expired')") == 0
                   and _count(stage, "SELECT COUNT(*) FROM dm_sync_chunks WHERE run_id IN ('m1-run-1','m1-fail-01','m1-stale','m1-expired')") == 0)
        base.check("cleanup_staging 计数含 chunks",
                   swept.get("chunks_deleted", 0) >= 4 and swept.get("run_ids", 0) >= 4
                   and swept.get("applied_cleaned", 0) >= 1, swept)
        base.check("超时 staging 标 failed 且记录原因",
                   conn.execute("SELECT status FROM dm_sync_batches WHERE run_id='m1-stale'").fetchone()[0] == "failed"
                   and "TTL" in (conn.execute("SELECT error FROM dm_sync_batches WHERE run_id='m1-stale'").fetchone()[0] or ""))
        base.check("过期 committed 只清正文不改状态",
                   conn.execute("SELECT status FROM dm_sync_batches WHERE run_id='m1-expired'").fetchone()[0] == "committed"
                   and _count(stage, "SELECT COUNT(*) FROM dm_sync_chunks WHERE run_id='m1-expired'") == 0)
        base.check("未过期 committed 暂存正文保留",
                   _count(stage, "SELECT COUNT(*) FROM dm_sync_rows WHERE run_id='m1-keep-01'") == 1)
        try:
            dm_incremental.apply_committed_batch(conn, "m1-expired")
            rejected = False
            msg = ""
        except sync_ledger.LedgerError as exc:
            rejected = exc.status == 409
            msg = str(exc)
        base.check("正文已清的 committed 拒落账且提示重新取数", rejected and "暂存正文可能已被清理" in msg, msg)
        applied = dm_incremental.apply_committed_batch(conn, "m1-keep-01", applied_by="unit-test")
        base.check("保留的 committed 可正常落账", applied.get("status") == "applied")
    finally:
        try:
            db.close_staging()
        except Exception:
            pass
        if conn is not None:
            conn.close()
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        db._local.conn = old[2]
        shutil.rmtree(tmp, ignore_errors=True)
    base.check("有效断言全部通过", base.FAILED == 0, "FAILED=%s" % base.FAILED)
    print("PASSED=%d FAILED=%d" % (base.PASSED, base.FAILED))
    return 0 if base.FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
