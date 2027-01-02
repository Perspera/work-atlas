# -*- coding: utf-8 -*-
"""snapshot_only 快照数据集离线测试（假 DataDrive + 真实临时主库/快照库）。"""
import logging
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import dm_incremental  # noqa: E402
from backend.core import db, snapshots  # noqa: E402
from backend.dm_sync import ledger as sync_ledger  # noqa: E402
from tools.dm_sync import registry, runner  # noqa: E402
from tools.dm_sync.resilience import RetryPolicy  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print("OK   " + name)
    else:
        FAILED += 1
        print("FAIL " + name + ((" :: " + str(detail)) if detail else ""))


class FakeMcp:
    def __init__(self, raw):
        self.raw = raw

    def initialize(self):
        return None

    def query_direct(self, sql, ds_id, max_rows, timeout=None):
        self.sql = sql
        self.max_rows = max_rows
        return [dict(row) for row in self.raw]


class LocalCloud:
    def __init__(self, conn):
        self.conn = conn

    def create_batch(self, payload):
        return sync_ledger.create_batch(self.conn, payload)

    def add_chunk(self, run_id, payload):
        return sync_ledger.add_chunk(self.conn, run_id, payload)

    def finalize(self, run_id, payload):
        return sync_ledger.finalize_batch(self.conn, run_id, payload)

    def apply_batch(self, run_id):
        return dm_incremental.apply_committed_batch(self.conn, run_id)

    def report_failure(self, payload):
        return sync_ledger.record_failure(self.conn, payload)


def main():
    tmp = tempfile.mkdtemp(prefix="dm_snapshot_only_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        conn.execute("INSERT INTO wh_branch(name, code) VALUES ('快照测试分公司','SNAP')")
        branch_id = conn.execute("SELECT id FROM wh_branch WHERE code='SNAP'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (branch_id,))
        conn.execute(
            "INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
            "operator, started_at, completed_at) VALUES ('WMWHSE1', '2026-12-16 00:00:00', "
            "'2026-12-26 00:00:00', 'completed', 'online', 'snapshot-test', "
            "'2026-12-25 23:29:00', '2026-12-25 23:29:08')"
        )
        conn.execute("INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
                     "operator, started_at, completed_at) VALUES ('WMWHSE2', '2026-12-16 00:00:00', "
                     "'2026-12-26 00:00:00', 'completed', 'online', 'snapshot-test', "
                     "'2026-12-25 23:29:00', '2026-12-25 23:29:08')")
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE2'", (branch_id,))
        logger = logging.getLogger("test_snapshot_only")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        cloud = LocalCloud(conn)
        queries = {code: registry.load_query(code) for code in snapshots.DATASETS}
        warehouses = registry.load_warehouses()
        wh1 = registry.warehouse_by_code(warehouses, "WMWHSE1")

        def run(code, rows, start, end, warehouse=wh1):
            return runner.run_task(
                queries[code], warehouse, start, end, 100, "", False, cloud,
                lambda timeout: FakeMcp(rows), RetryPolicy(attempts=1), None,
                RetryPolicy(attempts=1), None, logger, apply=True,
            )

        box_rows = [
            {"BIZ_DATE": "2026-12-20", "BOX_NO": "BOX-1", "LOAD_NO": None, "SKU": "SKU-A",
             "QTY": "3", "EXTERNAL_NO": "67600000001", "LOAD_TIME": None},
            {"BIZ_DATE": "2026-12-21", "BOX_NO": "BOX-2", "LOAD_NO": None, "SKU": "SKU-B",
             "QTY": 1, "EXTERNAL_NO": "W30000000002", "LOAD_TIME": None},
        ]
        first = run("box_unshipped", box_rows, "2026-12-20 00:00:00", "2026-12-30 00:00:00")
        check("快照任务 run --apply 成功", first.get("status") == "applied"
              and first.get("apply_counts", {}).get("snapshot_rows") == 2, first)
        snap = snapshots.connect(readonly=True)
        rows = [dict(r) for r in snap.execute("SELECT * FROM dm_box_unshipped ORDER BY box_no")]
        versions = [dict(r) for r in snap.execute("SELECT * FROM dm_snapshot_versions")]
        snap.close()
        check("快照表整仓写入 2 行且数量转为数值",
              len(rows) == 2 and rows[0]["qty"] == 3.0 and rows[1]["sku"] == "SKU-B", rows)
        check("快照版本行记录数据集/行数/批次",
              len(versions) == 1 and versions[0]["dataset"] == "box_unshipped"
              and versions[0]["row_count"] == 2 and versions[0]["batch_run_id"] == first["run_id"], versions)
        check("主库写 dm_ledger_applies 审计且未写业务账本表",
              conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies WHERE run_id=?",
                           (first["run_id"],)).fetchone()["c"] == 1
              and conn.execute("SELECT COUNT(*) AS c FROM dm_cutover_runs").fetchone()["c"] == 2)

        second_rows = [dict(box_rows[1], QTY="5")]
        second = run("box_unshipped", second_rows, "2026-12-21 00:00:00", "2026-12-31 00:00:00")
        snap = snapshots.connect(readonly=True)
        rows2 = [dict(r) for r in snap.execute("SELECT * FROM dm_box_unshipped")]
        ver2 = dict(snap.execute("SELECT * FROM dm_snapshot_versions WHERE dataset='box_unshipped'").fetchone())
        snap.close()
        check("第二次快照整仓替换（旧 BOX-1 消失、新值生效）",
              second.get("status") == "applied" and len(rows2) == 1 and rows2[0]["box_no"] == "BOX-2"
              and rows2[0]["qty"] == 5.0 and ver2["row_count"] == 1
              and ver2["batch_run_id"] == second["run_id"], (rows2, ver2))

        dup = dm_incremental.apply_committed_batch(conn, second["run_id"])
        check("同批次重复 apply 幂等返回首次快照结果",
              dup.get("duplicate") is True and dup.get("counts", {}).get("snapshot_rows") == 1, dup)

        # 其他两个数据集：直接验证存储层（键/派生列/替换/回滚）
        unrec = snapshots.connect()
        snapshots.replace_snapshot("unreceived_balance", "WMWHSE1", [
            {"asn_no": "0008195022", "sku": "B216F270108-0103", "asn_type": "01", "ext_prefix": "67",
             "entry_dt": "2026-11-23 17:41:36", "qty_expected": "78", "qty_received": "76"},
        ], {"rows_sha256": "x1", "run_id": "unit-unrec-1", "window_start": "s", "window_end": "e"})
        open_row = dict(unrec.execute("SELECT * FROM dm_unreceived_balance WHERE warehouse_code='WMWHSE1'").fetchone())
        check("未收结余写入 qty_open=expected-received", open_row["qty_open"] == 2.0, open_row)
        unrec.close()

        status = snapshots.connect()
        snapshots.replace_snapshot("box_status", "WMWHSE1", [
            {"load_id": "L1", "box_no": "B1", "load_time": "2026-12-20 10:00:00", "plate_no": "152****0000",
             "confirm_status": "1", "arrival_time": "2026-12-20 12:00:00", "sku": "S1",
             "qty": "2", "qty_received": "1", "asn_status": "9", "asn_open_qty": "3"},
        ], {"rows_sha256": "x2", "run_id": "unit-box-1", "window_start": "s", "window_end": "e"})
        snapshots.replace_snapshot("box_status", "WMWHSE1", [
            {"load_id": "L1", "box_no": "B1", "load_time": "2026-12-20 10:00:00", "plate_no": "152****0000",
             "confirm_status": "1", "arrival_time": "2026-12-20 12:00:00", "sku": "S1",
             "qty": "2", "qty_received": "2"},
        ], {"rows_sha256": "x2b", "run_id": "unit-box-1b", "window_start": "s", "window_end": "e"})
        preserved_asn = status.execute(
            "SELECT asn_status, asn_open_qty, qty_received FROM dm_box_status "
            "WHERE warehouse_code='WMWHSE1' AND box_no='B1'"
        ).fetchone()
        check("旧 manifest 批次缺 asn_status/asn_open_qty 时保留已有值",
              preserved_asn is not None and preserved_asn["asn_status"] == "9"
              and preserved_asn["asn_open_qty"] == 3.0
              and preserved_asn["qty_received"] == 2.0, dict(preserved_asn) if preserved_asn else None)
        before = status.execute("SELECT COUNT(*) AS c FROM dm_box_status WHERE warehouse_code='WMWHSE1'").fetchone()["c"]
        failed_replace = False
        try:
            snapshots.replace_snapshot("box_status", "WMWHSE1", [
                {"load_id": "L2", "box_no": "B2", "load_time": None, "plate_no": None,
                 "confirm_status": None, "arrival_time": None, "sku": "S2", "qty": "1", "qty_received": "0"},
                {"load_id": "L3", "box_no": "B2", "load_time": None, "plate_no": None,
                 "confirm_status": None, "arrival_time": None, "sku": "S2", "qty": "1", "qty_received": "0"},
            ], {"rows_sha256": "x3", "run_id": "unit-box-2", "window_start": "s", "window_end": "e"})
        except snapshots.SnapshotError:
            failed_replace = True
        after = status.execute("SELECT COUNT(*) AS c FROM dm_box_status WHERE warehouse_code='WMWHSE1'").fetchone()["c"]
        status.close()
        check("重复业务键被拒绝且旧快照保持不动", failed_replace and before == 1 and after == 1, (before, after))

        # manifest 模式/target_table 必须在云端落账前校验
        bad = False
        try:
            import json
            spec = snapshots.DATASETS["box_unshipped"]
            dm_incremental._validate_manifest({
                "query_code": "box_unshipped", "mode": "snapshot_only", "target_table": "ship_lines",
                "manifest_json": json.dumps({
                    "code": "box_unshipped", "mode": "snapshot_only", "target_table": "ship_lines",
                    "columns": spec["columns"], "key_fields": spec["key_fields"],
                }),
                "columns_json": json.dumps(spec["columns"]),
                "key_fields_json": json.dumps(spec["key_fields"]),
            })
        except Exception as exc:  # noqa: BLE001
            bad = "target_table" in str(exc)
        check("snapshot_only 携带 target_table 被拒绝", bad)
        box_spec = snapshots.DATASETS["box_status"]
        old_cols = [c for c in box_spec["columns"] if c not in ("asn_status", "asn_open_qty")]
        validation_error = None
        try:
            dm_incremental._validate_manifest({
                "query_code": "box_status", "mode": "snapshot_only",
                "manifest_json": json.dumps({
                    "code": "box_status", "mode": "snapshot_only", "columns": old_cols,
                    "key_fields": box_spec["key_fields"],
                }),
                "columns_json": json.dumps(old_cols),
                "key_fields_json": json.dumps(box_spec["key_fields"]),
            })
        except Exception as exc:  # noqa: BLE001
            validation_error = exc
        check("旧版同步机 manifest 缺少 optional_columns 时可校验通过",
              validation_error is None, validation_error)

        print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
        return 0 if FAILED == 0 else 1
    finally:
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, previous = old
        db._local.conn = previous


if __name__ == "__main__":
    sys.exit(main())
