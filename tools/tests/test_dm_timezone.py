# -*- coding: utf-8 -*-
"""DM 窗口时区基础函数与历史台账时区回填离线测试（不联网、不碰正式库）。"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from backend.dm_sync import ledger as sync_ledger  # noqa: E402
from backend.dm_sync.timewindow import (  # noqa: E402
    SCHEDULER_CONFIG_META_KEY, effective_schedule_offset, format_utc,
    normalize_utc_offset, timezone_from_offset, window_to_utc,
)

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


def expect_value_error(name, fn):
    try:
        fn()
    except ValueError:
        check(name, True)
        return
    check(name, False, "没有抛出 ValueError")


def add_batch(conn, run_id, created_at, offset=None, window_end="2026-12-26 15:05:10"):
    conn.execute(
        "INSERT INTO dm_sync_batches(run_id, query_code, warehouse_code, schema_name, ds_id, mode, "
        "window_start, window_end, schedule_utc_offset, rows_sha256, columns_json, key_fields_json, "
        "manifest_json, manifest_sha256, status, created_at, updated_at, committed_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, "q", "WMWHSE1", "wmswh1", 5, "snapshot_and_dataset", window_end, window_end,
         offset, "x", "[]", "[]", "{}", "x", "committed", created_at, created_at, created_at),
    )


def add_apply(conn, run_id, offset=None):
    conn.execute(
        "INSERT INTO dm_ledger_applies(run_id, batch_rowid, query_code, warehouse_code, window_start, "
        "window_end, schedule_utc_offset, committed_at, applied_at, applied_by, counts_json) "
        "SELECT run_id, rowid, query_code, warehouse_code, window_start, window_end, ?, committed_at, "
        "created_at, 'test', '{}' FROM dm_sync_batches WHERE run_id=?",
        (offset, run_id),
    )


def main():
    # ---- 1. 纯函数 ----
    check("规范化北京时间", normalize_utc_offset("+08:00") == "+08:00")
    check("规范化东京时间", normalize_utc_offset("+09:00") == "+09:00")
    check("零偏移统一写作 +00:00", normalize_utc_offset("-00:00") == "+00:00")
    for bad in (None, "", "8:00", "+8:00", "UTC+8", "+24:00", "+14:01", "-12:01", " +08:00 "):
        expect_value_error("拒绝非法时区 %r" % (bad,), lambda b=bad: normalize_utc_offset(b))
    check("北京 06:15 = 前一天 UTC 22:15",
          format_utc(window_to_utc("2026-12-26 06:15:00", "+08:00")) == "2026-12-25 22:15:00 UTC")
    check("东京 06:30 = 前一天 UTC 21:30",
          format_utc(window_to_utc("2026-12-26 06:30:00", "+09:00")) == "2026-12-25 21:30:00 UTC")
    check("同一绝对时刻：北京 06:15 晚于东京 06:30",
          window_to_utc("2026-12-26 06:15:00", "+08:00")
          > window_to_utc("2026-12-26 06:30:00", "+09:00"))
    check("同一墙钟：东京 +09 对应 UTC 更早",
          window_to_utc("2026-12-26 09:00:00", "+09:00")
          < window_to_utc("2026-12-26 09:00:00", "+08:00"))
    check("UTC 展示格式", format_utc(window_to_utc("2026-12-26 06:15:00", "+08:00")) == "2026-12-25 22:15:00 UTC")
    check("时区对象可映射偏移", timezone_from_offset("+08:00").utcoffset(None).total_seconds() == 8 * 3600)
    for bad_win in ("", "2026-12-26", "2026-12-26T06:15:00", "2026-13-01 00:00:00", "not-a-date"):
        expect_value_error("拒绝非法窗口时间 %r" % (bad_win,), lambda w=bad_win: window_to_utc(w, "+08:00"))

    # ---- 2. 当前生效时区：缺省北京，读 meta 云端配置 ----
    tmp = tempfile.mkdtemp(prefix="dm_timezone_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        check("云端配置缺失时默认按北京时间", effective_schedule_offset(conn) == "+08:00")
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                     (SCHEDULER_CONFIG_META_KEY, json.dumps({"config": {"schedule_utc_offset": "+09:00"}})))
        check("读取云端已保存时区", effective_schedule_offset(conn) == "+09:00")
        conn.execute("UPDATE meta SET value=? WHERE key=?", ("{bad json", SCHEDULER_CONFIG_META_KEY))
        check("云端配置损坏时兜底北京时间", effective_schedule_offset(conn) == "+08:00")
        conn.execute("UPDATE meta SET value=? WHERE key=?",
                     (json.dumps({"config": {"schedule_utc_offset": "+25:00"}}), SCHEDULER_CONFIG_META_KEY))
        check("云端非法时区兜底北京时间", effective_schedule_offset(conn) == "+08:00")

        # ---- 2b. 创建批次：缺省取当前生效时区；显式值持久化；同键不同值 409 ----
        conn.execute("UPDATE meta SET value=? WHERE key=?",
                     (json.dumps({"config": {"schedule_utc_offset": "+09:00"}}), SCHEDULER_CONFIG_META_KEY))
        manifest = {"code": "tz_test", "ds_id": 5, "mode": "snapshot_and_dataset",
                    "target_table": "ship_lines", "columns": ["单号"], "key_fields": ["单号"]}
        body = {
            "run_id": "tz-create-1", "query_code": "tz_test", "warehouse_code": "WMWHSE1",
            "schema_name": "wmswh1", "ds_id": 5, "mode": "snapshot_and_dataset",
            "target_table": "ship_lines", "window_start": "2026-12-26 05:00:00",
            "window_end": "2026-12-26 06:00:00", "expected_rows": 1, "total_chunks": 1,
            "rows_sha256": "a" * 64, "columns": ["单号"], "key_fields": ["单号"], "catalog": manifest,
        }
        created = sync_ledger.create_batch(conn, body)
        row = sync_ledger.get_batch(conn, "tz-create-1")
        check("省略时区时批次取当时云端配置 +09:00 并持久化",
              created.get("duplicate") is False and row.get("schedule_utc_offset") == "+09:00", row.get("schedule_utc_offset"))
        conn.execute("UPDATE meta SET value=? WHERE key=?",
                     (json.dumps({"config": {"schedule_utc_offset": "+08:00"}}), SCHEDULER_CONFIG_META_KEY))
        dup = sync_ledger.create_batch(conn, body)
        check("切换北京时间后同一批次重试仍幂等（已保存 +09:00 不受当前配置影响）",
              dup.get("duplicate") is True
              and sync_ledger.get_batch(conn, "tz-create-1").get("schedule_utc_offset") == "+09:00", dup)
        try:
            sync_ledger.create_batch(conn, dict(body, schedule_utc_offset="+08:00"))
            check("同一 run_id 使用不同时区必须 409", False)
        except sync_ledger.LedgerError as exc:
            check("同一 run_id 使用不同时区必须 409", exc.status == 409, "status=%s msg=%s" % (exc.status, exc))
        try:
            sync_ledger.create_batch(conn, dict(body, run_id="tz-create-bad", schedule_utc_offset="+15:00"))
            check("创建接口显式非法时区必须 400", False)
        except sync_ledger.LedgerError as exc:
            check("创建接口显式非法时区必须 400", exc.status == 400, "status=%s msg=%s" % (exc.status, exc))

        # ---- 3. 历史台账时区回填 ----
        # 三条历史批次：东京、东京、切换后的北京；一条带显式 -05:00 的批次不得被覆盖。
        add_batch(conn, "old-jst-1", "2026-12-25 10:00:00")
        add_apply(conn, "old-jst-1")
        add_batch(conn, "old-jst-2", "2026-12-26 12:00:00")
        add_apply(conn, "old-jst-2")
        add_batch(conn, "new-bj", "2026-12-26 13:50:00")
        add_apply(conn, "new-bj")
        add_batch(conn, "explicit-other", "2026-12-26 14:00:00", offset="-05:00")
        add_apply(conn, "explicit-other", offset="-05:00")
        conn.execute(
            "INSERT INTO audit_log(ts, username, action, detail) VALUES(?,?,?,?)",
            ("2026-12-26 12:30:00", "管理员", "dm_sync.scheduler.update",
             json.dumps({"before": {"schedule_utc_offset": "+09:00"},
                         "after": {"schedule_utc_offset": "+09:00"}}, ensure_ascii=False)),
        )
        conn.execute(
            "INSERT INTO audit_log(ts, username, action, detail) VALUES(?,?,?,?)",
            ("2026-12-26 13:40:00", "管理员", "dm_sync.scheduler.update",
             json.dumps({"before": {"schedule_utc_offset": "+09:00"},
                         "after": {"schedule_utc_offset": "+08:00"}}, ensure_ascii=False)),
        )
        conn.execute(
            "INSERT INTO audit_log(ts, username, action, detail) VALUES(?,?,?,?)",
            ("2026-12-26 13:55:00", "管理员", "dm_sync.scheduler.update", "{bad json"),
        )
        conn.commit()
        db._migrate_dm_window_offsets(conn)
        batches = {r["run_id"]: r["schedule_utc_offset"]
                   for r in conn.execute("SELECT run_id, schedule_utc_offset FROM dm_sync_batches")}
        applies = {r["run_id"]: r["schedule_utc_offset"]
                   for r in conn.execute("SELECT run_id, schedule_utc_offset FROM dm_ledger_applies")}
        check("回填：北京配置保留前创建的批次按东京",
              batches.get("old-jst-1") == "+09:00" and batches.get("old-jst-2") == "+09:00", batches)
        check("回填：北京配置保存后创建的批次按北京", batches.get("new-bj") == "+08:00", batches)
        check("回填：显式写入的历史批次时区不被覆盖", batches.get("explicit-other") == "-05:00", batches)
        check("回填：applies 跟随对应批次时区（含显式）",
              applies.get("old-jst-1") == "+09:00" and applies.get("old-jst-2") == "+09:00"
              and applies.get("new-bj") == "+08:00" and applies.get("explicit-other") == "-05:00", applies)
        check("回填：批次台账两表一致", all(batches.get(k) == v for k, v in applies.items()))
        # 幂等与孤儿兜底。
        db._migrate_dm_window_offsets(conn)
        check("回填幂等：再次执行不改变任何值",
              {r["run_id"]: r["schedule_utc_offset"]
               for r in conn.execute("SELECT run_id, schedule_utc_offset FROM dm_sync_batches")} == batches)
        conn.execute("INSERT INTO dm_ledger_applies(run_id, batch_rowid, query_code, warehouse_code, "
                     "window_start, window_end, committed_at, applied_at, applied_by, counts_json) "
                     "VALUES('orphan',999,'q','WMWHSE1','2026-12-26 00:00:00','2026-12-26 00:00:00',"
                     "'2026-12-26 00:00:00','2026-12-26 00:00:00','test','{}')")
        db._migrate_dm_window_offsets(conn)
        orphan = conn.execute("SELECT schedule_utc_offset FROM dm_ledger_applies WHERE run_id='orphan'").fetchone()
        check("回填：无对应批次的孤儿台账兜底东京 +09:00", orphan["schedule_utc_offset"] == "+09:00", orphan)
    finally:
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
