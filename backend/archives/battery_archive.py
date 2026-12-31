# -*- coding: utf-8 -*-
"""动力电池登记每日存档。"""
from backend import exporting
from backend.domain import battery
from backend.core import db


def _norm_wh(code):
    return str(code or "").strip() or "WMWHSE1"


def collect(conn, biz_date, warehouse_code=None):
    """实际登记日期的已确认行；订单日期可早于登记日期。"""
    data = battery.rows(conn, "", "", "", "confirmed", 1, None, True,
                        reg_from=biz_date, reg_to=biz_date, warehouse_code=warehouse_code)
    return data.get("rows") or []


def _warehouses_for_date(conn, biz_date):
    found = set()
    conf_wh = ("warehouse_code" if battery._has_column(conn, "battery_confirmations", "warehouse_code")
               else "'WMWHSE1'")
    arch_wh = ("warehouse_code" if battery._has_column(conn, "battery_daily_archive", "warehouse_code")
               else "'WMWHSE1'")
    for sql in (
        "SELECT DISTINCT %s AS w FROM battery_confirmations WHERE reg_date=?" % conf_wh,
        "SELECT DISTINCT %s AS w FROM battery_daily_archive WHERE biz_date=?" % arch_wh,
    ):
        for row in conn.execute(sql, (biz_date,)):
            found.add(_norm_wh(row["w"]))
    return sorted(found)


def _snapshot_one(conn, biz_date, user, force, warehouse_code):
    existing = conn.execute(
        "SELECT COUNT(*) AS c FROM battery_daily_archive WHERE biz_date=? AND warehouse_code=?",
        (biz_date, warehouse_code),
    ).fetchone()["c"]
    if existing and not force:
        return {"ok": False, "reason": "exists", "count": existing, "warehouse_code": warehouse_code}
    rows = collect(conn, biz_date, warehouse_code=warehouse_code)
    if not rows:
        # 空结果不覆盖已有存档（避免源数据暂时缺失时清空历史快照）
        return {"ok": False, "reason": "empty", "count": 0, "warehouse_code": warehouse_code}
    now = db.now_str()
    uid = user["id"] if user else None
    payload = [
        (
            biz_date, row.get("reg_date") or biz_date, index + 1, row.get("order_date"), row.get("group_no"),
            row.get("dealer_full"), row.get("dealer_short"), row.get("part_code"),
            row.get("part_name"), row.get("lines") or 0, row.get("qty") or 0,
            row.get("amount") or 0, row.get("picked") or 0, row.get("checked") or 0,
            row.get("zone"), row.get("doc_type"), row.get("freight_free"),
            row.get("region"), row.get("carrier"), row.get("dest_city"),
            row.get("address"), 1 if row.get("address_matched") else 0,
            1 if row.get("confirmed") else 0, now, uid, warehouse_code,
        )
        for index, row in enumerate(rows)
    ]
    with db.transaction(conn):
        conn.execute("DELETE FROM battery_daily_archive WHERE biz_date=? AND warehouse_code=?",
                     (biz_date, warehouse_code))
        conn.executemany(
            "INSERT INTO battery_daily_archive(biz_date, reg_date, seq, order_date, group_no, dealer_full, "
            "dealer_short, part_code, part_name, lines, qty, amount, picked, checked, zone, "
            "doc_type, freight_free, region, carrier, dest_city, address, address_matched, "
            "confirmed, archived_at, archived_by, warehouse_code) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
    """只补历史日期中尚无存档的电池快照，不覆盖已有存档。"""
    pairs = set()
    conf_wh = ("warehouse_code" if battery._has_column(conn, "battery_confirmations", "warehouse_code")
               else "'WMWHSE1'")
    arch_has_wh = battery._has_column(conn, "battery_daily_archive", "warehouse_code")
    for r in conn.execute(
        "SELECT DISTINCT reg_date AS d, %s AS w FROM battery_confirmations "
        "WHERE reg_date IS NOT NULL AND reg_date <> ''" % conf_wh
    ):
        pairs.add((r["d"], _norm_wh(r["w"])))
    today = db.today_str()
    done = set()
    for day, wh in sorted(pairs):
        if day >= today:
            continue
        if arch_has_wh:
            exists = conn.execute(
                "SELECT 1 FROM battery_daily_archive WHERE biz_date=? AND warehouse_code=? LIMIT 1",
                (day, wh),
            ).fetchone()
        else:
            exists = (wh == "WMWHSE1" and conn.execute(
                "SELECT 1 FROM battery_daily_archive WHERE biz_date=? LIMIT 1", (day,)
            ).fetchone())
        if exists:
            continue
        result = snapshot(conn, day, user, force=False, warehouse_code=wh)
        if result.get("ok"):
            done.add(day)
    return sorted(done)


def list_dates(conn):
    return [dict(r) for r in conn.execute(
        "SELECT biz_date, COUNT(*) AS rows, MAX(archived_at) AS archived_at "
        "FROM battery_daily_archive GROUP BY biz_date ORDER BY biz_date DESC"
    )]


def query(conn, date_from="", date_to="", q="", status="", page=1, page_size=50):
    page = max(1, int(page or 1))
    # page_size=None（或 <=0）表示不分页，导出用；界面请求仍按 1..200 钳制
    unpaged, page_size = exporting.page_args(page_size, 200)
    conds, params = [], []
    if date_from:
        conds.append("biz_date >= ?")
        params.append(date_from)
    if date_to:
        conds.append("biz_date <= ?")
        params.append(date_to)
    if q:
        like = "%" + str(q).strip() + "%"
        conds.append("(group_no LIKE ? OR dealer_full LIKE ? OR dealer_short LIKE ? OR part_code LIKE ? OR part_name LIKE ?)")
        params.extend([like] * 5)
    if str(status) in ("confirmed", "pending"):
        conds.append("confirmed = ?")
        params.append(1 if str(status) == "confirmed" else 0)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    total = conn.execute("SELECT COUNT(*) AS c FROM battery_daily_archive" + where, params).fetchone()["c"]
    order = " ORDER BY biz_date DESC, seq"
    if unpaged:
        page = 1
        pages = 1
        page_size = total or 1
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM battery_daily_archive" + where + order, params,
        )]
    else:
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM battery_daily_archive" + where + order + " LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        )]
    summary = conn.execute(
        "SELECT COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(qty),0) AS qty, "
        "COALESCE(SUM(amount),0) AS amount, COALESCE(SUM(picked),0) AS picked, "
        "COALESCE(SUM(checked),0) AS checked FROM battery_daily_archive" + where, params
    ).fetchone()
    return {"total": total, "page": page, "page_size": page_size, "pages": pages,
            "rows": rows, "summary": dict(summary)}


BATTERY_ARCHIVE_EXPORT_HEADERS = [
    "登记日期", "订单日期", "订单组号", "经销商", "备件编码", "备件名称", "行数", "数量", "金额",
    "拣货行数", "复核行数", "库区", "单据类型", "是否免运费", "区域", "承运商",
    "送达城市", "地址", "状态", "存档时间",
]


def export_table(conn, date_from="", date_to="", q="", status=""):
    """动力电池存档明细（不分页，导出用）：返回 (表头, 行数据)。"""
    data = query(conn, date_from, date_to, q, status, 1, None)
    items = []
    for r in data["rows"]:
        items.append([
            r.get("reg_date") or r.get("biz_date"), r.get("order_date"), r.get("group_no"),
            r.get("dealer_short") or r.get("dealer_full"), r.get("part_code"), r.get("part_name"),
            r.get("lines"), r.get("qty"), r.get("amount"), r.get("picked"), r.get("checked"),
            r.get("zone"), r.get("doc_type"), r.get("freight_free"), r.get("region"),
            r.get("carrier"), r.get("dest_city"), r.get("address"),
            "已登记" if r.get("confirmed") else "待登记", r.get("archived_at"),
        ])
    return BATTERY_ARCHIVE_EXPORT_HEADERS, items


def export_csv(conn, date_from="", date_to="", q="", status=""):
    """CSV 文本（仅作超出 XLSX 行数上限时的回退）。"""
    headers, items = export_table(conn, date_from, date_to, q, status)
    return exporting.csv_bytes([headers] + items)
