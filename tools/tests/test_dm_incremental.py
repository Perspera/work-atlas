# -*- coding: utf-8 -*-
"""M4.1 DM 增量落账离线测试（不联网、不碰正式库）。

覆盖：切换/提交前置条件、整批摘要、幂等重复调用、旧行只读（不再接管）、DM 未终态更新、
终态冻结（旧行/DM 行）、键冲突整批回滚、批内失败不落审计、窗口与批次顺序闸门、
零行批次、发运与收货两条链路。
"""
import json
import os
import re
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import dm_incremental, dm_ledger  # noqa: E402
from backend.core import db  # noqa: E402
from backend.dm_sync import token as dm_token  # noqa: E402
from backend.dm_sync import ledger as sync_ledger  # noqa: E402
from api.dm_sync_mixin import DmSyncMixin  # noqa: E402
from api.runtime import ApiError, HUB  # noqa: E402
from tools.dm_sync import registry  # noqa: E402

PASSED = 0
FAILED = 0
SHIP = registry.load_query("ship_tracking")["manifest"]
INBOUND = registry.load_query("receipt_putaway")["manifest"]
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


def expect_rejected(name, fn, detail="", status=409):
    """调用必须抛出 LedgerError；返回异常文本。"""
    try:
        fn()
    except sync_ledger.LedgerError as exc:
        check(name, exc.status == status and (not detail or detail in str(exc)),
              "status=%s msg=%s" % (exc.status, exc))
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        check(name, False, "未抛 LedgerError: %r" % (exc,))
        return ""
    check(name, False, "调用成功了，但预期被拒绝")
    return ""


def ship_row(wms_no, line_no, status="拣货中", erp_required="是", erp_status="",
             part_code="P-SHIP", qty=1, order_date="2026-12-25 10:00:00"):
    row = {column: "" for column in SHIP["columns"]}
    row.update({
        "wms单号": wms_no,
        "wms单行号": line_no,
        "状态": status,
        "是否需要回传erp": erp_required,
        "回传erp状态": erp_status,
        "备件编码": part_code,
        "备件名称": "备件-" + part_code,
        "订单数量": qty,
        "拣货数量": qty,
        "出库数量": 0,
        "金额": 10.5,
        "订单日期": order_date,
        "订单生成日期": "2026-12-25 09:00:00",
    })
    return row


def inbound_row(recv_no, batch_no="B1", part_code="P-IN", lpn="LPN1",
                recv_time="2026-12-26 09:00:00", recv_qty=10, put_qty=0,
                put_time="", erp_status="未回传", erp_wh="广州主库"):
    row = {column: "" for column in INBOUND["columns"]}
    day = recv_time[:10]
    row.update({
        "收货单号": recv_no,
        "批次号": batch_no,
        "备件编码": part_code,
        "备件名称": "备件-" + part_code,
        "lpn": lpn,
        "erp仓库名称": erp_wh,
        "收货量": recv_qty,
        "上架量": put_qty,
        "收货日期": recv_time,
        "收货日期按天": day,
        "收货日期按月": recv_time[:7],
        "上架时间": put_time,
        "上架日期": put_time[:10] if put_time else "",
        "erp回传状态": erp_status,
    })
    return row


def insert_legacy(conn, query_code, row, now="2026-12-24 00:00:00"):
    """按旧文件导入的结果插一条 legacy 行（用于构造接管/冻结场景）。"""
    if query_code == dm_ledger.QUERY_SHIP:
        mapped = dm_ledger.normalized_to_db_row(query_code, row)
        cols = dm_ledger._ship_columns()
        mapped.update({
            "warehouse_code": WH["warehouse_code"], "source": "wms_file", "authority": "legacy",
            "fact_key": dm_ledger.legacy_ship_fact_key(row.get("wms单号"), row.get("wms单行号")),
            "updated_at": now,
        })
        cur = conn.execute(
            "INSERT INTO ship_lines(%s) VALUES(%s)" % (", ".join(cols), ", ".join("?" * len(cols))),
            [mapped.get(c) for c in cols],
        )
    else:
        mapped = dm_ledger.normalized_to_db_row(query_code, row)
        line_key = dm_ledger.legacy_inbound_line_key(row)
        mapped.update({
            "warehouse_code": WH["warehouse_code"], "source": "wms_file", "authority": "legacy",
            "fact_key": dm_ledger.legacy_inbound_fact_key(line_key), "line_key": line_key,
        })
        cols = dm_ledger._inbound_columns()
        cur = conn.execute(
            "INSERT INTO inbound_lines(%s) VALUES(%s)" % (", ".join(cols), ", ".join("?" * len(cols))),
            [mapped.get(c) for c in cols],
        )
    conn.commit()
    return cur.lastrowid


def create_committed(conn, query_code, rows, run_id, window_end="2026-12-26 05:00:00",
                     committed_at=COMMITTED_AT, finalize=True, schedule_utc_offset=None):
    manifest = SHIP if query_code == dm_ledger.QUERY_SHIP else INBOUND
    body = {
        "run_id": run_id,
        "query_code": query_code,
        "warehouse_code": WH["warehouse_code"],
        "schema_name": WH["schema_name"],
        "ds_id": WH["ds_id"],
        "mode": manifest["mode"],
        "target_table": manifest["target_table"],
        "window_start": "2026-12-26 00:00:00",
        "window_end": window_end,
        "expected_rows": len(rows),
        "total_chunks": 1 if rows else 0,
        "rows_sha256": sync_ledger.rows_digest(rows),
        "columns": manifest["columns"],
        "key_fields": manifest["key_fields"],
        "catalog": manifest,
    }
    if schedule_utc_offset is not None:
        body["schedule_utc_offset"] = schedule_utc_offset
    created = sync_ledger.create_batch(conn, body)
    check("批次 %s 创建成功（非重复）" % run_id, not created.get("duplicate"))
    if rows:
        sync_ledger.add_chunk(conn, run_id, {
            "chunk_index": 0, "row_start": 0, "rows": rows,
        })
    if finalize:
        result = sync_ledger.finalize_batch(conn, run_id, {
            "row_count": len(rows), "total_chunks": 1 if rows else 0,
            "rows_sha256": sync_ledger.rows_digest(rows),
        })
        check("批次 %s 已提交" % run_id, result.get("status") == "committed", result)
        conn.execute("UPDATE dm_sync_batches SET committed_at=? WHERE run_id=?", (committed_at, run_id))
        conn.commit()
    return manifest


def audit(conn, run_id):
    return conn.execute("SELECT * FROM dm_ledger_applies WHERE run_id=?", (run_id,)).fetchone()


def get_row(conn, table, row_id):
    return dict(conn.execute("SELECT * FROM %s WHERE id=?" % table, (row_id,)).fetchone())


class FakeMachineRequest(DmSyncMixin):
    """直接调用 DmSyncMixin 的机器接口处理器，覆盖 token/审计/响应封装。"""

    def __init__(self, conn, token):
        self.conn = conn
        self.headers = {"X-DM-Token": token}
        self.path = ""
        self.outputs = []

    def read_json(self):
        return {}

    def json_out(self, result):
        self.outputs.append(result)

    def client_ip(self):
        return "127.0.0.1"


def main():
    tmp = tempfile.mkdtemp(prefix="dm_incremental_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        # 仓库必须已归属分公司且启用；切换台账初始为空。
        conn.execute("INSERT INTO wh_branch(name, code) VALUES (?,?)", ("测试分公司", "TEST"))
        branch_id = conn.execute("SELECT id FROM wh_branch WHERE name='测试分公司'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (branch_id,))
        conn.commit()

        # ---- 1. 切换前/未提交批次拒绝，且不落审计、不写账本 ----------------
        row_a1 = ship_row("A001", "1")
        create_committed(conn, dm_ledger.QUERY_SHIP, [row_a1], "inc-ship-0001",
                         window_end="2026-12-26 01:00:00")
        expect_rejected("未完成线上切换时拒绝落账",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-0001"),
                        "尚未完成线上切换")
        check("切换前拒绝不写账本", conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == 0)
        check("切换前拒绝不写审计", conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies").fetchone()["c"] == 0)

        # 补一条已完成的 online 切换记录（时间早于批次 committed_at）。
        conn.execute(
            "INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
            "operator, started_at, completed_at) VALUES ('WMWHSE1', '2026-12-16 00:00:00', "
            "'2026-12-26 00:00:00', 'completed', 'online', 'unit-test', "
            "'2026-12-25 23:29:00', '2026-12-25 23:29:08')"
        )
        conn.commit()

        # staging 批次仍不可落账。
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("STAGE-001", "1")],
                         "inc-ship-stage", window_end="2026-12-26 01:10:00", finalize=False)
        expect_rejected("staging 批次不可落账",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-stage"),
                        "仅 committed")
        check("staging 拒绝不写审计", audit(conn, "inc-ship-stage") is None)

        # 仓库停用（只有确认已切流才可落账）。
        conn.execute("UPDATE wh_warehouse SET enabled=0 WHERE code='WMWHSE1'")
        conn.commit()
        expect_rejected("停用仓库拒绝落账",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-0001"),
                        "仓库未启用")
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE1'")
        conn.commit()

        # ---- 2. 首次正常落账 + 幂等重复调用 -------------------------------
        first = dm_incremental.apply_committed_batch(conn, "inc-ship-0001", applied_by="unit-test")
        check("首次落账 status=applied / duplicate=False",
              first.get("status") == "applied" and first.get("duplicate") is False, first)
        check("首次落账计数 incoming=1 inserted=1",
              first["counts"].get("incoming_rows") == 1 and first["counts"].get("inserted") == 1,
              first.get("counts"))
        a_row = conn.execute(
            "SELECT * FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='A001' AND line_no='1'"
        ).fetchone()
        check("DM 新行落账 authority=dm / fact_key=dm", a_row is not None and a_row["authority"] == "dm"
              and a_row["fact_key"] == dm_ledger.dm_fact_key("WMWHSE1", SHIP, row_a1),
              dict(a_row) if a_row else None)
        check("落账审计写入", audit(conn, "inc-ship-0001") is not None)
        check("get_apply 返回同样结果", dm_incremental.get_apply(conn, "inc-ship-0001")["applied_at"] == first["applied_at"])
        check("list_applies 可按仓/查询过滤",
              any(x["run_id"] == "inc-ship-0001" for x in dm_incremental.list_applies(conn, "WMWHSE1", "ship_tracking")))

        dup = dm_incremental.apply_committed_batch(conn, "inc-ship-0001")
        check("重复 apply 幂等 duplicate=True 且 applied_at 不变",
              dup.get("duplicate") is True and dup.get("applied_at") == first["applied_at"]
              and dup.get("counts") == first.get("counts"), dup)
        check("重复 apply 未增加账本行/审计行",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='A001'").fetchone()["c"] == 1
              and conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies WHERE run_id='inc-ship-0001'").fetchone()["c"] == 1)

        # ---- 3. 提交后数据被篡改必须拒绝（整批摘要闸门） --------------------
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("TAMPER-001", "1")],
                         "inc-ship-tamper", window_end="2026-12-26 01:30:00")
        stage = db.staging_connect()
        tampered = stage.execute(
            "SELECT row_json FROM dm_sync_rows WHERE run_id='inc-ship-tamper' AND row_index=0"
        ).fetchone()
        obj = json.loads(tampered["row_json"])
        obj["状态"] = "关闭"
        stage.execute(
            "UPDATE dm_sync_rows SET row_json=? WHERE run_id='inc-ship-tamper' AND row_index=0",
            (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")),),
        )
        stage.commit()
        expect_rejected("落账前核对整批摘要，识别篡改",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-tamper"),
                        "摘要")
        check("篡改批次未写账本/审计",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='TAMPER-001'").fetchone()["c"] == 0
              and audit(conn, "inc-ship-tamper") is None)

        # ---- 4. 发运增量：旧行只读、冻结旧终态、更新 DM 未终态、插入新 DM ----
        leg_open = ship_row("LEG-OPEN", "1", status="拣货中", erp_required="是", erp_status="",
                            part_code="OLD-OPEN", qty=2)
        leg_term = ship_row("LEG-TERM", "1", status="已全部发运", erp_required="否", erp_status="",
                            part_code="OLD-TERM", qty=3)
        leg_open_id = insert_legacy(conn, dm_ledger.QUERY_SHIP, leg_open)
        leg_term_id = insert_legacy(conn, dm_ledger.QUERY_SHIP, leg_term)

        row_leg_open2 = ship_row("LEG-OPEN", "1", status="复核中", erp_required="是", erp_status="",
                                 part_code="DM-OPEN", qty=5)
        row_leg_term2 = ship_row("LEG-TERM", "1", status="拣货中", erp_required="是", erp_status="",
                                 part_code="TRY-CHANGE", qty=99)
        row_a1_v2 = ship_row("A001", "1", status="复核中", erp_required="是", erp_status="",
                             part_code="P-UPDATED", qty=7)
        row_new = ship_row("NEW-001", "1", part_code="P-NEW", qty=4)
        create_committed(conn, dm_ledger.QUERY_SHIP,
                         [row_leg_open2, row_leg_term2, row_a1_v2, row_new],
                         "inc-ship-0002", window_end="2026-12-26 02:00:00")
        second = dm_incremental.apply_committed_batch(conn, "inc-ship-0002")
        c2 = second["counts"]
        check("增量只读旧行/更新/插入/冻结计数正确",
              c2.get("incoming_rows") == 4 and c2.get("taken_over") == 0 and c2.get("updated") == 1
              and c2.get("inserted") == 1 and c2.get("frozen_legacy") == 1
              and c2.get("skipped_legacy") == 1 and c2.get("frozen_dm") == 0
              and not c2.get("conflicts"), c2)
        kept_legacy = get_row(conn, "ship_lines", leg_open_id)
        check("旧未完成行业务已确认只读，不被增量接管或改写",
              kept_legacy["authority"] == "legacy" and kept_legacy["part_code"] == "OLD-OPEN"
              and float(kept_legacy["qty"]) == 2.0 and kept_legacy["status"] == "拣货中", kept_legacy)
        frozen = get_row(conn, "ship_lines", leg_term_id)
        check("旧终态行冻结不改业务字段/权属",
              frozen["authority"] == "legacy" and frozen["part_code"] == "OLD-TERM"
              and float(frozen["qty"]) == 3.0 and frozen["status"] == "已全部发运", frozen)
        updated_a = conn.execute(
            "SELECT * FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='A001' AND line_no='1'"
        ).fetchone()
        check("已有 DM 未终态行更新为最新值",
              updated_a["id"] == a_row["id"] and updated_a["authority"] == "dm" and updated_a["part_code"] == "P-UPDATED"
              and float(updated_a["qty"]) == 7.0 and updated_a["status"] == "复核中", dict(updated_a))
        check("新 DM 行插入",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='NEW-001' AND authority='dm'").fetchone()["c"] == 1)

        # ---- 5. DM 行进入终态后再下发回退值 → frozen_dm -----------------------
        row_new_done = ship_row("NEW-001", "1", status="关闭", erp_required="否", erp_status="",
                                part_code="DM-CLOSED", qty=4)
        row_a1_done = ship_row("A001", "1", status="已全部发运", erp_required="是",
                               erp_status="回传ERP成功", part_code="DM-FINAL", qty=7)
        create_committed(conn, dm_ledger.QUERY_SHIP, [row_a1_done, row_new_done],
                         "inc-ship-0003", window_end="2026-12-26 03:00:00")
        third = dm_incremental.apply_committed_batch(conn, "inc-ship-0003")
        c3 = third["counts"]
        check("DM 未终态→终态更新计数 updated=2",
              c3.get("updated") == 2 and c3.get("frozen_dm") == 0, c3)
        a1_done = get_row(conn, "ship_lines", a_row["id"])
        check("DM A001 达到终态并保持 id", a1_done["authority"] == "dm"
              and a1_done["status"] == "已全部发运" and a1_done["part_code"] == "DM-FINAL", a1_done)
        new_done = conn.execute(
            "SELECT * FROM ship_lines WHERE warehouse_code='WMWHSE1' AND wms_no='NEW-001' AND line_no='1'"
        ).fetchone()
        check("DM 新行 NEW-001 达到关闭终态",
              new_done["authority"] == "dm" and new_done["status"] == "关闭"
              and new_done["part_code"] == "DM-CLOSED", dict(new_done))
        before_regress = get_row(conn, "ship_lines", a_row["id"])

        row_regress = ship_row("A001", "1", status="拣货中", erp_required="是", erp_status="",
                               part_code="REGRESS", qty=1)
        create_committed(conn, dm_ledger.QUERY_SHIP, [row_regress],
                         "inc-ship-0004", window_end="2026-12-26 04:00:00")
        fourth = dm_incremental.apply_committed_batch(conn, "inc-ship-0004")
        c4 = fourth["counts"]
        check("DM 终态行冻结 frozen_dm=1 updated=0",
              c4.get("frozen_dm") == 1 and c4.get("updated") == 0 and c4.get("inserted") == 0, c4)
        after_regress = get_row(conn, "ship_lines", a_row["id"])
        check("终态 DM 行不因回退批次改变",
              after_regress["status"] == "已全部发运" and after_regress["part_code"] == "DM-FINAL"
              and after_regress["updated_at"] == before_regress["updated_at"], after_regress)

        # ---- 6. 同一业务键 DM/旧行并存：按 DM 行权威处理，旧行只读 -----------------
        # 生产场景：切换后旧文件行仍在库中，DM 新行与其长期并存且 id 不同。
        # 增量落账不得再把它当作接管冲突；DM 终态继续冻结，legacy 旧行字节不变。
        dup_legacy_id = insert_legacy(conn, dm_ledger.QUERY_SHIP,
                                      ship_row("A001", "1", status="拣货中", part_code="DUP-LEGACY"))
        legacy_before = get_row(conn, "ship_lines", dup_legacy_id)
        rollback_row = ship_row("ROLLBACK-001", "1")
        create_committed(conn, dm_ledger.QUERY_SHIP, [rollback_row, ship_row("A001", "1")],
                         "inc-ship-conflict", window_end="2026-12-26 04:30:00")
        coexist = dm_incremental.apply_committed_batch(conn, "inc-ship-conflict")
        cc = coexist["counts"]
        check("增量中同业务键 DM/旧行并存不再报冲突，按 DM 行权威处理",
              coexist.get("status") == "applied" and cc.get("incoming_rows") == 2
              and cc.get("frozen_dm") == 1 and cc.get("inserted") == 1
              and not cc.get("conflicts"), cc)
        check("并存场景批内其他新行正常落库并写审计",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='ROLLBACK-001' AND authority='dm'").fetchone()["c"] == 1
              and audit(conn, "inc-ship-conflict") is not None)
        dm_after_coexist = get_row(conn, "ship_lines", a_row["id"])
        legacy_after_coexist = get_row(conn, "ship_lines", dup_legacy_id)
        check("并存场景 DM 终态行不被回退，legacy 行保持不变",
              dm_after_coexist["authority"] == "dm"
              and dm_after_coexist["status"] == "已全部发运"
              and dm_after_coexist["part_code"] == "DM-FINAL"
              and legacy_after_coexist["authority"] == "legacy"
              and legacy_after_coexist["part_code"] == "DUP-LEGACY"
              and legacy_after_coexist["updated_at"] == legacy_before["updated_at"],
              (dm_after_coexist, legacy_after_coexist))
        conn.execute("DELETE FROM ship_lines WHERE id=?", (dup_legacy_id,))
        conn.commit()

        # ---- 7. 窗口与创建顺序闸门 --------------------------------------------
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("STALE-WIN", "1")],
                         "inc-ship-stale-window", window_end="2026-12-26 03:30:00")
        expect_rejected("窗口截止早于已落账窗口 → 拒绝",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-stale-window"),
                        "窗口过旧")
        check("旧窗口拒绝不写行/审计",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='STALE-WIN'").fetchone()["c"] == 0
              and audit(conn, "inc-ship-stale-window") is None)

        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("ORDER-C", "1")],
                         "inc-ship-order-c", window_end="2026-12-26 05:00:00")
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("ORDER-D", "1")],
                         "inc-ship-order-d", window_end="2026-12-26 05:00:00")
        d_result = dm_incremental.apply_committed_batch(conn, "inc-ship-order-d")
        check("先落账后创建的大 rowid 批次成功", d_result["counts"].get("inserted") == 1, d_result.get("counts"))
        expect_rejected("更早创建的旧批次不得覆盖新批次",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-order-c"),
                        "批次顺序过旧")
        check("旧创建顺序拒绝不写行/审计",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='ORDER-C'").fetchone()["c"] == 0
              and audit(conn, "inc-ship-order-c") is None)

        # ---- 8. 零行批次也能成功落账并推进窗口水位 ----------------------------
        create_committed(conn, dm_ledger.QUERY_SHIP, [], "inc-ship-empty",
                         window_end="2026-12-26 05:10:00")
        before_count = conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"]
        empty_result = dm_incremental.apply_committed_batch(conn, "inc-ship-empty")
        ec = empty_result["counts"]
        check("零行批次成功且计数全 0",
              empty_result["status"] == "applied" and ec.get("incoming_rows") == 0
              and ec.get("inserted") == 0 and ec.get("updated") == 0, ec)
        check("零行批次不改账本行但写审计",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"] == before_count
              and audit(conn, "inc-ship-empty") is not None)

        # ---- 8b. 时区切换：窗口按 UTC 绝对时刻比较，不再直接比较墙钟字符串 ----
        try:
            create_committed(conn, dm_ledger.QUERY_SHIP, [], "inc-ship-bad-offset",
                             window_end="2026-12-26 06:40:00", schedule_utc_offset="+24:00")
            check("非法批次时区必须被创建接口拒绝", False)
        except Exception as exc:  # noqa: BLE001
            check("非法批次时区必须被创建接口拒绝", "schedule_utc_offset" in str(exc), str(exc))

        # 东京 06:30 = UTC 21:30，晚于当前水位（北京 05:10 = UTC 21:10）。
        create_committed(conn, dm_ledger.QUERY_SHIP, [], "inc-ship-jst-base",
                         window_end="2026-12-26 06:30:00", schedule_utc_offset="+09:00")
        jst_base = dm_incremental.apply_committed_batch(conn, "inc-ship-jst-base")
        check("时区切换：UTC 更晚的东京窗口成功并记录 +09:00",
              jst_base["status"] == "applied" and jst_base.get("schedule_utc_offset") == "+09:00",
              jst_base)

        # 北京 06:15（墙钟早于 06:30，但 UTC 22:15 晚于 21:30）→ 必须放行，防止切回北京时永久卡死。
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("TZ-ALLOW", "1")],
                         "inc-ship-tz-allow", window_end="2026-12-26 06:15:00",
                         schedule_utc_offset="+08:00")
        tz_allow = dm_incremental.apply_committed_batch(conn, "inc-ship-tz-allow")
        check("时区切换：墙钟更早但 UTC 更晚的北京窗口成功并记录 +08:00",
              tz_allow["status"] == "applied" and tz_allow["counts"].get("inserted") == 1
              and tz_allow.get("schedule_utc_offset") == "+08:00", tz_allow)

        # 东京 06:50（墙钟晚于 06:15，但 UTC 21:50 早于 22:15）→ 必须拒绝。
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("TZ-REJECT", "1")],
                         "inc-ship-tz-reject", window_end="2026-12-26 06:50:00",
                         schedule_utc_offset="+09:00")
        expect_rejected("时区切换：墙钟更晚但 UTC 更早的东京窗口被拒",
                        lambda: dm_incremental.apply_committed_batch(conn, "inc-ship-tz-reject"),
                        "窗口过旧")
        check("时区旧窗口拒绝不写行/审计且不推进水位",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='TZ-REJECT'").fetchone()["c"] == 0
              and audit(conn, "inc-ship-tz-reject") is None
              and conn.execute("SELECT window_end FROM dm_ledger_applies "
                               "WHERE run_id='inc-ship-tz-allow'").fetchone()["window_end"] == "2026-12-26 06:15:00")

        # ---- 9. 收货链路：旧行只读、旧终态冻结、DM 终态冻结 ---------------------
        in_leg_open = inbound_row("R-LEG-OPEN", recv_qty=10, put_qty=5,
                                  put_time="2026-12-26 11:00:00", erp_status="部分回传")
        in_leg_term = inbound_row("R-LEG-TERM", part_code="P-IN-T", recv_qty=10, put_qty=10,
                                  put_time="2026-12-26 11:00:00", erp_status="全部成功")
        in_open_id = insert_legacy(conn, dm_ledger.QUERY_INBOUND, in_leg_open)
        in_term_id = insert_legacy(conn, dm_ledger.QUERY_INBOUND, in_leg_term)

        in_open2 = inbound_row("R-LEG-OPEN", recv_qty=10, put_qty=10,
                               put_time="2026-12-26 12:00:00", erp_status="全部成功")
        in_term2 = inbound_row("R-LEG-TERM", part_code="P-IN-T", recv_qty=10, put_qty=0,
                               put_time="", erp_status="未回传")
        in_new = inbound_row("R-NEW", part_code="P-IN-N", recv_qty=8, put_qty=0,
                             erp_status="未回传")
        create_committed(conn, dm_ledger.QUERY_INBOUND, [in_open2, in_term2, in_new],
                         "inc-in-0001", window_end="2026-12-26 02:00:00")
        in_first = dm_incremental.apply_committed_batch(conn, "inc-in-0001")
        ic1 = in_first["counts"]
        check("收货首次增量计数（skipped_legacy1/frozen_legacy1/insert1）",
              ic1.get("incoming_rows") == 3 and ic1.get("taken_over") == 0 and ic1.get("inserted") == 1
              and ic1.get("frozen_legacy") == 1 and ic1.get("skipped_legacy") == 1
              and ic1.get("updated") == 0, ic1)
        in_leg_open = get_row(conn, "inbound_lines", in_open_id)
        check("旧收货未完成行不被增量接管，保持只读",
              in_leg_open["authority"] == "legacy" and float(in_leg_open["qty_put"]) == 5.0
              and in_leg_open["erp_status"] == "部分回传",
              in_leg_open)
        in_frozen = get_row(conn, "inbound_lines", in_term_id)
        check("旧收货终态行冻结", in_frozen["authority"] == "legacy"
              and float(in_frozen["qty_put"]) == 10.0 and in_frozen["erp_status"] == "全部成功", in_frozen)
        check("收货新 DM 行插入",
              conn.execute("SELECT COUNT(*) AS c FROM inbound_lines WHERE recv_no='R-NEW' AND authority='dm'").fetchone()["c"] == 1)
        in_new_id = conn.execute(
            "SELECT id FROM inbound_lines WHERE recv_no='R-NEW' AND authority='dm'"
        ).fetchone()["id"]
        in_new_done = inbound_row("R-NEW", part_code="P-IN-N", recv_qty=8, put_qty=8,
                                  put_time="2026-12-26 12:00:00", erp_status="全部成功")
        in_leg_regress = inbound_row("R-LEG-OPEN", recv_qty=10, put_qty=0, put_time="",
                                     erp_status="未回传")
        create_committed(conn, dm_ledger.QUERY_INBOUND, [in_new_done, in_leg_regress],
                         "inc-in-0002", window_end="2026-12-26 03:00:00")
        in_second = dm_incremental.apply_committed_batch(conn, "inc-in-0002")
        check("收货增量：DM 未终态→终态更新 1、旧未完成行继续只读",
              in_second["counts"].get("updated") == 1
              and in_second["counts"].get("skipped_legacy") == 1
              and in_second["counts"].get("frozen_dm") == 0, in_second["counts"])
        before_in = get_row(conn, "inbound_lines", in_new_id)

        in_regress = inbound_row("R-LEG-OPEN", recv_qty=10, put_qty=0, put_time="",
                                 erp_status="未回传")
        in_regress_new = inbound_row("R-NEW", part_code="P-IN-N", recv_qty=8, put_qty=0, put_time="",
                                     erp_status="未回传")
        create_committed(conn, dm_ledger.QUERY_INBOUND, [in_regress_new],
                         "inc-in-0003", window_end="2026-12-26 04:00:00")
        in_third = dm_incremental.apply_committed_batch(conn, "inc-in-0003")
        check("收货 DM 终态冻结", in_third["counts"].get("frozen_dm") == 1
              and in_third["counts"].get("updated") == 0, in_third["counts"])
        after_in = get_row(conn, "inbound_lines", in_new_id)
        check("收货终态值不回退", float(after_in["qty_put"]) == 8.0 and after_in["erp_status"] == "全部成功"
              and after_in["authority"] == "dm" and after_in["id"] == before_in["id"], after_in)

        # 核对没有新增多余行
        check("最终 dm_ledger_applies 数量为 12",
              conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies").fetchone()["c"] == 12,
              conn.execute("SELECT run_id FROM dm_ledger_applies ORDER BY batch_rowid").fetchall())

        # ---- 10. HTTP 机器接口：token 鉴权后 apply，管理详情回显落账摘要 ----------
        token = dm_token.rotate(conn)["token"]
        create_committed(conn, dm_ledger.QUERY_SHIP, [ship_row("HTTP-001", "1")],
                         "inc-ship-http", window_end="2026-12-26 06:30:00",
                         schedule_utc_offset="+08:00")
        http = FakeMachineRequest(conn, token)
        events = HUB.register()
        # Hub 生产语义是按 MIN_INTERVAL 合并且随机错峰；测试只验证一次 apply
        # 广播了最新版本，因此关闭节流/错峰，保证断言不依赖定时器。
        old_min_interval, old_spread = HUB.MIN_INTERVAL, HUB.SPREAD
        HUB.MIN_INTERVAL = 0.0
        HUB.SPREAD = 0.0
        version_before = db.get_version(conn)
        handled = http.handle_dm_sync_machine(
            "POST", "/api/dm-sync/batches/inc-ship-http/apply"
        )
        result = http.outputs[-1] if http.outputs else {}
        check("机器接口 POST apply 返回 applied=新落账",
              handled is True and result.get("status") == "applied"
              and result.get("duplicate") is False and result.get("counts", {}).get("inserted") == 1,
              result)
        check("机器接口 apply 后账本已写入且 token last_used_at 更新",
              conn.execute("SELECT COUNT(*) AS c FROM ship_lines WHERE wms_no='HTTP-001' AND authority='dm'").fetchone()["c"] == 1
              and dm_token.status(conn).get("last_used_at"), dm_token.status(conn))
        version_after = db.get_version(conn)
        event = None if events.empty() else events.get_nowait()
        check("机器接口 apply 推进数据版本并 SSE 广播最新版本",
              version_after == version_before + 1 and event is not None
              and event.get("version") == version_after
              and event.get("scope") == "warehouse:" + result.get("warehouse_code", ""),
              (version_before, version_after, event))
        check("机器接口 apply 只推进该仓 scoped 版本",
              db.get_version(conn, "warehouse:" + result.get("warehouse_code", "")) >= 2,
              (result.get("warehouse_code"),
               db.get_version(conn, "warehouse:" + result.get("warehouse_code", ""))))

        handled2 = http.handle_dm_sync_machine(
            "POST", "/api/dm-sync/batches/inc-ship-http/apply"
        )
        result2 = http.outputs[-1]
        check("机器接口重复 apply 幂等 duplicate=True",
              handled2 is True and result2.get("duplicate") is True
              and result2.get("applied_at") == result.get("applied_at"), result2)
        check("重复 apply 不重复推进版本或广播",
              db.get_version(conn) == version_after and events.empty(),
              (version_after, db.get_version(conn)))
        HUB.MIN_INTERVAL, HUB.SPREAD = old_min_interval, old_spread
        HUB.unregister(events)

        http.api_dm_sync_batch_detail(
            re.match(r"^/api/dm-sync/batches/([^/]+)$", "/api/dm-sync/batches/inc-ship-http"),
            {},
        )
        detail = http.outputs[-1]
        check("管理批次详情带 ledger_apply 摘要",
              isinstance(detail.get("ledger_apply"), dict)
              and detail["ledger_apply"].get("run_id") == "inc-ship-http"
              and detail["ledger_apply"].get("counts", {}).get("inserted") == 1, detail.get("ledger_apply"))

        bad = FakeMachineRequest(conn, "wrong-token")
        bad_rejected = False
        try:
            bad.handle_dm_sync_machine("POST", "/api/dm-sync/batches/inc-ship-http/apply")
        except ApiError as exc:
            bad_rejected = exc.status == 401
        check("机器接口错误 token 返回 401 且不落账", bad_rejected)
        check("最终 dm_ledger_applies 数量为 13",
              conn.execute("SELECT COUNT(*) AS c FROM dm_ledger_applies").fetchone()["c"] == 13)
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
