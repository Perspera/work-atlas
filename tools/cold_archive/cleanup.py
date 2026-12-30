# -*- coding: utf-8 -*-
"""冷归档保留策略与清理（M5）。

清理是唯一会删除历史业务行的动作，默认全部关闭；必须同时满足：
1) 该仓在 cold_archive_policy 显式 enabled=1（默认 0）；
2) 只删 authority='dm' 的行（legacy 行不套 DM 规则）；
3) 行日期早于重放保护期 replay_floor 与终态回流尾巴 terminal_tail；
4) 对应 settle_state 已 finalized（require_final=1 时），且 finalize 已超过 min_settled_age 天；
5) 该日期在 active 冷归档 manifest 的 per_date 中，且归档的当日行数、数值列求和与当前库完全一致
   （说明该日全部行已进入归档文件），archive 已人工盘外确认 offsite_ack_at，文件存在且 sha256 正确；
6) 调用方传 apply=True（CLI 为 --apply）；否则只输出报告。
删除按 (仓, 表, 日) 单事务、按 rowid 分批，成功后写 audit_log，失败整日回滚。
"""
import datetime
import json
import os
import sqlite3

from .core import ALLOWED_TABLES, ColdArchiveError, _is_numeric_type, verify_archive
from backend import dm_ledger

POLICY_TABLE = "cold_archive_policy"
DEFAULT_FLOOR = {"ship_lines": 14, "inbound_lines": 21}
DEFAULT_TAIL = {"ship_lines": 7, "inbound_lines": 10}
DEFAULT_AGE = {"ship_lines": 3, "inbound_lines": 5}
POLICY_DEFAULTS = {
    "enabled": 0,
    "replay_floor_ship": 14,
    "replay_floor_inbound": 21,
    "terminal_tail_ship": 7,
    "terminal_tail_inbound": 10,
    "min_settled_age_ship": 3,
    "min_settled_age_inbound": 5,
    "require_final": 1,
}
_POLICY_INT_FIELDS = tuple(k for k in POLICY_DEFAULTS if k != "enabled")


def _now_str(now=None):
    if now is None:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(now, datetime.datetime):
        return now.strftime("%Y-%m-%d %H:%M:%S")
    return str(now)


def _connect(db_path, readonly=False):
    if not os.path.exists(db_path):
        raise ColdArchiveError("数据库不存在：%s" % db_path)
    if readonly:
        uri = "file:%s?mode=ro" % db_path.replace("\\", "/")
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    else:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _audit(conn, action, target, detail, by="", ts=None):
    conn.execute(
        "INSERT INTO audit_log(ts, user_id, username, ip, action, target, detail) VALUES(?,?,?,?,?,?,?)",
        (ts or _now_str(), None, by or "", "", action, target,
         json.dumps(detail, ensure_ascii=False, sort_keys=True)),
    )


def get_policy(conn, warehouse_code):
    """读某仓策略；没有配置行时返回默认值（enabled=0）。"""
    try:
        row = conn.execute(
            "SELECT * FROM cold_archive_policy WHERE warehouse_code=?", (warehouse_code,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    out = dict(POLICY_DEFAULTS)
    out["warehouse_code"] = warehouse_code
    out["updated_at"] = None
    out["updated_by"] = None
    if row is not None:
        for key in list(out.keys()):
            if key in row.keys() and row[key] is not None:
                out[key] = row[key]
        out["enabled"] = 1 if out.get("enabled") else 0
        out["require_final"] = 1 if out.get("require_final") else 0
    return out


def set_policy(db_path, warehouse_code, enabled=None, updates=None, by="", now=None):
    """创建/修改某仓清理策略。enabled 只接受 True/False/None；其余阈值通过 updates 传。

    updates 允许的键：replay_floor_ship / replay_floor_inbound / terminal_tail_ship /
    terminal_tail_inbound / min_settled_age_ship / min_settled_age_inbound / require_final。
    任何修改都写 audit_log（cold_archive_policy）。
    """
    updates = dict(updates or {})
    for key in updates:
        if key not in _POLICY_INT_FIELDS:
            raise ColdArchiveError("未知策略字段：%s" % key)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        exists = None
        try:
            exists = conn.execute(
                "SELECT 1 FROM wh_warehouse WHERE code=?", (warehouse_code,)
            ).fetchone()
        except sqlite3.OperationalError:
            exists = None
        if exists is None:
            raise ColdArchiveError("未知仓库：%s" % warehouse_code)
        before = get_policy(conn, warehouse_code)
        conn.execute(
            "INSERT OR IGNORE INTO cold_archive_policy(warehouse_code) VALUES(?)", (warehouse_code,)
        )
        sets, args = [], []
        if enabled is not None:
            sets.append("enabled=?")
            args.append(1 if enabled else 0)
        for key, value in updates.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ColdArchiveError("策略字段 %s 必须是非负整数" % key)
            if key == "require_final" and value not in (0, 1):
                raise ColdArchiveError("require_final 只能是 0 或 1")
            sets.append("%s=?" % key)
            args.append(value)
        ts = _now_str(now)
        sets.extend(["updated_at=?", "updated_by=?"])
        args.extend([ts, by or ""])
        args.append(warehouse_code)
        conn.execute("UPDATE cold_archive_policy SET %s WHERE warehouse_code=?" % ", ".join(sets), args)
        after = get_policy(conn, warehouse_code)
        _audit(conn, "cold_archive_policy", warehouse_code,
               {"before": before, "after": after}, by=by, ts=ts)
        conn.execute("COMMIT")
        return after
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _parse_day(text):
    try:
        return datetime.datetime.strptime(str(text), "%Y-%m-%d").date()
    except Exception:
        return None


def _last_change_day(table, row):
    """最近一次可能变化/回流的时间（取日期）；无可用时间返回 None（保守拦截）。"""
    if table == "ship_lines":
        candidates = [row.get("updated_at"), row.get("erp_time"), row.get("out_time")]
    else:
        candidates = [row.get("erp_dt"), row.get("put_time"), row.get("recv_time"),
                      row.get("put_date"), row.get("recv_date")]
    days = []
    for val in candidates:
        if not val:
            continue
        d = _parse_day(str(val).strip()[:10])
        if d is not None:
            days.append(d)
    return max(days) if days else None


def _sums_close(cur_sums, arch_sums):
    """归档 per_date 数值求和与当前库逐列比对（浮点容 0.01 或相对 1e-6）。"""
    if not isinstance(arch_sums, dict):
        return False
    for col, cur in cur_sums.items():
        if col not in arch_sums:
            return False
        old = arch_sums.get(col) or 0
        if isinstance(cur, float) or isinstance(old, float):
            if abs(float(cur) - float(old)) > max(0.01, abs(float(old)) * 1e-6):
                return False
        elif cur != old:
            return False
    return True


def cleanup_days(db_path, warehouse_code=None, table=None, today=None, apply=False,
                 by="", batch_rows=2000, now=None):
    """检查并（apply=True 时）清理满足全部门禁的 DM 历史行。返回报告 dict。"""
    if table is not None and table not in ALLOWED_TABLES:
        raise ColdArchiveError("不支持的表：%s" % table)
    if apply and not warehouse_code:
        raise ColdArchiveError("--apply 必须指定 --warehouse")
    tables = [table] if table else list(ALLOWED_TABLES)
    today_d = _parse_day(today) if today else datetime.date.today()
    if today_d is None:
        raise ColdArchiveError("today 格式应为 YYYY-MM-DD")
    conn = _connect(db_path, readonly=not apply)
    try:
        if warehouse_code:
            row = conn.execute("SELECT code FROM wh_warehouse WHERE code=?", (warehouse_code,)).fetchone()
            if row is None:
                raise ColdArchiveError("未知仓库：%s" % warehouse_code)
            whs = [warehouse_code]
        else:
            try:
                whs = [r[0] for r in conn.execute(
                    "SELECT warehouse_code FROM cold_archive_policy WHERE enabled=1 ORDER BY warehouse_code"
                ).fetchall()]
            except sqlite3.OperationalError:
                whs = []
        report = {"today": today_d.isoformat(), "apply": bool(apply), "dry_run": not apply,
                  "warehouses": []}
        verified_archives = {}
        for wh in whs:
            policy = get_policy(conn, wh)
            wh_rep = {"warehouse_code": wh, "policy": policy, "tables": []}
            report["warehouses"].append(wh_rep)
            for tb in tables:
                tb_rep = {"table": tb, "days": [], "deleted": 0, "blocked": 0, "skipped_disabled": False}
                wh_rep["tables"].append(tb_rep)
                if apply and not policy.get("enabled"):
                    tb_rep["skipped_disabled"] = True
                    continue
                cur = conn.execute(
                    "SELECT biz_date, COUNT(*) FROM %s WHERE warehouse_code=? AND authority='dm' "
                    "GROUP BY biz_date ORDER BY biz_date" % tb, (wh,)
                ).fetchall()
                for r in cur:
                    day, dm_rows = str(r[0] or ""), int(r[1])
                    res = _date_check(conn, db_path, wh, tb, day, policy, today_d,
                                      verified_archives)
                    item = {"date": day, "dm_rows": dm_rows, "eligible": not res["reasons"]}
                    item.update(res)
                    if res["reasons"]:
                        item["reasons"] = res["reasons"]
                        tb_rep["blocked"] += 1
                        tb_rep["days"].append(item)
                        continue
                    if not apply:
                        tb_rep["days"].append(item)
                        continue
                    # 真删：按日单事务，分批删除；失败整日回滚
                    deleted = 0
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        while True:
                            c = conn.execute(
                                "DELETE FROM %s WHERE rowid IN (SELECT rowid FROM %s WHERE warehouse_code=? "
                                "AND biz_date=? AND authority='dm' LIMIT ?)" % (tb, tb),
                                (wh, day, int(batch_rows)),
                            )
                            n = c.rowcount if c.rowcount and c.rowcount > 0 else 0
                            deleted += n
                            if n < int(batch_rows):
                                break
                        left = conn.execute(
                            "SELECT COUNT(*) FROM %s WHERE warehouse_code=? AND biz_date=? AND authority='dm'" % tb,
                            (wh, day),
                        ).fetchone()[0]
                        if left:
                            raise ColdArchiveError("清理后仍有 %s 行 DM 行" % left)
                        _audit(conn, "cold_archive_cleanup", "%s/%s/%s" % (wh, tb, day),
                               {"archive_id": res.get("archive_id"), "rows_deleted": deleted,
                                "dm_rows": dm_rows, "per_date_rows": res.get("archive_rows"),
                                "per_date_sha256": res.get("archive_sha256"),
                                "policy": {k: policy[k] for k in ("replay_floor_ship", "replay_floor_inbound",
                                                                   "terminal_tail_ship", "terminal_tail_inbound",
                                                                   "min_settled_age_ship", "min_settled_age_inbound",
                                                                   "require_final")}},
                               by=by, ts=_now_str(now))
                        conn.execute("COMMIT")
                        item["deleted"] = deleted
                        item["status"] = "deleted"
                        tb_rep["deleted"] += deleted
                    except Exception as exc:
                        try:
                            conn.execute("ROLLBACK")
                        except Exception:
                            pass
                        item["status"] = "error"
                        item["error"] = "%s: %s" % (type(exc).__name__, exc)
                    tb_rep["days"].append(item)
        return report
    finally:
        conn.close()


def _date_check(conn, db_path, wh, table, day, policy, today, verified_archives):
    """单日门禁检查。返回 {reasons: [...], archive_id?, archive_rows?, archive_sha256?}。"""
    reasons = []
    floor = policy["replay_floor_ship" if table == "ship_lines" else "replay_floor_inbound"]
    tail = policy["terminal_tail_ship" if table == "ship_lines" else "terminal_tail_inbound"]
    age = policy["min_settled_age_ship" if table == "ship_lines" else "min_settled_age_inbound"]
    d = _parse_day(day)
    if d is None:
        return {"reasons": ["bad_date"]}
    if d > today - datetime.timedelta(days=floor):
        reasons.append("within_replay_floor")
    if d > today - datetime.timedelta(days=tail):
        reasons.append("within_terminal_tail")
    st = conn.execute(
        "SELECT status, finalized_at FROM settle_state WHERE warehouse_code=? AND biz_date=?",
        (wh, day),
    ).fetchone()
    status = st["status"] if st is not None else "missing"
    finalized_at = st["finalized_at"] if st is not None else None
    if policy.get("require_final"):
        if status != "finalized":
            reasons.append("not_finalized:%s" % status)
        else:
            fd = _parse_day(str(finalized_at or "")[:10])
            if fd is None or fd > today - datetime.timedelta(days=age + 1):
                reasons.append("settled_too_recently")
    # 行级门禁（07 §4.1）：仅当该日全部 DM 行都已终态、且最近变化早于 today-tail 才可整天删。
    # 非终态行永远保留；只要当天还剩一行，就整天不删（避免部分删除后归档逐日行数对不上，
    # 也避免 pending_waves 等依赖 ship_lines 的统计因删行而翻案）。
    qcode = "ship_tracking" if table == "ship_lines" else "receipt_putaway"
    try:
        day_rows = conn.execute(
            "SELECT * FROM %s WHERE warehouse_code=? AND biz_date=? AND authority='dm'" % table,
            (wh, day),
        ).fetchall()
    except sqlite3.OperationalError:
        day_rows = []
    non_terminal = 0
    recent_changed = 0
    unknown_change = 0
    for r in day_rows:
        d = dict(r)
        try:
            terminal = dm_ledger.is_terminal_row(qcode, d)
        except Exception:
            terminal = False
        if not terminal:
            non_terminal += 1
            continue
        lc = _last_change_day(table, d)
        if lc is None:
            unknown_change += 1
        elif lc > today - datetime.timedelta(days=tail):
            recent_changed += 1
    if non_terminal:
        reasons.append("has_nonterminal:%d" % non_terminal)
    if recent_changed:
        reasons.append("recent_terminal_change:%d" % recent_changed)
    if unknown_change:
        reasons.append("unknown_last_change:%d" % unknown_change)
    out = {"reasons": reasons}
    month = day[:7]
    man = conn.execute(
        "SELECT * FROM cold_archive_manifest WHERE warehouse_code=? AND table_name=? AND month=? "
        "AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (wh, table, month),
    ).fetchone()
    if man is None:
        reasons.append("no_archive")
        return out
    out["archive_id"] = man["archive_id"]
    if not man["offsite_ack_at"]:
        reasons.append("archive_not_acked_offsite")
    # 归档文件本身：已人工盘外确认后仍校验本地文件 sha256（每归档每次运行只做一次）
    aid = man["archive_id"]
    if aid not in verified_archives:
        try:
            verified_archives[aid] = bool(verify_archive(db_path, aid, deep=False).get("ok"))
        except Exception:
            verified_archives[aid] = False
    if not verified_archives[aid]:
        reasons.append("archive_file_unverifiable")
    try:
        per_date = json.loads(man["per_date_json"] or "{}")
    except Exception:
        per_date = {}
    entry = per_date.get(day)
    if not isinstance(entry, dict):
        reasons.append("archive_day_missing")
        return out
    out["archive_rows"] = entry.get("rows")
    out["archive_sha256"] = entry.get("sha256")
    cur_rows = conn.execute(
        "SELECT COUNT(*) FROM %s WHERE warehouse_code=? AND biz_date=?" % table, (wh, day)
    ).fetchone()[0]
    if int(entry.get("rows", -1)) != int(cur_rows):
        reasons.append("archive_rows_mismatch:%s!=%s" % (entry.get("rows"), cur_rows))
    info = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    numeric_cols = [c[1] for c in info if _is_numeric_type(c[2])]
    if numeric_cols:
        exprs = ", ".join("SUM(%s)" % c for c in numeric_cols)
        cur = conn.execute(
            "SELECT %s FROM %s WHERE warehouse_code=? AND biz_date=?" % (exprs, table), (wh, day)
        ).fetchone()
        cur_sums = {}
        for idx, col in enumerate(numeric_cols):
            val = cur[idx]
            cur_sums[col] = val if val is not None else 0
        if not _sums_close(cur_sums, entry.get("numeric_sums")):
            reasons.append("archive_numeric_sums_mismatch")
    return out
