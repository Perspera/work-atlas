#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M4 广州试点：离线副本演练。

流程（不接触正式库，不停止旧下载任务）：
  正式库只读 sqlite backup → source_snapshot.db → 复制 rehearsal.db → db.init_db()
  → pre_cutover_backup.db → preflight_cutover（只读）
  → apply_cutover（单事务接管 + 回滚校验）
  → 复制 pre_cutover_backup.db 到 rollback_check.db，校验回滚指纹
  → report.json

演练通过后才能另约时间窗执行线上切换；本脚本不部署、不写正式库。
"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import m4_cutover as cutover  # noqa: E402
from backend.core import db, warehouses  # noqa: E402
from backend.collect import ingest  # noqa: E402
from tools.dm_sync import registry  # noqa: E402

TABLE_BY_Q = cutover.QUERY_TABLES
QUERY_ORDER = cutover.QUERY_ORDER
DEFAULT_ROWS_FILE = ROOT / "data" / "rehearsal" / "dm_rows_20261225.json.gz"


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg):
    print("[%s] %s" % (_now(), msg), flush=True)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _ro_uri(path):
    return Path(path).resolve().as_uri() + "?mode=ro"


def _quick_check(path):
    c = sqlite3.connect(str(path), timeout=30)
    try:
        r = c.execute("PRAGMA quick_check").fetchone()
        return str(r[0]) if r else "no-result"
    finally:
        c.close()


def _source_summary(path, wh):
    """只读连接查看正式库/快照的账本基线（不执行 init_db）。"""
    c = sqlite3.connect(_ro_uri(path), uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        out = {"queries": {}, "warehouse": None}
        try:
            w = c.execute(
                "SELECT code, name, schema_name, ds_id, branch_id, enabled, data_start_on "
                "FROM wh_warehouse WHERE code=?", (wh,)
            ).fetchone()
            out["warehouse"] = dict(w) if w else None
        except sqlite3.Error as exc:
            out["warehouse_error"] = str(exc)
        for q in QUERY_ORDER:
            table = TABLE_BY_Q[q]
            try:
                r = c.execute(
                    "SELECT COUNT(*) AS total, "
                    "SUM(CASE WHEN authority='legacy' THEN 1 ELSE 0 END) AS legacy, "
                    "SUM(CASE WHEN authority='dm' THEN 1 ELSE 0 END) AS dm "
                    "FROM %s WHERE warehouse_code=?" % table, (wh,)
                ).fetchone()
                out["queries"][q] = {
                    "total": int(r["total"] or 0), "legacy": int(r["legacy"] or 0),
                    "dm": int(r["dm"] or 0),
                }
            except sqlite3.Error as exc:
                out["queries"][q] = {"error": str(exc)}
        try:
            r = c.execute("SELECT COUNT(*) AS c FROM dm_sync_batches").fetchone()
            out["dm_sync_batches"] = int(r["c"])
        except sqlite3.Error:
            out["dm_sync_batches"] = None
        return out
    finally:
        c.close()


def _fingerprint_db(path):
    c = sqlite3.connect(str(path), timeout=30)
    c.row_factory = sqlite3.Row
    try:
        return {"quick_check": _quick_check(path), "ledger": cutover.ledger_fingerprint(c)}
    finally:
        c.close()


def _load_rows(path):
    with gzip.open(str(path), "rt", encoding="utf-8") as f:
        data = json.load(f)
    queries = data.get("queries") or {}
    result = {}
    meta = {}
    for q in QUERY_ORDER:
        info = queries.get(q) or {}
        if not info.get("ok"):
            raise SystemExit("fetch 结果缺少成功项：%s" % q)
        rows = info.get("rows")
        if not isinstance(rows, list):
            raise SystemExit("fetch 结果字段不是行数组：%s" % q)
        result[q] = rows
        meta[q] = {k: v for k, v in info.items() if k != "rows"}
        meta[q]["rows"] = len(rows)
    return data, result, meta


def _make_snapshot(source, snapshot):
    """只读连接做一致性备份；正式库永远不进入本脚本的写路径。"""
    src = sqlite3.connect(_ro_uri(source), uri=True, timeout=30)
    try:
        src.execute("PRAGMA query_only=ON")
        dst = sqlite3.connect(str(snapshot))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _table_state(conn, wh):
    out = {}
    for q in QUERY_ORDER:
        table = TABLE_BY_Q[q]
        r = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN authority='legacy' THEN 1 ELSE 0 END) AS legacy, "
            "SUM(CASE WHEN authority='dm' THEN 1 ELSE 0 END) AS dm "
            "FROM %s WHERE warehouse_code=?" % table, (wh,)
        ).fetchone()
        out[q] = {"total": int(r["total"] or 0), "legacy": int(r["legacy"] or 0), "dm": int(r["dm"] or 0)}
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description="M4 广州试点离线副本演练（不写正式库）")
    parser.add_argument("--source-db", default=str(ROOT / "data" / "dashboard.db"),
                        help="正式库路径，仅用于只读备份快照")
    parser.add_argument("--out-dir", default=None,
                        help="演练输出目录；默认 data/rehearsal/m4_<时间戳>")
    parser.add_argument("--rows-file", default=str(DEFAULT_ROWS_FILE),
                        help="M1/M4 预取的 DM 行 gzip JSON")
    parser.add_argument("--confirmations", default=None,
                        help="业务确认应用配置 JSON（可选）；用于收窄预检中的旧未完成清单，不改旧行/SQL")
    parser.add_argument("--warehouse", default=None, help="默认取 rows-file 中的 warehouse.code")
    parser.add_argument("--window-start", default=None, help="默认取 rows-file 的 window_start")
    parser.add_argument("--window-end", default=None, help="默认取 rows-file 的 window_end")
    parser.add_argument("--operator", default="M4 离线演练（lead）")
    parser.add_argument("--note", default="广州试点离线副本演练；不涉及正式库/线上服务/下载任务")
    args = parser.parse_args(argv)

    t_all = time.perf_counter()
    source = Path(args.source_db).resolve()
    if not source.is_file():
        raise SystemExit("source DB 不存在：%s" % source)
    rows_file = Path(args.rows_file).resolve()
    if not rows_file.is_file():
        raise SystemExit("rows-file 不存在：%s" % rows_file)
    out_dir = Path(args.out_dir).resolve() if args.out_dir else (
        ROOT / "data" / "rehearsal" / ("m4_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "backups").mkdir(exist_ok=True)

    fetch_data, rows_by_query, fetch_meta = _load_rows(rows_file)
    wh = args.warehouse or (fetch_data.get("warehouse") or {}).get("code")
    if not wh:
        raise SystemExit("无法确定仓库，请传 --warehouse")
    confirmations = None
    confirmation_meta = None
    if args.confirmations:
        conf_path = Path(args.confirmations).resolve()
        if not conf_path.is_file():
            raise SystemExit("confirmations 文件不存在：%s" % conf_path)
        with open(conf_path, "r", encoding="utf-8") as fh:
            confirmations = json.load(fh)
        conf_wh = (confirmations or {}).get("warehouse")
        if conf_wh and conf_wh != wh:
            raise SystemExit("confirmations warehouse=%s 与本次仓库=%s 不一致" % (conf_wh, wh))
        confirmation_meta = {
            "path": str(conf_path), "sha256": _sha256_file(conf_path),
            "version": confirmations.get("version"), "warehouse": conf_wh,
            "recorded_at": confirmations.get("recorded_at"),
        }
    ws = args.window_start or fetch_data.get("window_start")
    we = args.window_end or fetch_data.get("window_end")
    if not ws or not we:
        raise SystemExit("无法确定时间窗口，请传 --window-start/--window-end")
    _log("演练开始 source=%s out=%s warehouse=%s window=[%s, %s)" % (source, out_dir, wh, ws, we))

    meta = {
        "version": "m4-rehearsal-v1",
        "started_at": _now(),
        "source_db": str(source),
        "warehouse": wh,
        "window_start": ws,
        "window_end": we,
        "operator": args.operator,
        "note": args.note,
        "rows_file": str(rows_file),
        "confirmations_file": (confirmation_meta or {}).get("path"),
        "out_dir": str(out_dir),
        "offline_rehearsal_only": True,
    }
    report = {"meta": meta, "status": "FAILED", "steps": []}

    # 1. 源库只读快照
    src_stat_before = {"size": source.stat().st_size, "mtime": datetime.fromtimestamp(source.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")}
    _log("1/8 只读备份正式库快照 ...")
    snapshot = out_dir / "source_snapshot.db"
    t0 = time.perf_counter()
    _make_snapshot(source, snapshot)
    snapshot_ms = int((time.perf_counter() - t0) * 1000)
    snapshot_sha = _sha256_file(snapshot)
    snapshot_qc = _quick_check(snapshot)
    report["snapshot"] = {
        "path": str(snapshot), "size_bytes": snapshot.stat().st_size, "sha256": snapshot_sha,
        "quick_check": snapshot_qc, "backup_ms": snapshot_ms,
    }
    report["source_before"] = _source_summary(snapshot, wh)
    report["source_stat_before"] = src_stat_before
    if snapshot_qc != "ok":
        raise SystemExit("源库快照 quick_check 未通过：%s" % snapshot_qc)

    # 2. 复制为演练库并套用当前代码的 init_db（含 M1/M2/M3 迁移）
    rehearsal_db = out_dir / "rehearsal.db"
    shutil.copy2(snapshot, rehearsal_db)
    orig_db = (db.DB_PATH, db.DATA_DIR, db.BACKUP_DIR)
    try:
        db.DB_PATH = str(rehearsal_db)
        db.DATA_DIR = str(out_dir)
        db.BACKUP_DIR = str(out_dir / "backups")
        db._local.conn = None
        _log("2/8 初始化演练库（仅在副本执行 db.init_db）...")
        t0 = time.perf_counter()
        conn = db.init_db()
        init_ms = int((time.perf_counter() - t0) * 1000)
        report["rehearsal_db"] = {
            "path": str(rehearsal_db), "init_db_ms": init_ms, "size_bytes": rehearsal_db.stat().st_size,
            "quick_check": _quick_check(rehearsal_db),
        }
        report["after_init"] = _table_state(conn, wh)

        # 3. 切换前备份（用于回滚演练）
        _log("3/8 生成切换前备份 pre_cutover_backup.db ...")
        pre_backup = out_dir / "pre_cutover_backup.db"
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst = sqlite3.connect(str(pre_backup))
        try:
            conn.backup(dst)
        finally:
            dst.close()
        backup_sha = _sha256_file(pre_backup)
        baseline_fp = _fingerprint_db(pre_backup)
        report["pre_cutover_backup"] = {
            "path": str(pre_backup), "size_bytes": pre_backup.stat().st_size,
            "sha256": backup_sha, "quick_check": baseline_fp["quick_check"],
            "ledger_fingerprint": baseline_fp["ledger"],
        }
        if baseline_fp["quick_check"] != "ok":
            raise SystemExit("切换前备份 quick_check 未通过")

        # 4. 预检（只读）
        manifests = {m["manifest"]["code"]: m["manifest"] for m in registry.discover_queries()}
        _log("4/8 只读预检 ...")
        t0 = time.perf_counter()
        pre = cutover.preflight_cutover(
            conn, wh, ws, we, rows_by_query, manifests,
            operator=args.operator, note=args.note,
            extra={
                "rows_file_fetched_at": fetch_data.get("fetched_at"),
                "rows_file_duration_ms": fetch_data.get("duration_ms"),
                "rows_file_queries": fetch_meta,
                "business_confirmations_file": confirmation_meta,
            },
            confirmations=confirmations,
        )
        preflight_ms = int((time.perf_counter() - t0) * 1000)
        report["preflight"] = pre
        report["preflight"]["duration_ms"] = preflight_ms
        _log("预检状态=%s rows=%s blockers=%d warnings=%d (%dms)" % (
            pre["status"], {q: pre["queries"][q].get("incoming_rows") for q in QUERY_ORDER},
            len(pre["blockers"]), len(pre["warnings"]), preflight_ms))
        with open(out_dir / "preflight.json", "w", encoding="utf-8") as f:
            json.dump(pre, f, ensure_ascii=False, indent=2)

        cut = None
        if pre["status"] != "BLOCKED":
            # 5. 单事务切换 + 切换后校验
            _log("5/8 在演练库执行 apply_cutover（单事务）...")
            t0 = time.perf_counter()
            cut = cutover.apply_cutover(
                conn, pre, rows_by_query, manifests,
                operator=args.operator, note=args.note,
                backup_path=str(pre_backup), backup_sha256=backup_sha, mode="rehearsal",
            )
            cut_ms = int((time.perf_counter() - t0) * 1000)
            cut["duration_ms"] = cut_ms
            report["cutover"] = cut
            report["after_cutover"] = _table_state(conn, wh)
            log_row = conn.execute("SELECT * FROM dm_cutover_runs WHERE id=?", (cut["cutover_id"],)).fetchone()
            report["cutover_log"] = {
                "id": log_row["id"], "status": log_row["status"], "mode": log_row["mode"],
                "started_at": log_row["started_at"], "completed_at": log_row["completed_at"],
                "rollback_note": log_row["rollback_note"],
            }
            report["ingest_guard"] = bool(ingest.legacy_wms_blocked(conn))
            _log("切换完成 id=%s 耗时=%dms verify_ok=%s ingest_guard=%s" % (
                cut["cutover_id"], cut_ms, cut["verify"].get("ok"), report["ingest_guard"]))
            if not cut["verify"].get("ok") or not report["ingest_guard"]:
                raise RuntimeError("切换后校验不通过")
        else:
            _log("预检 BLOCKED，按规则不执行切换；只出报告。")

        # 6. 回滚演练：用切换前备份副本模拟还原
        _log("6/8 回滚演练（恢复切换前备份副本到 rollback_check.db）...")
        rollback_path = out_dir / "rollback_check.db"
        t0 = time.perf_counter()
        shutil.copy2(pre_backup, rollback_path)
        copy_ms = int((time.perf_counter() - t0) * 1000)
        rollback_fp = _fingerprint_db(rollback_path)
        rollback = {
            "restored_path": str(rollback_path),
            "backup_sha256": backup_sha,
            "restored_sha256": _sha256_file(rollback_path),
            "copy_duration_ms": copy_ms,
            "quick_check": rollback_fp["quick_check"],
            "ledger_fingerprint": rollback_fp["ledger"],
            "matches_pre_cutover_fingerprint": rollback_fp["ledger"] == baseline_fp["ledger"],
            "file_sha_equal": _sha256_file(rollback_path) == backup_sha,
        }
        rollback["passed"] = bool(
            rollback["quick_check"] == "ok" and rollback["matches_pre_cutover_fingerprint"] and rollback["file_sha_equal"]
        )
        report["rollback"] = rollback
        _log("回滚演练 passed=%s copy=%dms" % (rollback["passed"], copy_ms))

        # 7. 源库未被本工具写入的旁证：结束后只读统计；旧任务可能并发写入，仅作记录
        report["source_after"] = _source_summary(source, wh)
        report["source_stat_after"] = {
            "size": source.stat().st_size,
            "mtime": datetime.fromtimestamp(source.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        report["source_changed_during_run"] = (
            report["source_after"] != report["source_before"]
            or report["source_stat_after"]["size"] != src_stat_before["size"]
        )

        # 8. 收尾
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        report["rehearsal_db"]["sha256_after"] = _sha256_file(rehearsal_db)
        report["rehearsal_db"]["size_bytes_after"] = rehearsal_db.stat().st_size
        if pre["status"] == "BLOCKED":
            report["status"] = "BLOCKED"
        elif cut is not None and cut.get("status") == "completed" and rollback["passed"]:
            report["status"] = pre["status"]
        else:
            report["status"] = "FAILED"
        report["meta"]["finished_at"] = _now()
        report["meta"]["total_ms"] = int((time.perf_counter() - t_all) * 1000)
        _log("7/8 写入 report.json ...")
        with open(out_dir / "report.json", "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        _log("8/8 完成 status=%s total=%dms out=%s" % (report["status"], report["meta"]["total_ms"], out_dir))
        print("REPORT " + str(out_dir / "report.json"))
        return 0 if report["status"] in ("PASS", "PASS_WITH_WARNINGS") else 2
    except Exception as exc:  # noqa: BLE001
        report["status"] = "FAILED"
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
        report["meta"]["finished_at"] = _now()
        report["meta"]["total_ms"] = int((time.perf_counter() - t_all) * 1000)
        try:
            with open(out_dir / "report.json", "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        _log("演练失败：%s" % report["error"])
        raise
    finally:
        try:
            c = getattr(db._local, "conn", None)
            if c is not None:
                c.close()
        except Exception:
            pass
        db._local.conn = None
        db.DB_PATH, db.DATA_DIR, db.BACKUP_DIR = orig_db


if __name__ == "__main__":
    sys.exit(main())
