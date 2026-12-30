# -*- coding: utf-8 -*-
"""入库总览（M6）只读聚合。

数据来源与口径：
- KPI 与"按仓库"里的实时值：直接按 `facts_inbound.compute_inbound_day` 口径
  汇总 `inbound_lines`（收货按 `recv_date`、上架按 `put_date`、金额=数量×调拨价），
  只统计当前账号可见且启用的仓库。
- 趋势/结算状态/人效：来自每日结算事实 `fact_inbound_day` /
  `fact_inbound_person_day`，每个仓每个业务日只取**最大 revision**，再跨仓加总。
- 仓库范围统一走 `warehouses.effective_warehouse_codes`；总部=全部启用仓，
  普通账号=所属分公司启用仓，顶栏选中仓时只看该仓。无可见仓时返回全 0。
"""
import datetime
import re

from backend.core import db
from backend.core import warehouses
from backend.domain import inbound_flow
from backend.settlement import facts_inbound

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FIELDS = (
    "receive_lines", "receive_qty", "receive_amount",
    "putaway_lines", "putaway_qty", "putaway_amount",
    "receive_orders", "putaway_orders", "suppliers", "parts",
)
_INT_FIELDS = {"receive_lines", "putaway_lines", "receive_orders", "putaway_orders", "suppliers", "parts"}
_NAMES = {
    "receive_lines": "收货行数", "receive_qty": "收货数量", "receive_amount": "收货金额",
    "putaway_lines": "上架行数", "putaway_qty": "上架数量", "putaway_amount": "上架金额",
    "receive_orders": "收货单数", "putaway_orders": "上架单数", "suppliers": "供应商数", "parts": "品种数",
}
DEFAULT_DAYS = 14
MAX_DAYS = 90


def _check_date(value):
    text = str(value or "").strip()
    if not _DATE_RE.match(text):
        raise ValueError("date 必须是 YYYY-MM-DD")
    try:
        datetime.datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ValueError("date 不是合法日期")
    return text


def _empty():
    return {f: (0 if f in _INT_FIELDS else 0.0) for f in _FIELDS}


def _add(dst, row):
    for f in _FIELDS:
        val = row.get(f) if isinstance(row, dict) else row[f]
        if f in _INT_FIELDS:
            dst[f] = int(dst.get(f, 0)) + int(val or 0)
        else:
            dst[f] = round(float(dst.get(f, 0.0)) + float(val or 0.0), 4)


def _round_metrics(metrics):
    out = {}
    for f in _FIELDS:
        out[f] = int(metrics.get(f, 0)) if f in _INT_FIELDS else round(float(metrics.get(f, 0.0)), 4)
    return out


def _in_clause(codes):
    return ",".join("?" * len(codes))


def _live_metrics(conn, codes, biz_date):
    total = _empty()
    by_wh = {}
    for code in codes:
        try:
            m = facts_inbound.compute_inbound_day(conn, code, biz_date)
        except Exception:  # noqa: BLE001 - 单仓计算异常不影响其余仓
            m = _empty()
        by_wh[code] = _round_metrics(m)
        _add(total, m)
    return _round_metrics(total), by_wh


def _fact_rows(conn, codes, date_from, date_to):
    """每仓每日仅取最大 revision。"""
    if not codes:
        return []
    marks = _in_clause(codes)
    return conn.execute(
        "SELECT f.* FROM fact_inbound_day f "
        "JOIN (SELECT warehouse_code, biz_date, MAX(revision) AS rev FROM fact_inbound_day "
        "      WHERE biz_date BETWEEN ? AND ? AND warehouse_code IN (%s) "
        "      GROUP BY warehouse_code, biz_date) m "
        "  ON f.warehouse_code=m.warehouse_code AND f.biz_date=m.biz_date AND f.revision=m.rev"
        % marks,
        [date_from, date_to] + list(codes),
    ).fetchall()


def _person_rows(conn, codes, biz_date):
    if not codes:
        return []
    marks = _in_clause(codes)
    return conn.execute(
        "SELECT p.* FROM fact_inbound_person_day p "
        "JOIN (SELECT warehouse_code, MAX(revision) AS rev FROM fact_inbound_person_day "
        "      WHERE biz_date=? AND warehouse_code IN (%s) GROUP BY warehouse_code) m "
        "  ON p.warehouse_code=m.warehouse_code AND p.revision=m.rev "
        "WHERE p.biz_date=? ORDER BY p.warehouse_code, p.role, p.person" % marks,
        [biz_date] + list(codes) + [biz_date],
    ).fetchall()


def _month_metrics(conn, codes, date_from, date_to):
    """源表实时口径的区间汇总（本月至今）：与 live 同一套表/关联/过滤，只是日期放宽到区间。

    仅返回行数/数量/金额/单数；不跨日去重，因此订单数等是"该区间内出现的单号数"，
    与逐日事实相加的口径（逐日去重后再相加）不同，前端只展示行数/数量/金额。
    """
    out = {
        "date_from": date_from, "date_to": date_to,
        "receive_lines": 0, "receive_qty": 0.0, "receive_amount": 0.0, "receive_orders": 0,
        "putaway_lines": 0, "putaway_qty": 0.0, "putaway_amount": 0.0, "putaway_orders": 0,
    }
    if not codes:
        return out
    marks = _in_clause(codes)
    recv = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.recv_date BETWEEN ? AND ? AND l.warehouse_code IN (%s)" % marks,
        [date_from, date_to] + list(codes),
    ).fetchone()
    put = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.put_date BETWEEN ? AND ? AND l.warehouse_code IN (%s)" % marks,
        [date_from, date_to] + list(codes),
    ).fetchone()
    out.update({
        "receive_lines": int(recv["lines"] or 0),
        "receive_qty": round(float(recv["qty"] or 0.0), 4),
        "receive_amount": round(float(recv["amount"] or 0.0), 4),
        "receive_orders": int(recv["orders"] or 0),
        "putaway_lines": int(put["lines"] or 0),
        "putaway_qty": round(float(put["qty"] or 0.0), 4),
        "putaway_amount": round(float(put["amount"] or 0.0), 4),
        "putaway_orders": int(put["orders"] or 0),
    })
    return out


def _hourly(conn, codes, biz_date):
    """业务日 00–23 时的收货/上架行数、数量、金额：按 recv_time/put_time 的小时分桶。"""
    buckets = {}
    for hour in range(24):
        buckets[hour] = {
            "hour": hour,
            "receive_lines": 0, "receive_qty": 0.0, "receive_amount": 0.0,
            "putaway_lines": 0, "putaway_qty": 0.0, "putaway_amount": 0.0,
        }
    if not codes:
        return [buckets[h] for h in range(24)]
    marks = _in_clause(codes)
    recv_rows = conn.execute(
        "SELECT substr(l.recv_time, 12, 2) AS hh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.recv_date = ? AND length(l.recv_time) = 19 "
        "AND l.warehouse_code IN (%s) GROUP BY hh" % marks,
        [biz_date] + list(codes),
    ).fetchall()
    for row in recv_rows:
        try:
            hour = int(row["hh"])
        except (TypeError, ValueError):
            continue
        if 0 <= hour <= 23:
            buckets[hour]["receive_lines"] = int(row["lines"] or 0)
            buckets[hour]["receive_qty"] = round(float(row["qty"] or 0.0), 4)
            buckets[hour]["receive_amount"] = round(float(row["amount"] or 0.0), 4)
    put_rows = conn.execute(
        "SELECT substr(l.put_time, 12, 2) AS hh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.put_date = ? AND length(l.put_time) = 19 "
        "AND l.warehouse_code IN (%s) GROUP BY hh" % marks,
        [biz_date] + list(codes),
    ).fetchall()
    for row in put_rows:
        try:
            hour = int(row["hh"])
        except (TypeError, ValueError):
            continue
        if 0 <= hour <= 23:
            buckets[hour]["putaway_lines"] = int(row["lines"] or 0)
            buckets[hour]["putaway_qty"] = round(float(row["qty"] or 0.0), 4)
            buckets[hour]["putaway_amount"] = round(float(row["amount"] or 0.0), 4)
    return [buckets[h] for h in range(24)]


# ---- 已收货未上架（源表实时快照） -------------------------------------------
_UNKNOWN_ZONE_CODE = "__unknown__"


def _single_zone_names(conn):
    """只取单字符库区代码（B/C/D/E/F 等）用于“推荐库位首字符 → 库区”的展示映射。"""
    try:
        rows = conn.execute("SELECT zone, display_name FROM zone_names").fetchall()
    except Exception:  # noqa: BLE001 - 旧库/测试库缺字典表时全部归为未知
        return {}
    out = {}
    for row in rows:
        zone = str(row[0] or "").strip().upper()
        if len(zone) != 1:
            continue
        out[zone] = str(row[1] or "").strip() or zone
    return out


def _zone_of(raw_zone, names):
    code = str(raw_zone or "").strip().upper()
    if code and code in names:
        return code, names[code]
    return "", "未知"


def _pending_snapshot(conn, codes, anchor):
    """已收货未上架汇总（当前账本快照）。

    口径：仅 DataDrive 行（authority='dm'），收货截止到业务日 anchor；
    `qty_put < qty_recv` 的明细视为待上架，未上架量 = 收货量 - 累计上架量（截零）。
    库区取推荐库位 suggest_loc 的首字符，仅匹配库区名称表中的单字符代码，
    其余（UNKNOWN、空值、未登记前缀）归为"未知"。该展示映射不改动任何业务口径。
    """
    empty = {
        "lines": 0, "qty": 0.0, "amount": 0.0, "by_zone": [], "by_date": [],
        "authority": "dm", "snapshot_at": db.now_str(), "anchor_date": anchor,
    }
    if not codes:
        return empty
    marks = _in_clause(codes)
    rows = conn.execute(
        "SELECT l.recv_date AS recv_date, "
        "UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1)) AS zc, "
        "COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM((COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.warehouse_code IN (%s) AND l.authority = 'dm' "
        "AND COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ? "
        "GROUP BY l.recv_date, zc ORDER BY l.recv_date" % marks,
        list(codes) + [anchor],
    ).fetchall()
    names = _single_zone_names(conn)
    zones = {}
    dates = {}
    total_lines = 0
    total_qty = 0.0
    total_amount = 0.0
    anchor_day = datetime.datetime.strptime(anchor, "%Y-%m-%d").date()
    for row in rows:
        code, zname = _zone_of(row["zc"], names)
        lines = int(row["lines"] or 0)
        qty = round(float(row["qty"] or 0.0), 4)
        amount = round(float(row["amount"] or 0.0), 4)
        recv_date = row["recv_date"]
        if not recv_date or lines <= 0:
            continue
        key = code or _UNKNOWN_ZONE_CODE
        z = zones.setdefault(key, {
            "zone_code": code, "zone_name": zname,
            "lines": 0, "qty": 0.0, "amount": 0.0,
            "oldest_recv_date": recv_date, "max_wait_days": 0,
        })
        z["lines"] += lines
        z["qty"] = round(z["qty"] + qty, 4)
        z["amount"] = round(z["amount"] + amount, 4)
        if recv_date < z["oldest_recv_date"]:
            z["oldest_recv_date"] = recv_date
        d = dates.setdefault(recv_date, {"recv_date": recv_date, "lines": 0, "zones": {}})
        dz = d["zones"].setdefault(key, {
            "zone_code": code, "zone_name": zname, "lines": 0, "qty": 0.0, "amount": 0.0,
        })
        dz["lines"] += lines
        dz["qty"] = round(dz["qty"] + qty, 4)
        dz["amount"] = round(dz["amount"] + amount, 4)
        d["lines"] += lines
        total_lines += lines
        total_qty = round(total_qty + qty, 4)
        total_amount = round(total_amount + amount, 4)
    by_zone = sorted(zones.values(), key=lambda z: (-z["lines"], z["zone_name"]))
    for z in by_zone:
        try:
            waited = (anchor_day - datetime.datetime.strptime(z["oldest_recv_date"], "%Y-%m-%d").date()).days
        except (TypeError, ValueError):
            waited = 0
        z["max_wait_days"] = max(0, int(waited))
    by_date = []
    for date in sorted(dates):
        d = dates[date]
        by_date.append({
            "recv_date": date,
            "lines": d["lines"],
            "zones": sorted(d["zones"].values(), key=lambda z: (-z["lines"], z["zone_name"])),
        })
    return {
        "lines": total_lines,
        "qty": total_qty,
        "amount": total_amount,
        "by_zone": by_zone,
        "by_date": by_date,
        "authority": "dm",
        "snapshot_at": db.now_str(),
        "anchor_date": anchor,
    }


def pending_rows(conn, user, zone=None, recv_date=None, limit=50, offset=0, anchor_date=None):
    """已收货未上架明细（分页），口径与 `_pending_snapshot` 完全一致。"""
    anchor = _check_date(anchor_date) if anchor_date else db.today_str()
    if recv_date:
        recv_date = _check_date(recv_date)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    limit = max(1, min(200, limit))
    offset = max(0, offset)
    codes = warehouses.effective_warehouse_codes(conn, user)
    names = {w["code"]: (w.get("name") or w["code"]) for w in warehouses.list_warehouses(conn)}
    out = {
        "anchor_date": anchor, "zone": zone or "", "recv_date": recv_date or "",
        "limit": limit, "offset": offset, "total": 0, "has_more": False,
        "rows": [], "as_of": db.now_str(), "authority": "dm",
    }
    if not codes:
        return out
    marks = _in_clause(codes)
    where = (
        "l.warehouse_code IN (%s) AND l.authority = 'dm' "
        "AND COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ?" % marks
    )
    params = list(codes) + [anchor]
    zone_key = str(zone or "").strip()
    if zone_key:
        names_map = _single_zone_names(conn)
        if zone_key.lower() == _UNKNOWN_ZONE_CODE or zone_key.upper() == "UNKNOWN":
            known = sorted(names_map.keys())
            if known:
                where += " AND UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1)) NOT IN (%s)" % _in_clause(known)
                params.extend(known)
        else:
            where += " AND UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1)) = ?"
            params.append(zone_key.upper())
    if recv_date:
        where += " AND l.recv_date = ?"
        params.append(recv_date)
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM inbound_lines l WHERE " + where,
        params,
    ).fetchone()["n"]
    out["total"] = int(total or 0)
    rows = conn.execute(
        "SELECT l.warehouse_code, l.recv_date, l.recv_no, l.part_code, l.part_name, l.suggest_loc, "
        "l.qty_recv, l.qty_put, COALESCE(p.price, 0) AS price, l.supplier "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE " + where + " ORDER BY l.recv_date, l.recv_no, l.part_code, l.id LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()
    names_map = _single_zone_names(conn)
    anchor_day = datetime.datetime.strptime(anchor, "%Y-%m-%d").date()
    for row in rows:
        qty_recv = float(row["qty_recv"] or 0.0)
        qty_put = float(row["qty_put"] or 0.0)
        pending_qty = max(0.0, qty_recv - qty_put)
        code, zname = _zone_of(str(row["suggest_loc"] or "").strip()[:1], names_map)
        try:
            wait_days = max(0, (anchor_day - datetime.datetime.strptime(row["recv_date"], "%Y-%m-%d").date()).days)
        except (TypeError, ValueError):
            wait_days = 0
        out["rows"].append({
            "warehouse_code": row["warehouse_code"],
            "warehouse_name": names.get(row["warehouse_code"], row["warehouse_code"]),
            "recv_date": row["recv_date"],
            "wait_days": wait_days,
            "recv_no": row["recv_no"] or "",
            "part_code": row["part_code"] or "",
            "part_name": row["part_name"] or "",
            "suggest_loc": row["suggest_loc"] or "",
            "zone_code": code,
            "zone_name": zname,
            "supplier": row["supplier"] or "",
            "qty_recv": round(qty_recv, 4),
            "qty_put": round(qty_put, 4),
            "pending_qty": round(pending_qty, 4),
            "amount": round(pending_qty * float(row["price"] or 0.0), 4),
        })
    out["has_more"] = offset + len(out["rows"]) < out["total"]
    return out


def overview(conn, user, days=DEFAULT_DAYS, anchor_date=None):
    """返回入库总览数据。`user` 为 Handler.user 风格的 dict（至少含 id / selected_warehouse）。"""
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    days = max(1, min(MAX_DAYS, days))
    anchor = _check_date(anchor_date) if anchor_date else db.today_str()
    start = (datetime.datetime.strptime(anchor, "%Y-%m-%d").date() - datetime.timedelta(days=days - 1)).isoformat()

    codes = warehouses.effective_warehouse_codes(conn, user)
    wh_order = {w["code"]: i for i, w in enumerate(warehouses.list_warehouses(conn))}
    names = {w["code"]: (w.get("name") or w["code"]) for w in warehouses.list_warehouses(conn)}

    live_total, live_by_wh = _live_metrics(conn, codes, anchor)
    month_from = anchor[:8] + "01"
    month = _month_metrics(conn, codes, month_from, anchor)
    hourly = _hourly(conn, codes, anchor)
    pending = _pending_snapshot(conn, codes, anchor)

    # 结算事实：按日跨仓加总
    fact_by_date = {}
    fact_by_wh = {}
    for row in _fact_rows(conn, codes, start, anchor):
        item = dict(row)
        date = item["biz_date"]
        if date not in fact_by_date:
            fact_by_date[date] = dict(_empty(), warehouses=0)
        _add(fact_by_date[date], item)
        fact_by_date[date]["warehouses"] = int(fact_by_date[date].get("warehouses", 0)) + 1
        fact_by_wh[(item["warehouse_code"], date)] = item

    daily = []
    cursor = datetime.datetime.strptime(start, "%Y-%m-%d").date()
    end = datetime.datetime.strptime(anchor, "%Y-%m-%d").date()
    while cursor <= end:
        date = cursor.isoformat()
        row = fact_by_date.get(date) or dict(_empty(), warehouses=0)
        daily.append(dict(_round_metrics(row), biz_date=date, warehouses=int(row.get("warehouses", 0))))
        cursor += datetime.timedelta(days=1)
    period = _empty()
    for row in daily:
        _add(period, row)

    warehouses_out = []
    for code in codes:
        fact = fact_by_wh.get((code, anchor))
        item = {
            "warehouse_code": code,
            "warehouse_name": names.get(code, code),
            "live": live_by_wh.get(code) or _empty(),
            "fact": _round_metrics(fact) if fact else None,
            "fact_revision": int(fact["revision"]) if fact else None,
            "fact_status": (fact.get("status") or "") if fact else "",
            "fact_computed_at": fact.get("computed_at") if fact else None,
        }
        warehouses_out.append(item)
    warehouses_out.sort(key=lambda x: (wh_order.get(x["warehouse_code"], 999999), x["warehouse_code"]))

    # 当日结算汇总：若该日至少有一个仓有事实行才给汇总值
    fact_today = None
    if any(w["fact"] is not None for w in warehouses_out):
        total = _empty()
        covered = 0
        statuses = {}
        for w in warehouses_out:
            if w["fact"] is None:
                continue
            _add(total, w["fact"])
            covered += 1
            statuses[w["fact_status"] or "unknown"] = statuses.get(w["fact_status"] or "unknown", 0) + 1
        fact_today = {
            **_round_metrics(total),
            "warehouses": covered,
            "provisional": int(statuses.get("provisional", 0)),
            "finalized": int(statuses.get("finalized", 0)),
            "statuses": statuses,
        }

    people = []
    people_summary = {"receive": {"rows": 0, "hours_used": 0.0, "amount": 0.0},
                      "putaway": {"rows": 0, "hours_used": 0.0, "amount": 0.0}}
    for row in _person_rows(conn, codes, anchor):
        item = dict(row)
        people.append({
            "warehouse_code": item["warehouse_code"],
            "warehouse_name": names.get(item["warehouse_code"], item["warehouse_code"]),
            "person": item["person"],
            "role": item["role"],
            "rows": int(item.get("rows") or 0),
            "hours_auto": float(item.get("hours_auto") or 0.0),
            "hours_used": float(item.get("hours_used") or 0.0),
            "amount": float(item.get("amount") or 0.0),
            "revision": int(item.get("revision") or 0),
        })
        role = item.get("role")
        if role in people_summary:
            bucket = people_summary[role]
            bucket["rows"] += int(item.get("rows") or 0)
            bucket["hours_used"] = round(bucket["hours_used"] + float(item.get("hours_used") or 0.0), 2)
            bucket["amount"] = round(bucket["amount"] + float(item.get("amount") or 0.0), 2)
    people.sort(key=lambda x: (wh_order.get(x["warehouse_code"], 999999), x["role"], x["person"]))

    selected = str((user or {}).get("selected_warehouse") or "").strip() if isinstance(user, dict) else ""
    flow = inbound_flow.build_flow_cached(conn, codes, anchor, warehouse_names=names)
    return {
        "as_of": db.now_str(),
        "today": db.today_str(),
        "anchor_date": anchor,
        "date_from": start,
        "date_to": anchor,
        "days": days,
        "scope": {"warehouse_codes": list(codes), "selected_warehouse": selected},
        "live": live_total,
        "month": month,
        "hourly": hourly,
        "pending": pending,
        "fact_today": fact_today,
        "daily": daily,
        "period": _round_metrics(period),
        "warehouses": warehouses_out,
        "people": people,
        "people_summary": people_summary,
        "flow": flow,
        "amount_unit": "yuan",
        "metric_names": dict(_NAMES),
        "source_note": "今日/本月实时 KPI 与分时取自源表；已收货未上架为 DataDrive 源表实时快照（按推荐库位首字符映射库区名称）；在途/已装箱未发运/未收结余与到期预警取自状态快照库；日趋势、结算状态、人效取自每日结算事实（每仓每日最新 revision）。",
    }
