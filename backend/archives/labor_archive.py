# -*- coding: utf-8 -*-
"""人工作业量每日归档：按「作业日期 × 人 × 工种」冻结当天汇总。

- 手动：人工作业量页「存档本日 / 重新存档」（force=True 覆盖）
- 自动：跨天补档（有人员作业数据、但还没有归档的旧作业日期，只补缺不覆盖）
"""
from backend.core import db
from backend.domain import rules


def collect(conn, biz_date, user_id=None, warehouse_code=None):
    return rules.labor_archive_rows(conn, biz_date, user_id, warehouse_code=warehouse_code)


def _norm_wh(code):
    return str(code or "").strip() or "WMWHSE1"


def _warehouses_for_date(conn, biz_date):
    """该业务日需要检查的仓：有人员作业源的仓 + 已有归档的仓。"""
    found = set()
    for sql, params in (
        (
            "SELECT DISTINCT warehouse_code AS w FROM ship_lines WHERE "
            "(substr(pick_time,1,10)=? AND pick_person IS NOT NULL AND pick_person<>'') OR "
            "(substr(check_time,1,10)=? AND check_person IS NOT NULL AND check_person<>'')",
            (biz_date, biz_date),
        ),
        (
            "SELECT DISTINCT warehouse_code AS w FROM inbound_lines WHERE "
            "(recv_date=? AND recv_person IS NOT NULL AND TRIM(recv_person)<>'') OR "
            "(put_date=? AND put_person IS NOT NULL AND TRIM(put_person)<>'')",
            (biz_date, biz_date),
        ),
        (
            "SELECT DISTINCT warehouse_code AS w FROM labor_archive WHERE biz_date=?",
            (biz_date,),
        ),
    ):
        for row in conn.execute(sql, params):
            found.add(_norm_wh(row["w"]))
    return sorted(found)


def _snapshot_one(conn, biz_date, user, force, warehouse_code):
    existing = conn.execute(
        "SELECT COUNT(*) AS c FROM labor_archive WHERE biz_date=? AND warehouse_code=?",
        (biz_date, warehouse_code),
    ).fetchone()["c"]
    if existing and not force:
        return {"ok": False, "reason": "exists", "count": existing, "warehouse_code": warehouse_code}
    rows = collect(conn, biz_date, warehouse_code=warehouse_code)
    rows = [r for r in rows if (r["rows"] or 0) > 0]
    # 不允许空结果覆盖已有存档
    if not rows:
        return {"ok": False, "reason": "empty", "count": 0, "warehouse_code": warehouse_code}

    now = db.now_str()
    uid = user["id"] if user else None
    payload = []
    for r in rows:
        amount = float(r.get("amount") or 0)
        role = r["role"]
        payload.append((
            biz_date, r["person"], role, r["rows"] or 0, r["groups"] or 0,
            r["hours_auto"] or 0, r["hours_used"] or 0, r["rate"], now, uid,
            amount if role == "pick" else 0.0,
            amount if role == "check" else 0.0,
            amount if role == "receive" else 0.0,
            amount if role == "putaway" else 0.0,
            amount, warehouse_code,
        ))
    with db.transaction(conn):
        conn.execute("DELETE FROM labor_archive WHERE biz_date=? AND warehouse_code=?",
                     (biz_date, warehouse_code))
        conn.executemany(
            "INSERT INTO labor_archive(biz_date, person, role, rows, groups, hours_auto, "
            "hours_used, rate, archived_at, archived_by, pick_amount, check_amount, "
            "receive_amount, putaway_amount, amount, warehouse_code) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            payload,
        )
    db.bump_version(conn)
    return {"ok": True, "count": len(rows), "biz_date": biz_date, "replaced": bool(existing),
            "warehouse_code": warehouse_code}


def snapshot(conn, biz_date, user=None, force=False, warehouse_code=None):
    if warehouse_code is not None:
        return _snapshot_one(conn, biz_date, user, force, _norm_wh(warehouse_code))
    warehouses = _warehouses_for_date(conn, biz_date)
    if not warehouses:
        return {"ok": False, "reason": "empty", "count": 0}
    results = [_snapshot_one(conn, biz_date, user, force, wh) for wh in warehouses]
    if len(results) == 1:
        return results[0]
    aggregate = {
        "ok": any(r.get("ok") for r in results),
        "count": sum(int(r.get("count") or 0) for r in results),
        "biz_date": biz_date,
        "replaced": any(r.get("replaced") for r in results),
        "warehouses": results,
    }
    if not aggregate["ok"]:
        reasons = {r.get("reason") for r in results}
        aggregate["reason"] = "exists" if reasons == {"exists"} else "empty"
    return aggregate


def auto_archive(conn, user=None):
    """跨天补档：有人员作业数据、但还没有归档的历史作业日期。"""
    today = db.today_str()
    pairs = set()
    sqls = (
        "SELECT DISTINCT substr(pick_time,1,10) AS d, warehouse_code AS w FROM ship_lines "
        "WHERE pick_time <> '' AND pick_person IS NOT NULL AND pick_person <> '' "
        "UNION "
        "SELECT DISTINCT substr(check_time,1,10) AS d, warehouse_code AS w FROM ship_lines "
        "WHERE check_time <> '' AND check_person IS NOT NULL AND check_person <> '' "
        "UNION "
        "SELECT DISTINCT recv_date AS d, warehouse_code AS w FROM inbound_lines "
        "WHERE recv_date IS NOT NULL AND recv_date <> '' AND recv_person IS NOT NULL "
        "AND TRIM(recv_person) <> '' "
        "UNION "
        "SELECT DISTINCT put_date AS d, warehouse_code AS w FROM inbound_lines "
        "WHERE put_date IS NOT NULL AND put_date <> '' AND put_person IS NOT NULL "
        "AND TRIM(put_person) <> ''"
    )
    for r in conn.execute(sqls):
        if r["d"] and r["d"] < today:
            pairs.add((r["d"], _norm_wh(r["w"])))
    done = set()
    for biz_date, wh in sorted(pairs):
        exists = conn.execute(
            "SELECT 1 FROM labor_archive WHERE biz_date=? AND warehouse_code=? LIMIT 1",
            (biz_date, wh),
        ).fetchone()
        if exists:
            continue
        result = snapshot(conn, biz_date, user, force=False, warehouse_code=wh)
        if result.get("ok"):
            done.add(biz_date)
    return sorted(done)


def list_dates(conn):
    return rules.labor_archive_dates(conn)


def get(conn, biz_date):
    return rules.labor_archive_get(conn, biz_date)


def drop(conn, biz_date, warehouse_code=None):
    if warehouse_code is None:
        conn.execute("DELETE FROM labor_archive WHERE biz_date=?", (biz_date,))
    else:
        conn.execute("DELETE FROM labor_archive WHERE biz_date=? AND warehouse_code=?",
                     (biz_date, _norm_wh(warehouse_code)))
    db.bump_version(conn)
