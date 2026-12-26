# -*- coding: utf-8 -*-
"""M4.1 DM 增量落账端到端离线测试（假 DataDrive + 真实 SQLite 台账）。

跑的是正式 ``runner.run_task`` 路径：取数 -> 规范化 -> 建批 -> 分片 -> 提交 ->
apply；不联网、不读生产库。覆盖：
* run --apply 一次落账，账本与落账审计同时出现；
* 同一窗口重跑命中 committed 批次，apply 幂等、账本不重复；
* 提交后 apply 失败不回滚已 committed 的暂存批次，修正后重跑可直接落账；
* dry-run 与 --apply 不可混用。
"""
import logging
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import dm_incremental  # noqa: E402
from backend.core import db  # noqa: E402
from backend.dm_sync import ledger as sync_ledger  # noqa: E402
from tools.dm_sync.cloud_client import CloudClient  # noqa: E402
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


def ship_row(manifest, wms_no, line_no, status="拣货中"):
    row = {column: "" for column in manifest["columns"]}
    row.update({
        "wms单号": wms_no,
        "wms单行号": line_no,
        "状态": status,
        "是否需要回传erp": "是",
        "回传erp状态": "",
        "备件编码": "P-FLOW",
        "备件名称": "备件-FLOW",
        "订单数量": 1,
        "拣货数量": 1,
        "出库数量": 0,
        "金额": 10.5,
        "订单日期": "2026-12-26 06:30:00",
        "订单生成日期": "2026-12-26 05:00:00",
    })
    return row


def raw_rows(manifest, rows):
    """把规范化后的 canonical 行转成假 DataDrive 返回的原始列名行。"""
    mapping = registry.raw_columns_for(manifest)
    return [{mapping[column]: row[column] for column in manifest["columns"]} for row in rows]


class FakeMcp:
    def __init__(self, raw):
        self.raw = raw

    def initialize(self):
        return None

    def query_direct(self, sql, ds_id, max_rows, timeout=None):
        return [dict(row) for row in self.raw]


class LocalCloud:
    """用真实 dm_sync 台账与 dm_incremental 落账函数实现的“云端”。"""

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
    tmp = tempfile.mkdtemp(prefix="dm_incremental_flow_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        conn.execute("INSERT INTO wh_branch(name, code) VALUES ('流程测试分公司','FLOW')")
        branch_id = conn.execute("SELECT id FROM wh_branch WHERE code='FLOW'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (branch_id,))
        conn.execute(
            "INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
            "operator, started_at, completed_at) VALUES ('WMWHSE1', '2026-12-16 00:00:00', "
            "'2026-12-26 00:00:00', 'completed', 'online', 'flow-test', "
            "'2026-12-25 23:29:00', '2026-12-25 23:29:08')"
        )
        conn.commit()

        query = registry.load_query("ship_tracking")
        manifest = query["manifest"]
        warehouses = registry.load_warehouses()
        warehouse = registry.warehouse_by_code(warehouses, "WMWHSE1")
        logger = logging.getLogger("test_dm_incremental_flow")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        cloud = LocalCloud(conn)

        def make_factory(rows):
            payload = raw_rows(manifest, rows)
            return lambda timeout: FakeMcp(payload)

        def run(rows, start, end, apply=True):
            return runner.run_task(
                query, warehouse, start, end, 100, "", False, cloud,
                make_factory(rows), RetryPolicy(attempts=1), None,
                RetryPolicy(attempts=1), None, logger, apply=apply,
            )

        # ---- 1. 正常 run --apply：提交后同一调用内落账 --------------------
        first_rows = [ship_row(manifest, "FLOW-001", "1")]
        first = run(first_rows, "2026-12-26 06:00:00", "2026-12-26 07:00:00")
        check("run --apply 返回 status=applied",
              first.get("status") == "applied" and first.get("apply_counts", {}).get("inserted") == 1, first)
        row = conn.execute(
            "SELECT * FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='FLOW-001' AND line_no='1'"
        ).fetchone()
        check("应用后正式账本出现 DM 行（authority=dm）",
              row is not None and row["authority"] == "dm" and row["source"] == "dm", dict(row) if row else None)
        audit = conn.execute("SELECT * FROM dm_ledger_applies WHERE run_id=?", (first["run_id"],)).fetchone()
        check("应用后落账审计出现", audit is not None and audit["applied_by"] == "dm_sync",
              dict(audit) if audit else None)

        # ---- 2. 同窗口重跑：committed 批次复用，apply 幂等 ---------------------
        again = run(first_rows, "2026-12-26 06:00:00", "2026-12-26 07:00:00")
        check("重跑命中 committed 批次且 status=applied",
              again.get("status") == "applied" and again.get("duplicate_batch") is True
              and again.get("duplicate_apply") is True and again.get("run_id") == first["run_id"], again)
        check("重跑不新增账本行/审计行",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='FLOW-001'").fetchone()["c"] == 1
              and conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies WHERE run_id=?",
                               (first["run_id"],)).fetchone()["c"] == 1)

        # ---- 3. 暂存提交成功但 apply 失败：保留 committed，修正后可重试 ------------
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE1'")
        conn.commit()
        fail_rows = [ship_row(manifest, "FLOW-002", "1", status="复核中")]
        failed = run(fail_rows, "2026-12-26 07:00:00", "2026-12-26 08:00:00")
        check("apply 失败返回 failed 且带落账错误",
              failed.get("status") == "failed" and "增量落账失败" in failed.get("error", "")
              and "仓库未启用" in failed.get("error", ""), failed)
        batch = sync_ledger.get_batch(conn, failed["run_id"])
        check("apply 失败后批次仍是 committed（不回滚暂存）",
              batch.get("status") == "committed" and batch.get("stored_rows") == 1, batch)
        check("apply 失败不写正式账本/落账审计",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='FLOW-002'").fetchone()["c"] == 0
              and conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies WHERE run_id=?",
                               (failed["run_id"],)).fetchone()["c"] == 0)

        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE1'")
        conn.commit()
        retried = run(fail_rows, "2026-12-26 07:00:00", "2026-12-26 08:00:00")
        check("修正后同窗口重跑复用 committed 批次并成功落账",
              retried.get("status") == "applied" and retried.get("run_id") == failed["run_id"]
              and retried.get("duplicate_batch") is True and retried.get("duplicate_apply") is False
              and retried.get("apply_counts", {}).get("inserted") == 1, retried)
        row2 = conn.execute(
            "SELECT * FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='FLOW-002' AND line_no='1'"
        ).fetchone()
        check("重试成功后账本只有一条 FLOW-002 且为 DM 权属",
              row2 is not None and row2["authority"] == "dm"
              and conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='FLOW-002'").fetchone()["c"] == 1)

        # ---- 4. dry-run 不可与 apply 联用，且不会建批 ----------------------------
        rejected = False
        try:
            runner.run_sync(
                query_codes=["ship_tracking"], warehouse_codes=["WMWHSE1"],
                window_start="2026-12-26 06:00:00", window_end="2026-12-26 07:00:00",
                dry_run=True, apply=True, cloud=cloud,
            )
        except runner.RunnerError as exc:
            rejected = "dry-run 不能同时使用 --apply" in str(exc)
        check("dry-run 与 --apply 互斥并明确报错", rejected)
        check("互斥拒绝前未新增任何批次",
              conn.execute("SELECT COUNT(*) AS c FROM dm_sync_batches").fetchone()["c"] == 2,
              conn.execute("SELECT COUNT(*) AS c FROM dm_sync_batches").fetchone()["c"])

        # ---- 5. 云客户端 apply_batch 的 URL 编码与方法（不发网络） -------------
        client = CloudClient(base_url="http://127.0.0.1:9", token="unit-test-token", timeout=1)
        requests = []

        def fake_request(method, path, body=None, timeout=None):
            requests.append((method, path, body, timeout))
            return {"run_id": "inc/ship 1", "status": "applied", "duplicate": False}

        client._request = fake_request
        reply = client.apply_batch("inc/ship 1", timeout=17)
        check("CloudClient.apply_batch 用 POST 且 run_id 已 URL 编码",
              requests == [("POST", "/api/dm-sync/batches/inc%2Fship%201/apply", None, 17)]
              and reply.get("status") == "applied", requests)

        print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
        return 0 if FAILED == 0 else 1
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db.DB_PATH, db.DATA_DIR, previous = old
        db._local.conn = previous


if __name__ == "__main__":
    sys.exit(main())
