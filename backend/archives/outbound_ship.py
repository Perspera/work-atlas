# -*- coding: utf-8 -*-
"""出库流程页面直查统一账本 ship_lines 的适配层。

返回结构与 backend.archives.outbound_archive 对齐（39 个原表头、分页、
日期列区间筛选、导出），不改变出库归档前端交互。旧出库快照仍保留在
outbound_archive 中；由 API 层按“优先发运表、缺日期回退旧快照”选择来源。
"""
import re
from datetime import date, datetime

from backend.core import db

HEADERS = [
    "订单日期", "外部单号", "外部单号2", "外部行号", "客户编码", "是否免运费", "客户类型",
    "wms单号", "订单组号", "区", "wms单行号", "交货地", "状态", "订单生成日期", "备件编码",
    "备件名称", "订单类型", "订单数量", "波次号", "波次号生成时间", "拣货时间", "拣货数量",
    "拣货人", "复核时间", "复核人", "出库时间", "出库数量", "是否bo", "发运方式", "金额",
    "出库仓库编码", "出库仓库名称", "是否需要回传erp", "是否托管库例外", "组波人", "是否调整",
    "回传erp状态", "回传erp信息", "回传erp时间",
]

HEADER_COLUMNS = [
    ("订单日期", "order_date"), ("外部单号", "external_no"), ("外部单号2", "external_no2"),
    ("外部行号", "external_line_no"), ("客户编码", "customer_code"), ("是否免运费", "freight_free"),
    ("客户类型", "customer_type"), ("wms单号", "wms_no"), ("订单组号", "group_no"), ("区", "zone"),
    ("wms单行号", "line_no"), ("交货地", "dealer_full"), ("状态", "status"),
    ("订单生成日期", "order_created_date"), ("备件编码", "part_code"), ("备件名称", "part_name"),
    ("订单类型", "doc_type"), ("订单数量", "qty"), ("波次号", "wave_no"),
    ("波次号生成时间", "wave_time"), ("拣货时间", "pick_time"), ("拣货数量", "pick_qty"),
    ("拣货人", "pick_person"), ("复核时间", "check_time"), ("复核人", "check_person"),
    ("出库时间", "out_time"), ("出库数量", "out_qty"), ("是否bo", "is_bo"), ("发运方式", "mode"),
    ("金额", "amount"), ("出库仓库编码", "out_warehouse_code"), ("出库仓库名称", "warehouse"),
    ("是否需要回传erp", "erp_required"), ("是否托管库例外", "custody_exempt"), ("组波人", "wave_person"),
    ("是否调整", "is_adjust"), ("回传erp状态", "erp_status"), ("回传erp信息", "erp_message"),
    ("回传erp时间", "erp_time"),
]
COLUMN_BY_HEADER = dict(HEADER_COLUMNS)
NUMERIC_HEADERS = {"订单数量", "拣货数量", "出库数量", "金额"}
DATE_COLUMNS = [h for h in HEADERS if "日期" in h or "时间" in h]
NAME = "出库流程节点时间跟踪（发运表）"
PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


def has_data(conn):
    """发运表是否有任何数据；受请求级 TEMP VIEW 仓库范围约束。"""
    try:
        return conn.execute("SELECT 1 FROM ship_lines LIMIT 1").fetchone() is not None
    except Exception:
        return False


def latest_updated(conn):
    """最近一次写入发运账本的数据更新时间；无数据返回空串。

    DM 增量落账会给新增/更新的发运行写入 updated_at，因此这里读到的
    就是最近一次实际出库数据落账时间（受请求级 TEMP VIEW 仓库范围约束）。
    """
    try:
        row = conn.execute("SELECT MAX(updated_at) AS t FROM ship_lines").fetchone()
    except Exception:
        return ""
    return (row["t"] if row and row["t"] else "") or ""


def list_dates(conn):
    rows = conn.execute(
        "SELECT substr(COALESCE(order_date,''),1,10) AS biz_date, COUNT(*) AS rows, "
        "MAX(updated_at) AS archived_at FROM ship_lines "
        "WHERE COALESCE(order_date,'') <> '' GROUP BY substr(COALESCE(order_date,''),1,10) "
        "ORDER BY biz_date DESC"
    ).fetchall()
    return [
        {"biz_date": r["biz_date"], "rows": r["rows"], "archived_at": r["archived_at"] or "", "name": NAME}
        for r in rows
    ]


def _latest_date(conn):
    row = conn.execute(
        "SELECT substr(COALESCE(order_date,''),1,10) AS d FROM ship_lines "
        "WHERE COALESCE(order_date,'') <> '' ORDER BY d DESC LIMIT 1"
    ).fetchone()
    return row["d"] if row else None


def get_meta(conn, biz_date=None):
    """返回与旧 outbound_archive.get_meta 结构一致的表头元数据。"""
    day = (biz_date or "").strip() or _latest_date(conn)
    if not day:
        return None
    row = conn.execute(
        "SELECT COUNT(*) AS c, MAX(updated_at) AS updated FROM ship_lines "
        "WHERE substr(COALESCE(order_date,''),1,10)=?", (day,)
    ).fetchone()
    if not row or not row["c"]:
        return None
    return {
        "biz_date": day,
        "name": NAME,
        "path": "ship_lines",
        "sha256": "",
        "size": 0,
        "rows": row["c"],
        "stored_bytes": 0,
        "updated_at": row["updated"] or "",
        "sheets": [{"name": "发运表", "headers": list(HEADERS), "rows": row["c"]}],
        "sheet": "发运表",
        "headers": list(HEADERS),
        "date_columns": list(DATE_COLUMNS),
        "source": "ship",
    }


def _normalize_filters(raw):
    out = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        col = str(item.get("col") or "").strip()
        value = item.get("value")
        if col not in COLUMN_BY_HEADER or value is None or str(value) == "":
            continue
        out.append({"col": col, "op": "eq" if item.get("op") == "eq" else "contains", "value": str(value)})
    return out[:3]


def _where(filters=None, date_col="", date_from="", date_to="", biz_date=None):
    clauses, params = [], []
    day = (biz_date or "").strip()
    if day:
        clauses.append("substr(COALESCE(order_date,''),1,10)=?")
        params.append(day)
    date_col = (date_col or "").strip()
    if date_col in COLUMN_BY_HEADER and (date_from or date_to):
        col = COLUMN_BY_HEADER[date_col]
        if date_from:
            clauses.append("substr(COALESCE(CAST(%s AS TEXT),''),1,10) >= ?" % col)
            params.append(date_from)
        if date_to:
            clauses.append("substr(COALESCE(CAST(%s AS TEXT),''),1,10) <= ?" % col)
            params.append(date_to)
    for f in _normalize_filters(filters):
        col = COLUMN_BY_HEADER[f["col"]]
        if f["op"] == "eq":
            clauses.append("COALESCE(CAST(%s AS TEXT),'') = ?" % col)
        else:
            clauses.append("instr(COALESCE(CAST(%s AS TEXT),''), ?) > 0" % col)
        params.append(f["value"])
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _num(header, value):
    if header not in NUMERIC_HEADERS or value is None or value == "":
        return value
    try:
        number = float(value)
        if number.is_integer():
            return int(number)
        return number
    except (TypeError, ValueError):
        return value


def _rows(conn, filters, date_col, date_from, date_to, biz_date, limit=None, offset=0):
    where, params = _where(filters, date_col, date_from, date_to, biz_date)
    select = ", ".join(COLUMN_BY_HEADER[h] for h in HEADERS)
    sql = "SELECT %s FROM ship_lines%s ORDER BY order_date DESC, wms_no DESC, line_no ASC, id ASC" % (select, where)
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = list(params) + [limit, offset]
    out = []
    for row in conn.execute(sql, params).fetchall():
        values = []
        for i, header in enumerate(HEADERS):
            raw = row[i]
            if isinstance(raw, (datetime, date)):
                raw = raw.strftime("%Y-%m-%d %H:%M:%S") if isinstance(raw, datetime) else raw.strftime("%Y-%m-%d")
            values.append(_num(header, raw))
        out.append(values)
    return out


def query(conn, filters=None, date_col="", date_from="", date_to="", page=1, page_size=PAGE_SIZE, biz_date=None):
    meta = get_meta(conn, biz_date)
    if meta is None:
        return None
    filters = _normalize_filters(filters)
    where, params = _where(filters, date_col, date_from, date_to, meta["biz_date"])
    total = conn.execute("SELECT COUNT(*) AS c FROM ship_lines" + where, params).fetchone()["c"]
    page = max(1, int(page or 1))
    page_size = max(1, min(MAX_PAGE_SIZE, int(page_size or PAGE_SIZE)))
    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    page = min(page, pages)
    rows = _rows(conn, filters, date_col, date_from, date_to, meta["biz_date"],
                 limit=page_size, offset=(page - 1) * page_size)
    return {
        "meta": {k: meta[k] for k in ("biz_date", "name", "rows", "updated_at", "headers", "date_columns", "sheet", "sheets")},
        "filters": filters,
        "date_col": (date_col or "").strip(),
        "date_from": (date_from or "").strip(),
        "date_to": (date_to or "").strip(),
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "rows": rows,
        "source": "ship",
    }


def export_table(conn, filters=None, date_col="", date_from="", date_to="", biz_date=None):
    meta = get_meta(conn, biz_date)
    if meta is None:
        return None
    rows = _rows(conn, _normalize_filters(filters), date_col, date_from, date_to, meta["biz_date"])
    return list(HEADERS), rows
