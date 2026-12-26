#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M4 广州线上窗口执行器（状态、试点配置、只读预检、单事务切换）。

与 `tools/m4_rehearsal.py` 共用 `backend.m4_cutover` 的预检/接管逻辑，区别是本工具
可在发布后的云端环境中直接指向云端 SQLite 库执行受控线上切换。

用法（示例）：
  python tools/m4_online.py status --db /opt/work-atlas/shared/data/dashboard.db
  python tools/m4_online.py bind-guangzhou --db ... --branch-name 尊达广东分公司
  python tools/m4_online.py preflight --db ... --rows-file rows.json.gz \
      --confirmations confirmations.json --out preflight.json --operator lead
  python tools/m4_online.py apply --db ... --rows-file rows.json.gz \
      --preflight preflight.json --backup-path backup.db --operator lead \
      --note "M4 广州线上试点" --out result.json

安全边界：
- `preflight` 使用只读连接（mode=ro + query_only），不写业务账本、不写审计表；
- `apply` 只在预检 PASS/PASS_WITH_WARNINGS 后执行，单事务接管，失败整体回滚；
- `apply` 会核对行文件哈希与预检报告一致，且把预检报告原文写入 `dm_cutover_runs`；
- 不负责停/启旧任务、发布、备份；这些由窗口 runbook 在确认后分别执行。
"""
import argparse
import gzip
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import m4_cutover as cutover  # noqa: E402
from backend.core import db  # noqa: E402
from tools.dm_sync import registry  # noqa: E402

Q_SHIP = cutover.Q_SHIP
Q_INBOUND = cutover.Q_INBOUND
QUERY_ORDER = cutover.QUERY_ORDER
TABLE_BY_Q = cutover.QUERY_TABLES
DEFAULT_DB = str(ROOT / "data" / "dashboard.db")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _write_json(path, payload):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, target)


def _connect(db_path, readonly=False):
    path = Path(db_path).resolve()
    if not path.is_file():
        raise SystemExit("数据库不存在：%s" % path)
    if readonly:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _quick_check(db_path):
    conn = _connect(db_path, readonly=True)
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
        return str(row[0]) if row else "no-result"
    finally:
        conn.close()


def _access_summary(conn):
    """只读统计：新代码对未绑定分公司的普通账号 fail-closed，用于发布前后核对。"""
    from backend.core import auth as auth_core

    users = conn.execute("SELECT id, status, branch_id FROM users").fetchall()
    active = [u for u in users if (u["status"] or "active") == "active"]
    admins = [u for u in active if auth_core.is_admin(conn, int(u["id"]))]
    admin_ids = {int(u["id"]) for u in admins}
    nonadmins = [u for u in active if int(u["id"]) not in admin_ids]
    return {
        "users_total": len(users),
        "active_total": len(active),
        "active_admins": len(admins),
        "active_nonadmins": len(nonadmins),
        "active_nonadmins_without_branch": sum(1 for u in nonadmins if u["branch_id"] is None),
        "active_nonadmins_with_branch": sum(1 for u in nonadmins if u["branch_id"] is not None),
    }


def _assign_unbound_nonadmin_users(conn, branch_id):
    """把未分配分公司的活跃普通账号归到指定分公司；绝不改已有归属或管理员账号。"""
    from backend.core import auth as auth_core

    bound = []
    rows = conn.execute(
        "SELECT id, username, display_name FROM users "
        "WHERE COALESCE(status,'active')='active' AND branch_id IS NULL ORDER BY id"
    ).fetchall()
    for row in rows:
        uid = int(row["id"])
        if auth_core.is_admin(conn, uid):
            continue
        conn.execute("UPDATE users SET branch_id=? WHERE id=? AND branch_id IS NULL", (int(branch_id), uid))
        bound.append({"id": uid, "username": row["username"], "display_name": row["display_name"]})
    return bound


def _load_rows(path):
    rows_path = Path(path).resolve()
    if not rows_path.is_file():
        raise SystemExit("rows-file 不存在：%s" % rows_path)
    if rows_path.suffix.lower() == ".gz":
        fh = gzip.open(rows_path, "rt", encoding="utf-8")
    else:
        fh = open(rows_path, "r", encoding="utf-8")
    with fh:
        data = json.load(fh)
    queries = data.get("queries") or {}
    rows_by_query = {}
    query_meta = {}
    for q in QUERY_ORDER:
        info = queries.get(q) or {}
        if not info.get("ok"):
            raise SystemExit("fetch 结果缺少成功项：%s" % q)
        rows = info.get("rows")
        if not isinstance(rows, list):
            raise SystemExit("fetch 结果字段不是行数组：%s" % q)
        rows_by_query[q] = rows
        query_meta[q] = {k: v for k, v in info.items() if k != "rows"}
        query_meta[q]["rows"] = len(rows)
    return data, rows_by_query, query_meta


def _manifests():
    return {m["manifest"]["code"]: m["manifest"] for m in registry.discover_queries()}


def _table_or_view_exists(conn, name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name=? AND type IN ('table','view')", (name,)
    ).fetchone()
    return bool(row)


def _table_columns(conn, table):
    try:
        return {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def _warehouse_state(conn, wh):
    state = {"queries": {}}
    if not _table_or_view_exists(conn, "wh_warehouse"):
        state["warehouse"] = None
        state["schema_error"] = "wh_warehouse 不存在（尚未部署/迁移新版本）"
        for q in QUERY_ORDER:
            try:
                r = conn.execute("SELECT COUNT(*) AS c FROM %s" % TABLE_BY_Q[q]).fetchone()
                state["queries"][q] = {"total": int(r["c"] or 0)}
            except sqlite3.Error as exc:
                state["queries"][q] = {"error": str(exc)}
        return state
    row = conn.execute(
        "SELECT w.code, w.name, w.schema_name, w.ds_id, w.branch_id, w.enabled, "
        "w.default_window_days, w.note, b.name AS branch_name "
        "FROM wh_warehouse w LEFT JOIN wh_branch b ON b.id=w.branch_id WHERE w.code=?",
        (wh,),
    ).fetchone()
    state["warehouse"] = dict(row) if row else None
    cols = _table_columns(conn, "ship_lines")
    state["has_m2_columns"] = "authority" in cols and "warehouse_code" in cols
    for q in QUERY_ORDER:
        table = TABLE_BY_Q[q]
        try:
            if state["has_m2_columns"]:
                r = conn.execute(
                    "SELECT COUNT(*) AS total, "
                    "SUM(CASE WHEN warehouse_code=? AND authority='legacy' THEN 1 ELSE 0 END) AS legacy, "
                    "SUM(CASE WHEN warehouse_code=? AND authority='dm' THEN 1 ELSE 0 END) AS dm "
                    "FROM %s" % table, (wh, wh)
                ).fetchone()
                state["queries"][q] = {
                    "total": int(r["total"] or 0),
                    "legacy": int(r["legacy"] or 0),
                    "dm": int(r["dm"] or 0),
                }
            else:
                r = conn.execute("SELECT COUNT(*) AS total FROM %s" % table).fetchone()
                state["queries"][q] = {"total": int(r["total"] or 0), "legacy": None, "dm": None}
        except sqlite3.Error as exc:
            state["queries"][q] = {"error": str(exc)}
    return state


def cmd_status(args):
    path = Path(args.db).resolve()
    summary = {
        "checked_at": _now(),
        "db_path": str(path),
        "db_size_bytes": path.stat().st_size if path.exists() else None,
        "wal_size_bytes": (Path(str(path) + "-wal").stat().st_size if Path(str(path) + "-wal").exists() else 0),
    }
    if not path.is_file():
        summary["error"] = "数据库不存在"
        _emit(summary, args.out)
        return 2
    summary["quick_check"] = _quick_check(path)
    conn = _connect(path, readonly=True)
    try:
        summary["wh"] = _warehouse_state(conn, args.warehouse)
        try:
            summary["branches"] = [dict(r) for r in conn.execute("SELECT * FROM wh_branch ORDER BY id")]
        except sqlite3.Error:
            summary["branches"] = []
        try:
            summary["access"] = _access_summary(conn)
        except Exception as exc:  # noqa: BLE001
            summary["access_error"] = str(exc)
        try:
            r = conn.execute("SELECT COUNT(*) AS c FROM dm_sync_batches").fetchone()
            summary["dm_sync_batches"] = int(r["c"] or 0)
        except sqlite3.Error:
            summary["dm_sync_batches"] = None
        try:
            r = conn.execute("SELECT COUNT(*) AS c FROM source_files").fetchone()
            summary["source_files"] = int(r["c"] or 0)
            last = conn.execute(
                "SELECT name, rows, status, imported_at FROM source_files ORDER BY imported_at DESC LIMIT 3"
            ).fetchall()
            summary["recent_source_files"] = [dict(x) for x in last]
        except sqlite3.Error as exc:
            summary["source_files_error"] = str(exc)
        try:
            runs = conn.execute(
                "SELECT id, warehouse_code, window_start, window_end, status, mode, operator, "
                "started_at, completed_at, rollback_note FROM dm_cutover_runs "
                "ORDER BY id DESC LIMIT 5"
            ).fetchall()
            summary["recent_cutovers"] = [dict(x) for x in runs]
        except sqlite3.Error:
            summary["recent_cutovers"] = []
    finally:
        conn.close()
    _emit(summary, args.out)
    return 0 if summary["quick_check"] == "ok" else 2


def cmd_bind_guangzhou(args):
    """创建（或复用）广州分公司并把 WMWHSE1 绑定过去；幂等，仅改配置表。

    传入 `--assign-unbound-users` 时，另把“活跃、普通账号、尚未归属任何分公司”的
    用户归到该分公司；管理员、停用账号、已有分支账号都不动。该开关默认关闭。
    """
    conn = _connect(args.db, readonly=False)
    try:
        now = db.now_str()
        bound_users = []
        with db.transaction(conn):
            if args.branch_id:
                branch = conn.execute("SELECT * FROM wh_branch WHERE id=?", (int(args.branch_id),)).fetchone()
                if branch is None:
                    raise SystemExit("分公司不存在：id=%s" % args.branch_id)
                branch_id = int(branch["id"])
                created = False
            else:
                branch = conn.execute("SELECT * FROM wh_branch WHERE name=? ORDER BY id LIMIT 1", (args.branch_name,)).fetchone()
                if branch is None and args.branch_code:
                    branch = conn.execute("SELECT * FROM wh_branch WHERE code=? ORDER BY id LIMIT 1", (args.branch_code,)).fetchone()
                if branch is None:
                    cur = conn.execute(
                        "INSERT INTO wh_branch(name, code, note, created_at, updated_at) VALUES(?,?,?,?,?)",
                        (args.branch_name, args.branch_code or None, args.note, now, now),
                    )
                    branch_id = int(cur.lastrowid)
                    created = True
                else:
                    branch_id = int(branch["id"])
                    created = False
            wh = conn.execute("SELECT * FROM wh_warehouse WHERE code=?", (args.warehouse,)).fetchone()
            if wh is None:
                raise SystemExit("仓库种子不存在：%s" % args.warehouse)
            conn.execute(
                "UPDATE wh_warehouse SET branch_id=?, enabled=1, updated_at=? WHERE id=?",
                (branch_id, now, int(wh["id"])),
            )
            if getattr(args, "assign_unbound_users", False) and args.warehouse == "WMWHSE1":
                bound_users = _assign_unbound_nonadmin_users(conn, branch_id)
        after = conn.execute(
            "SELECT w.code, w.name, w.branch_id, b.name AS branch_name, w.enabled, w.default_window_days "
            "FROM wh_warehouse w LEFT JOIN wh_branch b ON b.id=w.branch_id WHERE w.code=?",
            (args.warehouse,),
        ).fetchone()
        result = {
            "changed_at": now,
            "branch_created": created,
            "warehouse": dict(after) if after else None,
            "assign_unbound_users": bool(getattr(args, "assign_unbound_users", False)),
            "users_bound": bound_users,
            "users_bound_count": len(bound_users),
        }
        try:
            result["access"] = _access_summary(conn)
        except Exception as exc:  # noqa: BLE001
            result["access_error"] = str(exc)
        _emit(result, args.out)
        return 0
    finally:
        conn.close()


def cmd_preflight(args):
    data, rows_by_query, query_meta = _load_rows(args.rows_file)
    wh = args.warehouse or (data.get("warehouse") or {}).get("code")
    if not wh:
        raise SystemExit("无法确定仓库，请传 --warehouse")
    ws = args.window_start or data.get("window_start")
    we = args.window_end or data.get("window_end")
    if not ws or not we:
        raise SystemExit("无法确定时间窗口，请传 --window-start/--window-end")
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
    rows_path = Path(args.rows_file).resolve()
    reports_dir = Path(args.out).resolve().parent if args.out else Path.cwd()
    reports_dir.mkdir(parents=True, exist_ok=True)
    extra = {
        "rows_file": str(rows_path),
        "rows_file_sha256": _sha256_file(rows_path),
        "rows_file_fetched_at": data.get("fetched_at"),
        "rows_file_duration_ms": data.get("duration_ms"),
        "rows_file_queries": query_meta,
        "business_confirmations_file": confirmation_meta,
        "online_executor": "tools/m4_online.py",
    }
    manifests = _manifests()
    conn = _connect(args.db, readonly=True)
    try:
        report = cutover.preflight_cutover(
            conn, wh, ws, we, rows_by_query, manifests,
            operator=args.operator, note=args.note, extra=extra, confirmations=confirmations,
        )
    finally:
        conn.close()
    summary = {
        "generated_at": report.get("generated_at"),
        "warehouse": report.get("warehouse"),
        "window_start": report.get("window_start"),
        "window_end": report.get("window_end"),
        "status": report.get("status"),
        "blockers": report.get("blockers"),
        "warnings": report.get("warnings"),
        "checks_total": len(report.get("checks") or []),
        "checks_ok": sum(1 for c in report.get("checks") or [] if c.get("ok")),
        "queries": {
            q: {
                "incoming_rows": report["queries"][q].get("incoming_rows"),
                "simulation": report["queries"][q].get("simulation"),
                "old_window": (report["queries"][q].get("old_window") or {}),
            }
            for q in QUERY_ORDER
        },
    }
    if args.out:
        _write_json(args.out, report)
    _emit(summary, None)
    print("PREFLIGHT_FILE " + str(Path(args.out).resolve()) if args.out else "no --out given", file=sys.stderr)
    return 0 if report.get("status") in ("PASS", "PASS_WITH_WARNINGS") else 2


def cmd_apply(args):
    pre_path = Path(args.preflight).resolve()
    if not pre_path.is_file():
        raise SystemExit("预检报告不存在：%s" % pre_path)
    with open(pre_path, "r", encoding="utf-8") as fh:
        report = json.load(fh)
    if report.get("status") == "BLOCKED":
        raise SystemExit("预检为 BLOCKED，禁止切换")
    data, rows_by_query, _meta = _load_rows(args.rows_file)
    rows_sha = _sha256_file(args.rows_file)
    expected_sha = ((report.get("extra") or {}).get("rows_file_sha256"))
    if not expected_sha:
        raise SystemExit("预检报告缺少 rows_file_sha256，拒绝执行")
    if rows_sha != expected_sha:
        raise SystemExit("rows-file 与预检报告不一致（sha256 不匹配），请重新预检")
    payload_wh = (data.get("warehouse") or {}).get("code")
    if payload_wh and payload_wh != (report.get("warehouse") or {}).get("code"):
        raise SystemExit("rows-file 仓库与预检报告不一致")
    for key in ("window_start", "window_end"):
        if data.get(key) and data.get(key) != report.get(key):
            raise SystemExit("rows-file %s 与预检报告不一致" % key)
    backup = Path(args.backup_path).resolve()
    if not backup.is_file():
        raise SystemExit("切换前备份不存在：%s" % backup)
    backup_sha = _sha256_file(backup)
    if args.backup_sha256 and args.backup_sha256.lower() != backup_sha.lower():
        raise SystemExit("备份 sha256 与传入值不一致")
    manifests = _manifests()
    conn = _connect(args.db, readonly=False)
    try:
        cut = cutover.apply_cutover(
            conn, report, rows_by_query, manifests,
            operator=args.operator, note=args.note,
            backup_path=str(backup), backup_sha256=backup_sha, mode=args.mode,
        )
        after = _warehouse_state(conn, cut["warehouse_code"])
    finally:
        conn.close()
    result = {
        "executed_at": _now(),
        "db": str(Path(args.db).resolve()),
        "preflight_file": str(pre_path),
        "preflight_file_sha256": _sha256_file(pre_path),
        "rows_file": str(Path(args.rows_file).resolve()),
        "rows_file_sha256": rows_sha,
        "backup_path": str(backup),
        "backup_sha256": backup_sha,
        "cutover": cut,
        "after": after,
    }
    _write_json(args.out, result) if args.out else None
    _emit({
        "cutover_id": cut.get("cutover_id"),
        "warehouse_code": cut.get("warehouse_code"),
        "status": cut.get("status"),
        "mode": cut.get("mode"),
        "started_at": cut.get("started_at"),
        "completed_at": cut.get("completed_at"),
        "verify": cut.get("verify"),
        "after": after,
    }, None)
    if args.out:
        print("RESULT_FILE " + str(Path(args.out).resolve()), file=sys.stderr)
    return 0 if (cut.get("status") == "completed" and (cut.get("verify") or {}).get("ok")) else 2


def _emit(payload, out_path):
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text, flush=True)
    if out_path:
        _write_json(out_path, payload)


def build_parser():
    parser = argparse.ArgumentParser(description="M4 广州线上窗口执行器（状态/配置/只读预检/单事务切换）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="只读查看云端库/仓库配置/切换状态")
    p_status.add_argument("--db", default=os.environ.get("WORK_ATLAS_DB", DEFAULT_DB))
    p_status.add_argument("--warehouse", default="WMWHSE1")
    p_status.add_argument("--out", default=None)
    p_status.set_defaults(func=cmd_status)

    p_bind = sub.add_parser("bind-guangzhou", help="创建或复用广州分公司并把 WMWHSE1 绑定过去")
    p_bind.add_argument("--db", default=os.environ.get("WORK_ATLAS_DB", DEFAULT_DB))
    p_bind.add_argument("--warehouse", default="WMWHSE1")
    p_bind.add_argument("--branch-name", default="尊达广东分公司")
    p_bind.add_argument("--branch-code", default="WMWHSE1")
    p_bind.add_argument("--branch-id", type=int, default=None)
    p_bind.add_argument("--note", default="广州")
    p_bind.add_argument(
        "--assign-unbound-users", action="store_true",
        help="把尚未归属分公司的活跃普通账号归到该分公司（默认不改账号）",
    )
    p_bind.add_argument("--out", default=None)
    p_bind.set_defaults(func=cmd_bind_guangzhou)

    p_pre = sub.add_parser("preflight", help="只读预检（不写正式库）")
    p_pre.add_argument("--db", default=os.environ.get("WORK_ATLAS_DB", DEFAULT_DB))
    p_pre.add_argument("--rows-file", required=True)
    p_pre.add_argument("--confirmations", default=None)
    p_pre.add_argument("--warehouse", default=None)
    p_pre.add_argument("--window-start", default=None)
    p_pre.add_argument("--window-end", default=None)
    p_pre.add_argument("--operator", default="")
    p_pre.add_argument("--note", default="")
    p_pre.add_argument("--out", required=True)
    p_pre.set_defaults(func=cmd_preflight)

    p_apply = sub.add_parser("apply", help="按已确认的预检报告执行单事务切换")
    p_apply.add_argument("--db", default=os.environ.get("WORK_ATLAS_DB", DEFAULT_DB))
    p_apply.add_argument("--rows-file", required=True)
    p_apply.add_argument("--preflight", required=True)
    p_apply.add_argument("--backup-path", required=True)
    p_apply.add_argument("--backup-sha256", default=None)
    p_apply.add_argument("--operator", default="")
    p_apply.add_argument("--note", default="")
    p_apply.add_argument("--mode", default="online")
    p_apply.add_argument("--out", default=None)
    p_apply.set_defaults(func=cmd_apply)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
