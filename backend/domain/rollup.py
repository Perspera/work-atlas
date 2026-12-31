# -*- coding: utf-8 -*-
"""预聚合汇总立方体（S2）：发运日 KPI 汇总表与增量刷新。

背景：看板 KPI / 总览每次都要对 ship_lines 做多表 JOIN + 分组（按订单组覆盖、
波次登记口径），数据量上来后单次冷算数百毫秒到数秒。这里把「业务日 × 仓库」
的发运 KPI 预聚合成 `agg_ship_daily_kpi`，明细写入时由触发器登记脏日期，
读取时只重算脏日期并直接查汇总桶，计算量从 O(N) 行级 JOIN 降到 O(仓库数)。

口径严格对齐 `rules.kpi`：
- 已登记波次：ship_lines.wave_no 匹配 wave_registry(biz_date, deleted_at IS NULL)；
- 订单组覆盖：order_overrides(biz_date, group_no) 的 include_flag / lines_override /
  amount_override；
- 无组号行不形成订单组（group_no_raw 为空的行不计入 groups）；
- 波次/运输单计数（waves/pending_waves/tms_waves）仍实时查小表，不进入汇总。

安全兜底：汇总表缺失、刷新失败或口径异常时 `ship_kpi` 返回 None，调用方回退
明细查询；`reconcile_ship_kpi` 用于上线前/测试中对账（差异必须为 0）。
"""
import re

from backend.core import db

TABLE = "agg_ship_daily_kpi"
STATE_TABLE = "agg_refresh_state"
DIRTY_TABLE = "agg_dirty"
_KPI_KEYS = ("groups", "lines", "amount", "picked", "checked", "out_lines", "ship_groups")

#: 与 rules.groups_sql / rules.kpi 等价的单日全仓明细聚合（显式走 main 表，
#: 不受请求连接上 TEMP VIEW 的仓库范围影响；范围过滤在读取汇总表时做）。
_DETAIL_SQL = """
SELECT g.warehouse_code AS warehouse_code,
       COUNT(*) AS groups,
       COALESCE(SUM(g.lines), 0) AS lines,
       COALESCE(SUM(g.amount), 0) AS amount,
       COALESCE(SUM(g.picked), 0) AS picked,
       COALESCE(SUM(g.checked), 0) AS checked,
       COALESCE(SUM(g.out_lines), 0) AS out_lines,
       COALESCE(SUM(CASE WHEN g.out_lines >= g.lines THEN 1 ELSE 0 END), 0) AS ship_groups
FROM (
  SELECT MAX(f.warehouse_code) AS warehouse_code,
         f.group_no AS group_no,
         COALESCE(MAX(f.lines_override), COUNT(*)) AS lines,
         COALESCE(MAX(f.amount_override), SUM(f.amount)) AS amount,
         SUM(CASE WHEN f.pick_time IS NOT NULL AND f.pick_time <> '' THEN 1 ELSE 0 END) AS picked,
         SUM(CASE WHEN (f.check_time IS NOT NULL AND f.check_time <> '')
                    OR (f.out_time IS NOT NULL AND f.out_time <> '') THEN 1 ELSE 0 END) AS checked,
         SUM(CASE WHEN f.out_time IS NOT NULL AND f.out_time <> '' THEN 1 ELSE 0 END) AS out_lines
  FROM (
    SELECT s.warehouse_code AS warehouse_code,
           COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no) AS group_no,
           s.group_no AS group_no_raw,
           COALESCE(ov.include_flag, 1) AS include_flag,
           ov.lines_override AS lines_override,
           ov.amount_override AS amount_override,
           s.amount AS amount, s.pick_time AS pick_time,
           s.check_time AS check_time, s.out_time AS out_time
    FROM main.ship_lines s
    INNER JOIN main.wave_registry wr
            ON wr.wave_no = s.wave_no AND wr.biz_date = ? AND wr.deleted_at IS NULL
           AND wr.warehouse_code = s.warehouse_code
    LEFT JOIN main.order_overrides ov
           ON ov.biz_date = ? AND ov.group_no = COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no)
          AND ov.warehouse_code = s.warehouse_code
  ) f
  WHERE COALESCE(f.include_flag, 1) = 1
    AND COALESCE(TRIM(f.group_no_raw), '') <> ''
  GROUP BY f.group_no
) g
GROUP BY g.warehouse_code
"""


def _scope_warehouse_codes(conn):
    """从请求连接的 TEMP VIEW 解析当前仓库范围：None=不限，[]=空集，否则编码列表。"""
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_temp_master WHERE type='view' AND name='ship_lines'"
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    sql = str((row["sql"] if not isinstance(row, tuple) else row[0]) or "")
    match = re.search(r"warehouse_code\s+IN\s*\(([^)]*)\)", sql)
    if match:
        return [item.replace("''", "'") for item in re.findall(r"'((?:[^']|'')*)'", match.group(1))]
    # 结算日结等专用连接会建 `WHERE warehouse_code = 'WMWHSE1'` 等值视图
    match_eq = re.search(r"warehouse_code\s*=\s*'((?:[^']|'')*)'", sql)
    if match_eq:
        return [match_eq.group(1).replace("''", "'")]
    if re.search(r"WHERE\s+0\b", sql):
        return []
    return None


_SHIP_DIM_SQL = """
SELECT s.warehouse_code AS warehouse_code,
       s.zone AS zone,
       COALESCE(NULLIF(TRIM(ov.route_override), ''),
                NULLIF(TRIM(wr.carrier_override), ''),
                CASE WHEN s.doc_type = '调拨出库' THEN '顺丰速运' ELSE m.route END) AS route,
       s.doc_type AS doc_type,
       s.status AS status,
       COUNT(*) AS line_cnt,
       COALESCE(SUM(s.qty), 0) AS qty_sum,
       COALESCE(SUM(s.amount), 0) AS amount_sum,
       SUM(CASE WHEN s.pick_time IS NOT NULL AND s.pick_time <> '' THEN 1 ELSE 0 END) AS picked_cnt,
       SUM(CASE WHEN (s.check_time IS NOT NULL AND s.check_time <> '')
                  OR (s.out_time IS NOT NULL AND s.out_time <> '') THEN 1 ELSE 0 END) AS checked_cnt,
       SUM(CASE WHEN s.out_time IS NOT NULL AND s.out_time <> '' THEN 1 ELSE 0 END) AS out_cnt,
       SUM(CASE WHEN (s.check_time IS NULL OR s.check_time = '')
                 AND (s.out_time IS NULL OR s.out_time = '') THEN 1 ELSE 0 END) AS unchecked_cnt,
       SUM(CASE WHEN s.pick_time IS NULL OR s.pick_time = '' THEN 1 ELSE 0 END) AS unpicked_cnt,
       SUM(CASE WHEN s.out_time IS NULL OR s.out_time = '' THEN 1 ELSE 0 END) AS pending_cnt,
       SUM(CASE WHEN s.erp_status = '回传ERP失败' THEN 1 ELSE 0 END) AS erp_fail_cnt,
       COALESCE(SUM(CASE WHEN s.erp_status = '回传ERP失败' THEN s.amount ELSE 0 END), 0) AS erp_fail_amount,
       SUM(CASE WHEN s.erp_status = '未回传ERP' THEN 1 ELSE 0 END) AS erp_missing_cnt,
       COALESCE(SUM(CASE WHEN s.erp_status = '未回传ERP' THEN s.amount ELSE 0 END), 0) AS erp_missing_amount
FROM main.ship_lines s
INNER JOIN main.wave_registry wr
        ON wr.wave_no = s.wave_no AND wr.biz_date = ? AND wr.deleted_at IS NULL
       AND wr.warehouse_code = s.warehouse_code
LEFT JOIN main.order_overrides ov
       ON ov.biz_date = ? AND ov.group_no = COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no)
      AND ov.warehouse_code = s.warehouse_code
LEFT JOIN main.dealer_lookup m ON m.key = s.dealer_full AND m.warehouse_code = s.warehouse_code
WHERE COALESCE(ov.include_flag, 1) = 1
GROUP BY s.warehouse_code, s.zone, route, s.doc_type, s.status
"""


def _run_refresh(conn, biz_date):
    now = db.now_str()
    conn.execute("DELETE FROM main.%s WHERE biz_date = ?" % TABLE, (biz_date,))
    conn.execute(
        "INSERT INTO main.%s(warehouse_code, biz_date, groups, lines, amount, picked, "
        "checked, out_lines, ship_groups) "
        "SELECT warehouse_code, ?, groups, lines, amount, picked, checked, out_lines, ship_groups "
        "FROM (%s)" % (TABLE, _DETAIL_SQL),
        (biz_date, biz_date, biz_date),
    )
    conn.execute("DELETE FROM main.agg_ship_daily_wh WHERE biz_date = ?", (biz_date,))
    conn.execute(
        "INSERT INTO main.agg_ship_daily_wh(warehouse_code, biz_date, zone, route, doc_type, status, "
        "line_cnt, qty_sum, amount_sum, picked_cnt, checked_cnt, out_cnt, unchecked_cnt, "
        "unpicked_cnt, pending_cnt, erp_fail_cnt, erp_fail_amount, erp_missing_cnt, erp_missing_amount) "
        "SELECT warehouse_code, ?, zone, route, doc_type, status, "
        "line_cnt, qty_sum, amount_sum, picked_cnt, checked_cnt, out_cnt, unchecked_cnt, "
        "unpicked_cnt, pending_cnt, erp_fail_cnt, erp_fail_amount, erp_missing_cnt, erp_missing_amount "
        "FROM (%s)" % _SHIP_DIM_SQL,
        (biz_date, biz_date, biz_date),
    )
    conn.execute(
        "INSERT INTO main.%s(table_name, biz_date, built_at) VALUES('ship_kpi', ?, ?) "
        "ON CONFLICT(table_name, biz_date) DO UPDATE SET built_at=excluded.built_at" % STATE_TABLE,
        (biz_date, now),
    )
    conn.execute("DELETE FROM main.%s WHERE biz_date = ?" % DIRTY_TABLE, (biz_date,))


def refresh_ship_kpi(conn, biz_date):
    """重算单个业务日的发运 KPI 汇总分区（幂等）。"""
    if getattr(conn, "in_transaction", False):
        _run_refresh(conn, biz_date)
    else:
        with db.transaction(conn):
            _run_refresh(conn, biz_date)


def _has_table(conn, name):
    try:
        return bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
        )
    except Exception:  # noqa: BLE001
        return False


def _ensure_ship(conn, biz_date):
    """确保发运日汇总（KPI + 维度）已刷新；表缺失/异常返回 False。"""
    if not biz_date:
        return False
    if not _has_table(conn, TABLE) or not _has_table(conn, STATE_TABLE):
        return False
    dirty = conn.execute(
        "SELECT 1 FROM %s WHERE biz_date = ? LIMIT 1" % DIRTY_TABLE, (biz_date,)
    ).fetchone() if _has_table(conn, DIRTY_TABLE) else None
    state = conn.execute(
        "SELECT 1 FROM %s WHERE table_name='ship_kpi' AND biz_date = ?" % STATE_TABLE,
        (biz_date,),
    ).fetchone()
    if dirty is not None or state is None:
        refresh_ship_kpi(conn, biz_date)
    return True


def ship_kpi(conn, biz_date):
    """读取发运日 KPI 汇总；表不存在/异常时返回 None（调用方回退明细）。"""
    if not biz_date:
        return None
    try:
        if not _ensure_ship(conn, biz_date):
            return None
        codes = _scope_warehouse_codes(conn)
        cols = ", ".join(_KPI_KEYS)
        if codes is None:
            rows = conn.execute(
                "SELECT %s FROM %s WHERE biz_date = ?" % (cols, TABLE), (biz_date,)
            ).fetchall()
        elif not codes:
            rows = []
        else:
            marks = ",".join("?" * len(codes))
            rows = conn.execute(
                "SELECT %s FROM %s WHERE biz_date = ? AND warehouse_code IN (%s)"
                % (cols, TABLE, marks),
                [biz_date] + list(codes),
            ).fetchall()
        result = {key: 0 for key in _KPI_KEYS}
        for row in rows:
            for key in _KPI_KEYS:
                result[key] += row[key] or 0
        result["amount"] = float(result["amount"] or 0)
        return result
    except Exception:  # noqa: BLE001 - 汇总链路异常必须回退明细，不能影响业务读数
        return None


# ======================================================================
# 发运行级维度汇总（agg_ship_daily_wh）：widgets lines 数据集快路径
# ======================================================================
SHIP_DIM = "agg_ship_daily_wh"
_SHIP_DIM_LABEL = {
    "route": "COALESCE(route, '未映射')",
    "zone": "COALESCE(zone, '未映射')",
    "doc_type": "COALESCE(doc_type, '未映射')",
    "status": "COALESCE(status, '未知')",
}
_SHIP_DIM_METRICS = {
    "rows": "COALESCE(SUM(line_cnt), 0)",
    "amount": "COALESCE(SUM(amount_sum), 0)",
    "qty": "COALESCE(SUM(qty_sum), 0)",
    "picked": "COALESCE(SUM(picked_cnt), 0)",
    "checked": "COALESCE(SUM(checked_cnt), 0)",
    "out": "COALESCE(SUM(out_cnt), 0)",
    "unchecked": "COALESCE(SUM(unchecked_cnt), 0)",
    "unpicked": "COALESCE(SUM(unpicked_cnt), 0)",
    "pending": "COALESCE(SUM(pending_cnt), 0)",
    "checked_rate": "CAST(COALESCE(SUM(checked_cnt), 0) AS REAL) / MAX(COALESCE(SUM(line_cnt), 0), 1)",
    "picked_rate": "CAST(COALESCE(SUM(picked_cnt), 0) AS REAL) / MAX(COALESCE(SUM(line_cnt), 0), 1)",
    "out_rate": "CAST(COALESCE(SUM(out_cnt), 0) AS REAL) / MAX(COALESCE(SUM(line_cnt), 0), 1)",
    "erp_failed_lines": "COALESCE(SUM(erp_fail_cnt), 0)",
    "erp_failed_amount": "COALESCE(SUM(erp_fail_amount), 0)",
    "erp_missing_lines": "COALESCE(SUM(erp_missing_cnt), 0)",
    "erp_missing_amount": "COALESCE(SUM(erp_missing_amount), 0)",
}
SHIP_DIM_FILTERS = set(_SHIP_DIM_LABEL)


def _ship_dim_where(conn, biz_date, filters, params):
    where = ["biz_date = ?"]
    params.append(biz_date)
    codes = _scope_warehouse_codes(conn)
    if codes is not None:
        if not codes:
            where.append("1=0")
        else:
            where.append("warehouse_code IN (%s)" % ",".join("?" * len(codes)))
            params.extend(codes)
    for key, value in (filters or {}).items():
        if key not in SHIP_DIM_FILTERS:
            return None
        if isinstance(value, (list, tuple, set)):
            values = [str(v) for v in value if v not in (None, "")]
        else:
            values = [str(value)] if value not in (None, "") else []
        if not values:
            continue
        where.append("%s IN (%s)" % (key, ",".join("?" * len(values))))
        params.extend(values)
    return " AND ".join(where)


def ship_line_query(conn, biz_date, dimension, filters, metrics, sort_by="label",
                    sort_dir="desc", limit=20):
    """为 widgets lines 数据集生成汇总表快路径 SQL；不支持时返回 None。"""
    if dimension not in _SHIP_DIM_LABEL:
        return None
    if not metrics or any(m not in _SHIP_DIM_METRICS for m in metrics):
        return None
    try:
        if not _ensure_ship(conn, biz_date) or not _has_table(conn, SHIP_DIM):
            return None
        params = []
        where = _ship_dim_where(conn, biz_date, filters, params)
        if where is None:
            return None
        label = _SHIP_DIM_LABEL[dimension]
        parts = [label + " AS label"]
        for m in metrics:
            parts.append("%s AS %s" % (_SHIP_DIM_METRICS[m], m))
        sql = "SELECT %s FROM main.%s WHERE %s GROUP BY label" % (
            ", ".join(parts), SHIP_DIM, where
        )
        order_col = "label" if sort_by == "label" else sort_by
        if order_col not in list(metrics) + ["label"]:
            order_col = "label"
        direction = "ASC" if str(sort_dir).lower() == "asc" else "DESC"
        sql += " ORDER BY %s %s LIMIT ?" % (order_col, direction)
        params.append(int(limit))
        return sql, params, list(metrics)
    except Exception:  # noqa: BLE001
        return None


def ship_line_total(conn, biz_date, metric, filters):
    """widgets lines 单值快路径：返回聚合值；不支持/异常返回 None。"""
    if metric not in _SHIP_DIM_METRICS:
        return None
    try:
        if not _ensure_ship(conn, biz_date) or not _has_table(conn, SHIP_DIM):
            return None
        params = []
        where = _ship_dim_where(conn, biz_date, filters, params)
        if where is None:
            return None
        row = conn.execute(
            "SELECT %s AS v FROM main.%s WHERE %s"
            % (_SHIP_DIM_METRICS[metric], SHIP_DIM, where),
            params,
        ).fetchone()
        return row["v"] if row is not None and row["v"] is not None else 0
    except Exception:  # noqa: BLE001
        return None


# ======================================================================
# 入库日/小时汇总（agg_inbound_daily_wh / agg_inbound_hourly_wh）
# ======================================================================
INBOUND_DAILY = "agg_inbound_daily_wh"
INBOUND_HOURLY = "agg_inbound_hourly_wh"
INBOUND_STATE = "agg_inbound_state"


def _inbound_price_sig(conn):
    """备件价格/主数据签名：价格或主数据变化后让入库汇总重新计算。"""
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(price), 0) AS s, "
            "COALESCE(MAX(updated_at), '') AS u FROM main.part_master"
        ).fetchone()
        return "%s:%.4f:%s" % (row[0] or 0, float(row[1] or 0.0), row[2] or "")
    except Exception:  # noqa: BLE001
        return ""


def _all_inbound_warehouses(conn):
    codes = set()
    try:
        codes.update(
            str(r[0]) for r in conn.execute("SELECT code FROM main.wh_warehouse").fetchall()
            if r[0]
        )
    except Exception:  # noqa: BLE001
        pass
    try:
        codes.update(
            str(r[0]) for r in conn.execute(
                "SELECT DISTINCT warehouse_code FROM main.inbound_lines "
                "WHERE warehouse_code IS NOT NULL AND warehouse_code <> ''"
            ).fetchall()
        )
    except Exception:  # noqa: BLE001
        pass
    return sorted(codes) or ["WMWHSE1"]


def _run_refresh_inbound(conn, biz_date):
    from backend.domain import inbound_data

    codes = _all_inbound_warehouses(conn)
    now = db.now_str()
    sig = _inbound_price_sig(conn)
    conn.execute("DELETE FROM main.%s WHERE biz_date = ?" % INBOUND_DAILY, (biz_date,))
    conn.execute("DELETE FROM main.%s WHERE biz_date = ?" % INBOUND_HOURLY, (biz_date,))

    recv_from, recv_params = inbound_data.canonical_from(
        codes, "l.recv_date = ?", [biz_date], table="main.inbound_lines", conn=conn
    )
    rows = conn.execute(
        "SELECT l.warehouse_code AS wh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(COALESCE(l.recv_no, '')) END) AS orders, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.supplier, '')) <> '' THEN TRIM(COALESCE(l.supplier, '')) END) AS suppliers, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.part_code, '')) <> '' THEN TRIM(COALESCE(l.part_code, '')) END) AS parts "
        "FROM %s LEFT JOIN main.part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.recv_date = ? GROUP BY l.warehouse_code" % recv_from,
        recv_params + [biz_date],
    ).fetchall()
    conn.executemany(
        "INSERT INTO main.%s(warehouse_code, biz_date, metric_kind, lines, qty, amount, "
        "orders, suppliers, parts) VALUES(?,?,'recv',?,?,?,?,?,?)" % INBOUND_DAILY,
        [
            (
                row["wh"], biz_date, int(row["lines"] or 0),
                round(float(row["qty"] or 0.0), 4), round(float(row["amount"] or 0.0), 4),
                int(row["orders"] or 0), int(row["suppliers"] or 0), int(row["parts"] or 0),
            )
            for row in rows
        ],
    )

    put_from, put_params = inbound_data.canonical_from(
        codes,
        "l.recv_date IN (SELECT DISTINCT recv_date FROM main.inbound_lines WHERE put_date = ?)",
        [biz_date],
        table="main.inbound_lines",
        conn=conn,
    )
    rows = conn.execute(
        "SELECT l.warehouse_code AS wh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(COALESCE(l.recv_no, '')) END) AS orders "
        "FROM %s LEFT JOIN main.part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.put_date = ? GROUP BY l.warehouse_code" % put_from,
        put_params + [biz_date],
    ).fetchall()
    conn.executemany(
        "INSERT INTO main.%s(warehouse_code, biz_date, metric_kind, lines, qty, amount, "
        "orders, suppliers, parts) VALUES(?,?,'put',?,?,?,?,0,0)" % INBOUND_DAILY,
        [
            (
                row["wh"], biz_date, int(row["lines"] or 0),
                round(float(row["qty"] or 0.0), 4), round(float(row["amount"] or 0.0), 4),
                int(row["orders"] or 0),
            )
            for row in rows
        ],
    )

    hourly = []
    recv_hour = conn.execute(
        "SELECT l.warehouse_code AS wh, substr(l.recv_time, 12, 2) AS hh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM %s LEFT JOIN main.part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.recv_date = ? AND length(l.recv_time) = 19 GROUP BY 1, 2" % recv_from,
        recv_params + [biz_date],
    ).fetchall()
    for row in recv_hour:
        hourly.append((
            row["wh"], biz_date, "recv", str(row["hh"] or ""), int(row["lines"] or 0),
            round(float(row["qty"] or 0.0), 4), round(float(row["amount"] or 0.0), 4),
        ))
    put_hour = conn.execute(
        "SELECT l.warehouse_code AS wh, substr(l.put_time, 12, 2) AS hh, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM %s LEFT JOIN main.part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.put_date = ? AND length(l.put_time) = 19 GROUP BY 1, 2" % put_from,
        put_params + [biz_date],
    ).fetchall()
    for row in put_hour:
        hourly.append((
            row["wh"], biz_date, "put", str(row["hh"] or ""), int(row["lines"] or 0),
            round(float(row["qty"] or 0.0), 4), round(float(row["amount"] or 0.0), 4),
        ))
    if hourly:
        conn.executemany(
            "INSERT INTO main.%s(warehouse_code, biz_date, metric_kind, hour, lines, qty, amount) "
            "VALUES(?,?,?,?,?,?,?)" % INBOUND_HOURLY,
            hourly,
        )
    conn.execute(
        "INSERT INTO main.%s(biz_date, price_sig, built_at) VALUES(?,?,?) "
        "ON CONFLICT(biz_date) DO UPDATE SET price_sig=excluded.price_sig, built_at=excluded.built_at"
        % INBOUND_STATE,
        (biz_date, sig, now),
    )
    conn.execute(
        "DELETE FROM main.%s WHERE table_name='inbound' AND biz_date = ?" % DIRTY_TABLE,
        (biz_date,),
    )


def refresh_inbound(conn, biz_date):
    if getattr(conn, "in_transaction", False):
        _run_refresh_inbound(conn, biz_date)
    else:
        with db.transaction(conn):
            _run_refresh_inbound(conn, biz_date)


def _ensure_inbound(conn, biz_date):
    if not _has_table(conn, INBOUND_DAILY) or not _has_table(conn, INBOUND_STATE):
        return False
    dirty = conn.execute(
        "SELECT 1 FROM %s WHERE table_name='inbound' AND biz_date = ? LIMIT 1" % DIRTY_TABLE,
        (biz_date,),
    ).fetchone() if _has_table(conn, DIRTY_TABLE) else None
    state = conn.execute(
        "SELECT price_sig FROM %s WHERE biz_date = ?" % INBOUND_STATE, (biz_date,)
    ).fetchone()
    sig = _inbound_price_sig(conn)
    if dirty is not None or state is None or str(state["price_sig"] or "") != sig:
        # 规范行物化表先独立事务重建，避免和日/小时汇总刷新挤在同一个写事务里
        try:
            from backend.domain import inbound_data
            inbound_data.ensure_canonical(conn)
        except Exception:  # noqa: BLE001 - 物化失败时 refresh 内部回退窗口 SQL
            pass
        refresh_inbound(conn, biz_date)
    return True


def inbound_daily(conn, codes, biz_date):
    """读取入库日汇总行；表缺失/异常返回 None（调用方回退明细查询）。"""
    if not biz_date:
        return None
    try:
        if not _ensure_inbound(conn, biz_date):
            return None
        codes = [str(c) for c in (codes or [])]
        if not codes:
            return []
        marks = ",".join("?" * len(codes))
        return conn.execute(
            "SELECT warehouse_code, metric_kind, lines, qty, amount, orders, suppliers, parts "
            "FROM main.%s WHERE biz_date = ? AND warehouse_code IN (%s)" % (INBOUND_DAILY, marks),
            [biz_date] + codes,
        ).fetchall()
    except Exception:  # noqa: BLE001
        return None


def inbound_hourly(conn, codes, biz_date):
    """读取入库小时汇总行；表缺失/异常返回 None。"""
    if not biz_date:
        return None
    try:
        if not _ensure_inbound(conn, biz_date):
            return None
        codes = [str(c) for c in (codes or [])]
        if not codes:
            return []
        marks = ",".join("?" * len(codes))
        return conn.execute(
            "SELECT warehouse_code, metric_kind, hour, lines, qty, amount "
            "FROM main.%s WHERE biz_date = ? AND warehouse_code IN (%s)"
            % (INBOUND_HOURLY, marks),
            [biz_date] + codes,
        ).fetchall()
    except Exception:  # noqa: BLE001
        return None


def reconcile_ship_kpi(conn, biz_date):
    """对账：返回汇总表与明细实时聚合的差异行列表（空列表表示 0 差异）。"""
    detail = {}
    for row in conn.execute(_DETAIL_SQL, (biz_date, biz_date)).fetchall():
        detail[row["warehouse_code"]] = {key: row[key] or 0 for key in _KPI_KEYS}
    agg = {}
    for row in conn.execute(
        "SELECT warehouse_code, %s FROM %s WHERE biz_date = ?" % (", ".join(_KPI_KEYS), TABLE),
        (biz_date,),
    ).fetchall():
        agg[row["warehouse_code"]] = {key: row[key] or 0 for key in _KPI_KEYS}
    diffs = []
    for code in sorted(set(detail) | set(agg)):
        left = detail.get(code) or {key: 0 for key in _KPI_KEYS}
        right = agg.get(code) or {key: 0 for key in _KPI_KEYS}
        if any(abs(float(left[key]) - float(right[key])) > 1e-6 for key in _KPI_KEYS):
            diffs.append({"warehouse_code": code, "detail": left, "agg": right})
    return diffs
