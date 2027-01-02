# -*- coding: utf-8 -*-
"""入库总览（M6）只读聚合。

数据来源与口径：
- KPI 与"按仓库"里的实时值：直接按 `facts_inbound.compute_inbound_day` 口径
  汇总 `inbound_lines`（收货按 `recv_date`、上架按 `put_date`、金额=数量×调拨价），
  只统计当前账号可见且启用的仓库。
- 趋势/结算状态/人效：来自每日结算事实 `fact_inbound_day` /
  `fact_inbound_person_day`，每个仓每个业务日只取账本 `settle_state.current_revision`
  指向的当前版本（不是最大 revision），再跨仓加总；状态以账本为准。
- 仓库范围统一走 `warehouses.effective_warehouse_codes`；总部=全部启用仓，
  普通账号=所属分公司启用仓，顶栏选中仓时只看该仓。无可见仓时返回全 0。
"""
import copy
import datetime
import re
import threading
from collections import OrderedDict

from backend.core import db
from backend.core import warehouses
from backend.domain import inbound_data
from backend.domain import inbound_flow

# 本月至今实时汇总 / 已收货未上架快照需要扫描较长时间窗；按
# (数据写入序号 + 备件价格签名 + 仓库范围 + 日期) 缓存，任何 inbound_lines 写入
# 触发器都会推进 inbound_seq，保证不会读到旧值。容量有界。
_INBOUND_CACHE = OrderedDict()
_INBOUND_CACHE_LOCK = threading.Lock()
_INBOUND_CACHE_MAX = 64


def _conn_db_path(conn):
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if str(row[1]) == "main":
                return str(row[2] or "")
    except Exception:  # noqa: BLE001
        pass
    return str(db.DB_PATH or "")


def _inbound_cache_key(conn, kind, codes, *args):
    try:
        row = conn.execute(
            "SELECT value FROM agg_counters WHERE name='inbound_seq'"
        ).fetchone()
        if row is None:
            return None
        seq = int(row[0] or 0)
    except Exception:  # noqa: BLE001
        # 极简测试库没有写入序号表时不做缓存，避免绕过触发器时读到旧值
        return None
    try:
        from backend.domain import rollup

        price_sig = rollup._inbound_price_sig(conn)
    except Exception:  # noqa: BLE001
        price_sig = ""
    return (kind, _conn_db_path(conn), tuple(codes or ()), seq, price_sig) + tuple(args)


def _inbound_cache_get(key):
    with _INBOUND_CACHE_LOCK:
        value = _INBOUND_CACHE.get(key)
        if value is not None:
            _INBOUND_CACHE.move_to_end(key)
            return copy.deepcopy(value)
        return None


def _inbound_cache_put(key, value):
    with _INBOUND_CACHE_LOCK:
        _INBOUND_CACHE[key] = copy.deepcopy(value)
        _INBOUND_CACHE.move_to_end(key)
        while len(_INBOUND_CACHE) > _INBOUND_CACHE_MAX:
            _INBOUND_CACHE.popitem(last=False)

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
    """业务日实时口径：规范入库行 + 订单类型白名单（与页面其他板块同源）。"""
    total = _empty()
    by_wh = {code: _empty() for code in codes}
    if not codes:
        return _round_metrics(total), by_wh
    from backend.domain import rollup

    rows = rollup.inbound_daily(conn, codes, biz_date)
    if rows is not None:
        for row in rows:
            wh = str(row["warehouse_code"] or "")
            if wh not in by_wh:
                continue
            kind = str(row["metric_kind"] or "")
            if kind == "recv":
                by_wh[wh]["receive_lines"] = int(row["lines"] or 0)
                by_wh[wh]["receive_qty"] = round(float(row["qty"] or 0.0), 4)
                by_wh[wh]["receive_amount"] = round(float(row["amount"] or 0.0), 4)
                by_wh[wh]["receive_orders"] = int(row["orders"] or 0)
                by_wh[wh]["suppliers"] = int(row["suppliers"] or 0)
                by_wh[wh]["parts"] = int(row["parts"] or 0)
            elif kind == "put":
                by_wh[wh]["putaway_lines"] = int(row["lines"] or 0)
                by_wh[wh]["putaway_qty"] = round(float(row["qty"] or 0.0), 4)
                by_wh[wh]["putaway_amount"] = round(float(row["amount"] or 0.0), 4)
                by_wh[wh]["putaway_orders"] = int(row["orders"] or 0)
        for code in codes:
            m = by_wh[code]
            _add(total, m)
            by_wh[code] = _round_metrics(m)
        return _round_metrics(total), by_wh

    recv_from, recv_params = inbound_data.canonical_from(
        codes, "l.recv_date = ?", [biz_date], conn=conn
    )
    put_from, put_params = inbound_data.canonical_from(
        codes,
        "l.recv_date IN (SELECT DISTINCT recv_date FROM inbound_lines WHERE put_date = ?)",
        [biz_date],
        conn=conn,
    )
    try:
        recv_rows = conn.execute(
            "SELECT l.warehouse_code AS wh, COUNT(*) AS lines, "
            "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
            "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount, "
            "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders, "
            "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.supplier, '')) <> '' THEN TRIM(l.supplier) END) AS suppliers, "
            "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.part_code, '')) <> '' THEN TRIM(l.part_code) END) AS parts "
            "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE l.recv_date = ? GROUP BY l.warehouse_code" % recv_from,
            recv_params + [biz_date],
        ).fetchall()
        for row in recv_rows:
            wh = str(row["wh"] or "")
            if wh not in by_wh:
                continue
            by_wh[wh]["receive_lines"] = int(row["lines"] or 0)
            by_wh[wh]["receive_qty"] = round(float(row["qty"] or 0.0), 4)
            by_wh[wh]["receive_amount"] = round(float(row["amount"] or 0.0), 4)
            by_wh[wh]["receive_orders"] = int(row["orders"] or 0)
            by_wh[wh]["suppliers"] = int(row["suppliers"] or 0)
            by_wh[wh]["parts"] = int(row["parts"] or 0)
        put_rows = conn.execute(
            "SELECT l.warehouse_code AS wh, COUNT(*) AS lines, "
            "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
            "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount, "
            "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders "
            "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE l.put_date = ? GROUP BY l.warehouse_code" % put_from,
            put_params + [biz_date],
        ).fetchall()
        for row in put_rows:
            wh = str(row["wh"] or "")
            if wh not in by_wh:
                continue
            by_wh[wh]["putaway_lines"] = int(row["lines"] or 0)
            by_wh[wh]["putaway_qty"] = round(float(row["qty"] or 0.0), 4)
            by_wh[wh]["putaway_amount"] = round(float(row["amount"] or 0.0), 4)
            by_wh[wh]["putaway_orders"] = int(row["orders"] or 0)
    except Exception:  # noqa: BLE001 - 极端旧库/异常时保持全 0，不破坏其余板块
        return _round_metrics(total), {code: _round_metrics(_empty()) for code in codes}
    for code in codes:
        m = by_wh[code]
        _add(total, m)
        by_wh[code] = _round_metrics(m)
    return _round_metrics(total), by_wh


def _fact_rows(conn, codes, date_from, date_to):
    """每仓每日仅取 settle_state.current_revision 指向的当前事实。"""
    if not codes:
        return []
    marks = _in_clause(codes)
    return conn.execute(
        "SELECT f.*, s.status AS settle_status FROM fact_inbound_day f "
        "JOIN settle_state s ON s.warehouse_code=f.warehouse_code AND s.biz_date=f.biz_date "
        "  AND s.current_revision=f.revision "
        "WHERE f.biz_date BETWEEN ? AND ? AND f.warehouse_code IN (%s)"
        % marks,
        [date_from, date_to] + list(codes),
    ).fetchall()


def _person_rows(conn, codes, biz_date):
    if not codes:
        return []
    marks = _in_clause(codes)
    return conn.execute(
        "SELECT p.* FROM fact_inbound_person_day p "
        "JOIN settle_state s ON s.warehouse_code=p.warehouse_code AND s.biz_date=p.biz_date "
        "  AND s.current_revision=p.revision "
        "WHERE p.biz_date=? AND p.warehouse_code IN (%s) "
        "ORDER BY p.warehouse_code, p.role, p.person" % marks,
        [biz_date] + list(codes),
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
    cache_key = _inbound_cache_key(conn, "month", codes, date_from, date_to)
    if cache_key is not None:
        cached = _inbound_cache_get(cache_key)
        if cached is not None:
            return cached
    recv_from, recv_params = inbound_data.canonical_from(
        codes, "l.recv_date BETWEEN ? AND ?", [date_from, date_to], conn=conn
    )
    put_from, put_params = inbound_data.canonical_from(
        codes,
        "l.recv_date IN (SELECT DISTINCT recv_date FROM inbound_lines WHERE put_date BETWEEN ? AND ?)",
        [date_from, date_to],
        conn=conn,
    )
    recv = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders "
        "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.recv_date BETWEEN ? AND ?" % recv_from,
        recv_params + [date_from, date_to],
    ).fetchone()
    put = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders "
        "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.put_date BETWEEN ? AND ?" % put_from,
        put_params + [date_from, date_to],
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
    if cache_key is not None:
        _inbound_cache_put(cache_key, out)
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
    from backend.domain import rollup

    agg_rows = rollup.inbound_hourly(conn, codes, biz_date)
    if agg_rows is not None:
        for row in agg_rows:
            try:
                hour = int(row["hour"])
            except (TypeError, ValueError):
                continue
            if not (0 <= hour <= 23):
                continue
            kind = str(row["metric_kind"] or "")
            prefix = "receive" if kind == "recv" else ("putaway" if kind == "put" else "")
            if not prefix:
                continue
            buckets[hour][prefix + "_lines"] += int(row["lines"] or 0)
            buckets[hour][prefix + "_qty"] = round(
                buckets[hour][prefix + "_qty"] + float(row["qty"] or 0.0), 4
            )
            buckets[hour][prefix + "_amount"] = round(
                buckets[hour][prefix + "_amount"] + float(row["amount"] or 0.0), 4
            )
        return [buckets[h] for h in range(24)]
    recv_from, recv_params = inbound_data.canonical_from(
        codes, "l.recv_date = ?", [biz_date], conn=conn
    )
    put_from, put_params = inbound_data.canonical_from(
        codes,
        "l.recv_date IN (SELECT DISTINCT recv_date FROM inbound_lines WHERE put_date = ?)",
        [biz_date],
        conn=conn,
    )
    recv_rows = conn.execute(
        "SELECT substr(l.recv_time, 12, 2) AS hh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.recv_date = ? AND length(l.recv_time) = 19 GROUP BY hh" % recv_from,
        recv_params + [biz_date],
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
        "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.put_date = ? AND length(l.put_time) = 19 GROUP BY hh" % put_from,
        put_params + [biz_date],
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


def _inbound_columns(conn):
    try:
        return {str(r[1]) for r in conn.execute("PRAGMA table_info(inbound_lines)").fetchall()}
    except Exception:  # noqa: BLE001
        return set()


def _pending_snapshot(conn, codes, anchor):
    """已收货未上架汇总（当前账本快照）。

    口径：仅 DataDrive 行（authority='dm'），收货截止到业务日 anchor；
    `qty_put < qty_recv` 的明细视为待上架，未上架量 = 收货量 - 累计上架量（截零）。
    库区取 DM 落账时由 LOC×ZONE 解析并写入的 zone_code / zone_name（权威映射）；
    旧测试库无新列时回退首字符字典。
    """
    empty = {
        "lines": 0, "qty": 0.0, "amount": 0.0, "by_zone": [], "by_date": [],
        "authority": "dm", "snapshot_at": db.now_str(), "anchor_date": anchor,
    }
    if not codes:
        return empty
    cache_key = _inbound_cache_key(conn, "pending", codes, anchor)
    if cache_key is not None:
        cached = _inbound_cache_get(cache_key)
        if cached is not None:
            cached["snapshot_at"] = db.now_str()
            return cached
    from_sql, base_params = inbound_data.canonical_from(
        codes, "l.recv_date <= ?", [anchor], conn=conn, authority="dm"
    )
    use_zone = {"zone_code", "zone_name"}.issubset(_inbound_columns(conn))
    if use_zone:
        rows = conn.execute(
            "SELECT l.recv_date AS recv_date, COALESCE(l.zone_code, '') AS zc, "
            "COALESCE(l.zone_name, '') AS zn, "
            "UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1)) AS legacy_zc, "
            "COUNT(*) AS lines, "
            "COALESCE(SUM(COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)), 0) AS qty, "
            "COALESCE(SUM((COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)) * COALESCE(p.price, 0)), 0) AS amount "
            "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ? "
            "GROUP BY l.recv_date, COALESCE(l.zone_code, ''), COALESCE(l.zone_name, ''), "
            "UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1)) "
            "ORDER BY l.recv_date" % from_sql,
            base_params + [anchor],
        ).fetchall()
        names = _single_zone_names(conn)
    else:
        rows = conn.execute(
            "SELECT l.recv_date AS recv_date, "
            "UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1)) AS zc, "
            "COUNT(*) AS lines, "
            "COALESCE(SUM(COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)), 0) AS qty, "
            "COALESCE(SUM((COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)) * COALESCE(p.price, 0)), 0) AS amount "
            "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ? "
            "GROUP BY l.recv_date, zc ORDER BY l.recv_date" % from_sql,
            base_params + [anchor],
        ).fetchall()
        names = _single_zone_names(conn)
    zones = {}
    dates = {}
    total_lines = 0
    total_qty = 0.0
    total_amount = 0.0
    anchor_day = datetime.datetime.strptime(anchor, "%Y-%m-%d").date()
    for row in rows:
        if use_zone:
            code = str(row["zc"] or "").strip()
            zname = str(row["zn"] or "").strip()
            if code:
                if zname.upper() in ("OTHER", "UNKONWNZONE"):
                    code, zname = "", "未知"
                elif not zname:
                    zname = code
            else:
                # 旧行尚无 zone_code/zone_name 时，明细先沿用原首字符映射；
                # DM 重取/补齐后走权威 LOC×ZONE 结果。
                code, zname = _zone_of(str(row["legacy_zc"] or ""), names)
                if zname.upper() in ("OTHER", "UNKONWNZONE"):
                    code, zname = "", "未知"
            key = (code or _UNKNOWN_ZONE_CODE, zname)
        else:
            code, zname = _zone_of(row["zc"], names)
            key = code or _UNKNOWN_ZONE_CODE
        lines = int(row["lines"] or 0)
        qty = round(float(row["qty"] or 0.0), 4)
        amount = round(float(row["amount"] or 0.0), 4)
        recv_date = row["recv_date"]
        if not recv_date or lines <= 0:
            continue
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
    result = {
        "lines": total_lines,
        "qty": total_qty,
        "amount": total_amount,
        "by_zone": by_zone,
        "by_date": by_date,
        "authority": "dm",
        "snapshot_at": db.now_str(),
        "anchor_date": anchor,
    }
    if cache_key is not None:
        _inbound_cache_put(cache_key, result)
    return result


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
    filters = ["l.recv_date <= ?"]
    filter_params = [anchor]
    if recv_date:
        filters.append("l.recv_date = ?")
        filter_params.append(recv_date)
    from_sql, base_params = inbound_data.canonical_from(
        codes, " AND ".join(filters), filter_params, conn=conn, authority="dm"
    )
    where = "COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ?"
    params = list(base_params) + [anchor]
    zone_key = str(zone or "").strip()
    cols = _inbound_columns(conn)
    use_zone = {"zone_code", "zone_name"}.issubset(cols)
    has_ext = "ext_no" in cols
    if zone_key:
        if use_zone:
            names_map = _single_zone_names(conn)
            prefix_sql = "UPPER(SUBSTR(TRIM(COALESCE(l.suggest_loc, '')), 1, 1))"
            invalid_sql = "UPPER(TRIM(COALESCE(l.zone_name, ''))) IN ('OTHER', 'UNKONWNZONE')"
            legacy_ok = ("(l.zone_code IS NULL OR TRIM(l.zone_code) = '') AND NOT " + invalid_sql +
                         " AND UPPER(TRIM(COALESCE(l.suggest_loc, ''))) NOT IN ('', 'UNKNOWN')")
            if zone_key.lower() == _UNKNOWN_ZONE_CODE or zone_key.upper() == "UNKNOWN":
                known = sorted(names_map.keys())
                unk_legacy = ("((l.zone_code IS NULL OR TRIM(l.zone_code) = '') AND (" + invalid_sql +
                              " OR UPPER(TRIM(COALESCE(l.suggest_loc, ''))) IN ('', 'UNKNOWN')")
                if known:
                    unk_legacy += " OR " + prefix_sql + " NOT IN (%s)" % _in_clause(known)
                    params.extend(known)
                unk_legacy += "))"
                where += (" AND ((TRIM(COALESCE(l.zone_code, '')) <> '' AND " + invalid_sql + ") OR " + unk_legacy + ")")
            else:
                parts = zone_key.split("||", 1)
                code_part = parts[0].strip()
                name_part = parts[1].strip() if len(parts) > 1 else ""
                if code_part:
                    code_cond = "TRIM(COALESCE(l.zone_code, '')) = ?"
                    code_params = [code_part]
                    if name_part and name_part != "未知":
                        code_cond += " AND TRIM(COALESCE(l.zone_name, '')) = ?"
                        code_params.append(name_part)
                    parts_sql = ["(" + code_cond + ")"]
                    parts_params = list(code_params)
                    allow_legacy = (not name_part or name_part == "未知"
                                    or names_map.get(code_part.upper()) == name_part)
                    if allow_legacy:
                        parts_sql.append("(" + legacy_ok + " AND " + prefix_sql + " = ?)")
                        parts_params.append(code_part.upper())
                    where += " AND (" + " OR ".join(parts_sql) + ")"
                    params.extend(parts_params)
                else:
                    where += " AND (l.zone_code IS NULL OR TRIM(l.zone_code) = '')"
        else:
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
        "SELECT COUNT(*) AS n FROM %s WHERE " % from_sql + where,
        params,
    ).fetchone()["n"]
    out["total"] = int(total or 0)
    ext_sql = "COALESCE(l.ext_no, '') AS ext_no" if has_ext else "'' AS ext_no"
    zone_sql = ("COALESCE(l.zone_code, '') AS zone_code, COALESCE(l.zone_name, '') AS zone_name"
                if use_zone else "'' AS zone_code, '' AS zone_name")
    rows = conn.execute(
        "SELECT l.warehouse_code, l.recv_date, l.recv_no, l.part_code, l.part_name, l.suggest_loc, "
        "l.qty_recv, l.qty_put, COALESCE(p.price, 0) AS price, l.supplier, " + ext_sql + ", " + zone_sql + " "
        "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE " % from_sql + where + " ORDER BY l.recv_date, l.recv_no, l.part_code, l.id LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()
    names_map = _single_zone_names(conn)
    anchor_day = datetime.datetime.strptime(anchor, "%Y-%m-%d").date()
    for row in rows:
        qty_recv = float(row["qty_recv"] or 0.0)
        qty_put = float(row["qty_put"] or 0.0)
        pending_qty = max(0.0, qty_recv - qty_put)
        suggest = str(row["suggest_loc"] or "").strip()
        if use_zone:
            code = str(row["zone_code"] or "").strip()
            zname = str(row["zone_name"] or "").strip()
            if code:
                if zname.upper() in ("OTHER", "UNKONWNZONE"):
                    code, zname = "", "未知"
                elif not zname:
                    zname = code
            else:
                if zname.upper() in ("OTHER", "UNKONWNZONE") or suggest.upper() in ("", "UNKNOWN"):
                    code, zname = "", "未知"
                else:
                    code, zname = _zone_of(suggest[:1], names_map)
        else:
            code, zname = _zone_of(suggest[:1], names_map)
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
            "suggest_loc": suggest,
            "ext_no": row["ext_no"] or "",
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
        item["status"] = "finalized" if item.get("settle_status") == "finalized" else "provisional"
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
        "source_note": "今日/本月实时 KPI 与分时取自源表；已收货未上架为 DataDrive 源表实时快照（按推荐库位首字符映射库区名称）；在途/已装箱未发运/未收结余与到期预警取自状态快照库；日趋势、结算状态、人效取自每日结算事实（每仓每日按 settle_state.current_revision 取当前版本）。",
    }
