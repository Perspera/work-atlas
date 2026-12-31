# -*- coding: utf-8 -*-
"""动力电池登记：候选订单组 + 备件编码确认状态。"""
import os
import math
import re
from datetime import date, datetime, timedelta

from backend import exporting
from backend.core import db
from backend.collect import ingest


def _has_parts(conn):
    row = conn.execute("SELECT COUNT(*) AS c FROM battery_parts").fetchone()
    return bool(row and row["c"])


def _battery_filter(has_parts):
    if has_parts:
        return "EXISTS (SELECT 1 FROM battery_parts bp WHERE bp.part_code = s.part_code)"
    # 未导入备件编码表时按名称兜底：动力电池总成 / 动力电池总成Ⅰ / 动力电池总成Ⅱ …
    # 早期用「= 动力电池总成」完全相等，带罗马数字后缀的总成（如 动力电池总成Ⅰ）
    # 会被漏掉，订单组就不出现在候选里。这里改成前缀匹配，并去掉全角空格。
    return "TRIM(REPLACE(COALESCE(s.part_name, ''), char(12288), '')) LIKE '动力电池总成%'"


def _has_column(conn, table, column):
    """旧库兼容：未跑迁移的连接可能还没有 warehouse_code 列。"""
    try:
        return any(r["name"] == column for r in conn.execute("PRAGMA table_info(%s)" % table))
    except Exception:
        return False


def _candidate_sql(conn, warehouse_code=None):
    has_parts = _has_parts(conn)
    ship_has_wh = _has_column(conn, "ship_lines", "warehouse_code")
    conf_has_wh = _has_column(conn, "battery_confirmations", "warehouse_code")
    wh_expr = "s.warehouse_code" if ship_has_wh else "'WMWHSE1'"
    where = [
        "TRIM(COALESCE(s.group_no, '')) <> ''",
        "COALESCE(s.part_code, '') <> ''",
        "COALESCE(s.order_date, '') <> ''",
        _battery_filter(has_parts),
    ]
    params = []
    if warehouse_code is not None:
        where.append("%s = ?" % wh_expr)
        params.append(warehouse_code)
    join_parts = "LEFT JOIN battery_parts bp_name ON bp_name.part_code = s.part_code" if has_parts else ""
    outer_parts = "LEFT JOIN battery_parts bp_name ON bp_name.part_code = c.part_code"
    base = """
WITH cand AS (
  SELECT s.order_date, s.group_no, s.part_code, %s AS warehouse_code,
         MAX(s.dealer_full) AS dealer_full,
         MAX(s.part_name) AS line_part_name,
         COUNT(*) AS lines,
         COALESCE(SUM(s.qty), 0) AS qty,
         COALESCE(SUM(s.amount), 0) AS amount,
         SUM(CASE WHEN s.pick_time IS NOT NULL AND s.pick_time <> '' THEN 1 ELSE 0 END) AS picked,
         SUM(CASE WHEN (s.check_time IS NOT NULL AND s.check_time <> '')
                    OR (s.out_time IS NOT NULL AND s.out_time <> '') THEN 1 ELSE 0 END) AS checked
  FROM ship_lines s
  %s
  WHERE %s
  GROUP BY s.order_date, s.group_no, s.part_code, %s
),
dealer_keys AS (
  SELECT c.dealer_full AS dealer_full, c.warehouse_code AS warehouse_code,
         MAX(dm.short_name) AS short_name
  FROM cand c
  LEFT JOIN dealer_map dm
         ON dm.full_name = c.dealer_full AND dm.warehouse_code = c.warehouse_code
  GROUP BY c.dealer_full, c.warehouse_code
),
dealer_matched AS (
  SELECT k.dealer_full AS dealer_full, k.warehouse_code AS warehouse_code,
         b.dealer_full AS map_dealer_full,
         ROW_NUMBER() OVER (
           PARTITION BY k.dealer_full, k.warehouse_code
           ORDER BY (b.dealer_full = k.dealer_full) DESC, b.dealer_full
         ) AS rn
  FROM dealer_keys k
  JOIN battery_dealer_map b
    ON b.warehouse_code = k.warehouse_code
   AND (b.dealer_full = k.dealer_full
    OR (k.short_name IS NOT NULL AND k.short_name <> '' AND b.dealer_short = k.short_name)
    OR (k.short_name IS NOT NULL AND k.short_name <> '' AND b.dealer_full = k.short_name))
),
dealer_pick AS (
  SELECT dealer_full, warehouse_code, map_dealer_full FROM dealer_matched WHERE rn = 1
)
SELECT c.*,
       COALESCE(bp_name.part_name, c.line_part_name, '-') AS part_name,
       COALESCE(d.dealer_short, dm.short_name, c.dealer_full) AS dealer_short,
       d.zone, d.doc_type, d.freight_free, d.region, d.carrier, d.dest_city, d.address,
       CASE WHEN d.dealer_full IS NULL OR TRIM(COALESCE(d.address, '')) = '' THEN 0 ELSE 1 END AS address_matched,
       CASE WHEN cf.group_no IS NULL THEN 0 ELSE 1 END AS confirmed,
       cf.reg_date, cf.confirmed_at
FROM cand c
%s
LEFT JOIN dealer_map dm
       ON dm.full_name = c.dealer_full AND dm.warehouse_code = c.warehouse_code
LEFT JOIN dealer_pick pk
       ON pk.dealer_full = c.dealer_full AND pk.warehouse_code = c.warehouse_code
LEFT JOIN battery_dealer_map d
       ON d.dealer_full = pk.map_dealer_full AND d.warehouse_code = c.warehouse_code
LEFT JOIN battery_confirmations cf
       ON cf.order_date = c.order_date AND cf.group_no = c.group_no
      AND cf.part_code = c.part_code AND %s
""" % (wh_expr, join_parts, " AND ".join(where), wh_expr, outer_parts,
       ("cf.warehouse_code = c.warehouse_code" if conf_has_wh
        else "c.warehouse_code = 'WMWHSE1'"))
    return has_parts, base, params


def rows(conn, date_from="", date_to="", q="", status="", page=1, page_size=50,
         with_amount=True, order_from="", order_to="", reg_from="", reg_to="",
         warehouse_code=None):
    page = max(1, int(page or 1))
    # page_size=None（或 <=0）表示不分页，导出用；界面请求仍按 1..5000 钳制
    unpaged, page_size = exporting.page_args(page_size, 5000)
    has_parts, base, base_params = _candidate_sql(conn, warehouse_code=warehouse_code)
    conds, params = [], list(base_params)
    # 兼容旧调用：不带 order_* 时，from/to 表示订单日期
    order_from = order_from or date_from
    order_to = order_to or date_to
    if order_from:
        conds.append("order_date >= ?")
        params.append(order_from)
    if order_to:
        conds.append("order_date <= ?")
        params.append(order_to)
    if reg_from:
        conds.append("reg_date >= ?")
        params.append(reg_from)
    if reg_to:
        conds.append("reg_date <= ?")
        params.append(reg_to)
    if q:
        like = "%" + str(q).strip() + "%"
        conds.append("(group_no LIKE ? OR dealer_full LIKE ? OR part_code LIKE ? OR part_name LIKE ?)")
        params.extend([like, like, like, like])
    if str(status) in ("confirmed", "pending"):
        conds.append("confirmed = ?")
        params.append(1 if str(status) == "confirmed" else 0)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    wrapped = "SELECT * FROM (%s) z%s" % (base, where)
    total = conn.execute("SELECT COUNT(*) AS c FROM (%s) t" % wrapped, params).fetchone()["c"]
    order = " ORDER BY order_date DESC, group_no, part_code"
    if unpaged:
        page = 1
        page_count = 1
        page_size = total or 1
        rows = conn.execute(wrapped + order, params).fetchall()
    else:
        page_count = max(1, (total + page_size - 1) // page_size)
        page = min(page, page_count)
        rows = conn.execute(
            wrapped + order + " LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        if not with_amount:
            item["amount"] = None
        item["qty"] = round(float(item.get("qty") or 0), 4)
        item["picked"] = int(item.get("picked") or 0)
        item["checked"] = int(item.get("checked") or 0)
        item["incomplete"] = bool(item["picked"] < int(item.get("lines") or 0) or
                                  item["checked"] < int(item.get("lines") or 0))
        item["dealer_short"] = item.get("dealer_short") or item.get("dealer_full") or ""
        if item.get("amount") is not None:
            item["amount"] = round(float(item.get("amount") or 0), 2)
        items.append(item)
    summary = {
        "lines": sum(int(x.get("lines") or 0) for x in items),
        "qty": round(sum(float(x.get("qty") or 0) for x in items), 4),
        "amount": round(sum(float(x.get("amount") or 0) for x in items), 2) if with_amount else None,
        "picked": sum(int(x.get("picked") or 0) for x in items),
        "checked": sum(int(x.get("checked") or 0) for x in items),
    }
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": page_count,
        "rows": items,
        "summary": summary,
        "parts_count": conn.execute("SELECT COUNT(*) AS c FROM battery_parts").fetchone()["c"],
        "has_parts": has_parts,
    }


def _key(item):
    return (str(item.get("order_date") or ""), str(item.get("group_no") or ""), str(item.get("part_code") or ""))


def _candidate_warehouses(conn, order_date, group_no, part_code):
    has_parts = _has_parts(conn)
    wh_expr = "s.warehouse_code" if _has_column(conn, "ship_lines", "warehouse_code") else "'WMWHSE1'"
    sql = ("SELECT DISTINCT " + wh_expr + " AS warehouse_code FROM ship_lines s "
           "WHERE s.order_date=? AND s.group_no=? AND s.part_code=? "
           "AND " + _battery_filter(has_parts))
    return [r["warehouse_code"] or "WMWHSE1"
            for r in conn.execute(sql, (order_date, group_no, part_code)).fetchall()]


def confirm(conn, items, user_id):
    confirmed = skipped = 0
    now = db.now_str()
    conf_has_wh = _has_column(conn, "battery_confirmations", "warehouse_code")
    for item in items or []:
        order_date, group_no, part_code = _key(item)
        if not order_date or not group_no or not part_code:
            skipped += 1
            continue
        wanted = str(item.get("warehouse_code") or "").strip()
        candidates = _candidate_warehouses(conn, order_date, group_no, part_code)
        if wanted:
            targets = [wanted] if wanted in candidates else []
        else:
            targets = candidates
        if not conf_has_wh:
            targets = [w for w in targets if w == "WMWHSE1"]
        if not targets:
            skipped += 1
            continue
        for wh in targets:
            if conf_has_wh:
                cur = conn.execute(
                    "INSERT INTO battery_confirmations(order_date, reg_date, group_no, part_code, "
                    "warehouse_code, confirmed_by, confirmed_at) VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(order_date, group_no, part_code, warehouse_code) DO UPDATE SET "
                    "reg_date=excluded.reg_date, confirmed_by=excluded.confirmed_by, confirmed_at=excluded.confirmed_at",
                    (order_date, db.today_str(), group_no, part_code, wh, user_id, now),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO battery_confirmations(order_date, reg_date, group_no, part_code, "
                    "confirmed_by, confirmed_at) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(order_date, group_no, part_code) DO UPDATE SET "
                    "reg_date=excluded.reg_date, confirmed_by=excluded.confirmed_by, confirmed_at=excluded.confirmed_at",
                    (order_date, db.today_str(), group_no, part_code, user_id, now),
                )
            if cur.rowcount and cur.rowcount > 0:
                confirmed += 1
    if confirmed:
        db.bump_version(conn)
    return {"confirmed": confirmed, "skipped": skipped}


def unconfirm(conn, items, warehouse_codes=None):
    """取消确认。warehouse_codes 为当前账号可见仓列表（None=旧调用不限，仅内部/测试用）。"""
    allowed = None
    if warehouse_codes is not None:
        allowed = {str(c).strip() for c in warehouse_codes if str(c or "").strip()}
    removed = 0
    conf_has_wh = _has_column(conn, "battery_confirmations", "warehouse_code")
    for item in items or []:
        order_date, group_no, part_code = _key(item)
        if not order_date or not group_no or not part_code:
            continue
        wanted = str(item.get("warehouse_code") or "").strip()
        if wanted and conf_has_wh:
            if allowed is not None and wanted not in allowed:
                continue
            cur = conn.execute(
                "DELETE FROM battery_confirmations WHERE order_date=? AND group_no=? "
                "AND part_code=? AND warehouse_code=?",
                (order_date, group_no, part_code, wanted),
            )
        else:
            if allowed is not None:
                if not allowed:
                    continue
                if conf_has_wh:
                    marks = ",".join("?" * len(allowed))
                    cur = conn.execute(
                        "DELETE FROM battery_confirmations WHERE order_date=? AND group_no=? "
                        "AND part_code=? AND warehouse_code IN (%s)" % marks,
                        [order_date, group_no, part_code] + sorted(allowed),
                    )
                else:
                    if "WMWHSE1" not in allowed:
                        continue
                    cur = conn.execute(
                        "DELETE FROM battery_confirmations WHERE order_date=? AND group_no=? "
                        "AND part_code=?",
                        (order_date, group_no, part_code),
                    )
            else:
                cur = conn.execute(
                    "DELETE FROM battery_confirmations WHERE order_date=? AND group_no=? "
                    "AND part_code=?",
                    (order_date, group_no, part_code),
                )
        removed += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    if removed:
        db.bump_version(conn)
    return {"removed": removed}


def save_dealer_map(conn, payload, warehouse_code="WMWHSE1"):
    full = str((payload or {}).get("dealer_full") or "").strip()
    if not full:
        raise ValueError("缺少经销商全称")
    warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
    now = db.now_str()
    values = {
        "dealer_short": str(payload.get("dealer_short") or "").strip(),
        "zone": str(payload.get("zone") or "").strip(),
        "doc_type": str(payload.get("doc_type") or "").strip(),
        "freight_free": str(payload.get("freight_free") or "").strip(),
        "region": str(payload.get("region") or "").strip(),
        "carrier": str(payload.get("carrier") or "").strip(),
        "dest_city": str(payload.get("dest_city") or "").strip(),
        "address": str(payload.get("address") or "").strip(),
    }
    conn.execute(
        "INSERT INTO battery_dealer_map(warehouse_code, dealer_full, dealer_short, zone, doc_type, "
        "freight_free, region, carrier, dest_city, address, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(warehouse_code, dealer_full) DO UPDATE SET "
        "dealer_short=COALESCE(NULLIF(excluded.dealer_short,''), battery_dealer_map.dealer_short), "
        "zone=COALESCE(NULLIF(excluded.zone,''), battery_dealer_map.zone), "
        "doc_type=COALESCE(NULLIF(excluded.doc_type,''), battery_dealer_map.doc_type), "
        "freight_free=COALESCE(NULLIF(excluded.freight_free,''), battery_dealer_map.freight_free), "
        "region=COALESCE(NULLIF(excluded.region,''), battery_dealer_map.region), "
        "carrier=COALESCE(NULLIF(excluded.carrier,''), battery_dealer_map.carrier), "
        "dest_city=COALESCE(NULLIF(excluded.dest_city,''), battery_dealer_map.dest_city), "
        "address=COALESCE(NULLIF(excluded.address,''), battery_dealer_map.address), "
        "updated_at=excluded.updated_at",
        (warehouse_code, full, values["dealer_short"], values["zone"], values["doc_type"],
         values["freight_free"], values["region"], values["carrier"], values["dest_city"],
         values["address"], now),
    )
    db.bump_version(conn)
    return {"dealer_full": full, "dealer_short": values["dealer_short"],
            "address": values["address"], "warehouse_code": warehouse_code}


def dealer_lookup(conn, q="", limit=100):
    where, params = "", []
    if q:
        like = "%" + str(q).strip() + "%"
        where = "WHERE dealer_full LIKE ? OR address LIKE ?"
        params = [like, like]
    rows = conn.execute(
        "SELECT * FROM battery_dealer_map " + where + " ORDER BY dealer_full LIMIT ?",
        params + [max(1, min(500, int(limit or 100)))],
    ).fetchall()
    return [dict(r) for r in rows]


def parts_status(conn):
    count = conn.execute("SELECT COUNT(*) AS c FROM battery_parts").fetchone()["c"]
    sample = [dict(r) for r in conn.execute(
        "SELECT part_code, part_name FROM battery_parts ORDER BY part_code LIMIT 20"
    ).fetchall()]
    return {"count": count, "samples": sample}


def import_parts(conn, path):
    """导入备件编码表（xlsx/xlsm/csv）。返回写入/更新数量。"""
    sheets = ingest.read_any(path)
    inserted = 0
    now = db.now_str()
    for _sheet, rows_data in sheets:
        if not rows_data:
            continue
        hdr, mapping, _hits = ingest.find_header(rows_data, {
            "part_code": ["备件编码", "配件编码", "配件偏码", "配件编号"],
            "part_name": ["备件名称", "配件名称"],
        })
        if hdr is None or "part_code" not in mapping:
            continue
        code_idx = mapping.get("part_code")
        name_idx = mapping.get("part_name")
        for row in rows_data[hdr + 1:]:
            code = str(row[code_idx]).strip() if code_idx < len(row) and row[code_idx] is not None else ""
            if not code:
                continue
            name = str(row[name_idx]).strip() if name_idx is not None and name_idx < len(row) and row[name_idx] is not None else ""
            conn.execute(
                "INSERT INTO battery_parts(part_code, part_name, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(part_code) DO UPDATE SET part_name=excluded.part_name, updated_at=excluded.updated_at",
                (code, name, now),
            )
            inserted += 1
    if inserted:
        db.bump_version(conn)
    return inserted


HISTORY_HEADERS = {
    "order_no": ["单号", "订单组号", "订单号"],
    "part_code": ["配件偏码", "配件编码", "备件编码", "备件代码", "配件代码"],
    "reg_date": ["登记日期", "日期"],
    "year_label": ["年份"],
    "dealer_full": ["经销商", "经销商全称"],
    "part_name": ["配件名称", "备件名称"],
    "lines": ["行数", "数量"],
    "amount": ["金额"],
    "zone": ["库区", "库位"],
    "doc_type": ["单据类型"],
    "freight_free": ["是否免运费", "免运费"],
    "region": ["区域"],
    "carrier": ["承运商", "承运单位"],
    "dest_city": ["送达城市", "城市"],
    "address": ["地址", "收货地址"],
}

HISTORY_UPSERT = (
    "INSERT INTO battery_sales_history(warehouse_code, order_no, part_code, reg_date, year_label, "
    "dealer_full, part_name, lines, amount, zone, doc_type, freight_free, region, carrier, dest_city, "
    "address, source_file, imported_at) "
    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(warehouse_code, order_no, part_code) DO UPDATE SET "
    "reg_date=excluded.reg_date, year_label=excluded.year_label, dealer_full=excluded.dealer_full, "
    "part_name=excluded.part_name, lines=excluded.lines, amount=excluded.amount, zone=excluded.zone, "
    "doc_type=excluded.doc_type, freight_free=excluded.freight_free, region=excluded.region, "
    "carrier=excluded.carrier, dest_city=excluded.dest_city, address=excluded.address, "
    "source_file=excluded.source_file, imported_at=excluded.imported_at"
)


def _text(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value)
    return text.strip()


def _num(value, default=0.0):
    text = _text(value).replace(",", "")
    if not text:
        return float(default)
    try:
        return float(text)
    except ValueError:
        return float(default)


def _year_start(year_label):
    match = re.search(r"(\d{4})", _text(year_label))
    if match:
        try:
            return date(int(match.group(1)), 1, 1).isoformat()
        except ValueError:
            return ""
    return ""


def _norm_reg_date(value, year_label=""):
    """登记日期归一为 YYYY-MM-DD：datetime/date、Excel 序列号、2024/6/18、2024年6月18日。"""
    if value is None or value == "":
        return _year_start(year_label)
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _text(value)
    if not text:
        return _year_start(year_label)
    if re.fullmatch(r"\d{5}(\.0+)?", text):  # Excel 日期序列号（约 1954–2173 年）
        try:
            return (date(1899, 12, 30) + timedelta(days=int(float(text)))).isoformat()
        except (ValueError, OverflowError):
            pass
    match = re.match(r"^(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
        except ValueError:
            pass
    match = re.match(r"^(\d{4})[-/.](\d{1,2})$", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), 1).isoformat()
        except ValueError:
            pass
    return _year_start(year_label)


def import_history(conn, path, source_name="", warehouse_code="WMWHSE1"):
    """导入历史动力电池登记表（xlsx/xlsm/csv），按仓库+「单号+编码」upsert。"""
    sheets = ingest.read_any(path)
    now = db.now_str()
    warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
    existing = {(row["order_no"], row["part_code"])
                for row in conn.execute(
                    "SELECT order_no, part_code FROM battery_sales_history WHERE warehouse_code=?",
                    (warehouse_code,),
                )}
    inserted = updated = skipped = 0
    months = set()
    matched = False
    for _sheet, rows_data in sheets:
        if not rows_data:
            continue
        hdr, mapping, _hits = ingest.find_header(rows_data, HISTORY_HEADERS)
        if hdr is None or "order_no" not in mapping or "part_code" not in mapping:
            continue
        matched = True

        def cell(row, key):
            idx = mapping.get(key)
            if idx is None or idx >= len(row):
                return ""
            return row[idx]

        for row in rows_data[hdr + 1:]:
            order_no = _text(cell(row, "order_no"))
            part_code = _text(cell(row, "part_code"))
            if not order_no or not part_code:
                skipped += 1
                continue
            reg_date = _norm_reg_date(cell(row, "reg_date"), cell(row, "year_label"))
            conn.execute(HISTORY_UPSERT, (
                warehouse_code, order_no, part_code, reg_date or None, _text(cell(row, "year_label")),
                _text(cell(row, "dealer_full")), _text(cell(row, "part_name")),
                int(round(_num(cell(row, "lines"), 0))), _num(cell(row, "amount"), 0),
                _text(cell(row, "zone")), _text(cell(row, "doc_type")),
                _text(cell(row, "freight_free")), _text(cell(row, "region")),
                _text(cell(row, "carrier")), _text(cell(row, "dest_city")),
                _text(cell(row, "address")), str(source_name or ""), now,
            ))
            if (order_no, part_code) in existing:
                updated += 1
            else:
                inserted += 1
                existing.add((order_no, part_code))
            if reg_date:
                months.add(reg_date[:7])
    if not matched:
        raise ValueError("没有找到表头：需要包含「单号」和「配件偏码/配件编码」等列")
    if inserted or updated:
        db.bump_version(conn)
    return {
        "total": inserted + updated,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "min_month": min(months) if months else "",
        "max_month": max(months) if months else "",
    }


def history_status(conn):
    row = conn.execute(
        "SELECT COUNT(*) AS rows, COUNT(DISTINCT part_code) AS codes, "
        "MIN(substr(reg_date, 1, 7)) AS min_month, MAX(substr(reg_date, 1, 7)) AS max_month, "
        "MAX(imported_at) AS imported_at FROM battery_sales_history"
    ).fetchone()
    return dict(row)


def _live_battery_status(conn):
    bf = _battery_filter(_has_parts(conn))
    row = conn.execute(
        "SELECT COUNT(*) AS rows, COUNT(DISTINCT s.part_code) AS codes, "
        "MIN(substr(s.order_date, 1, 7)) AS min_month, MAX(substr(s.order_date, 1, 7)) AS max_month "
        "FROM ship_lines s WHERE s.order_date <> '' AND s.part_code <> '' AND " + bf
    ).fetchone()
    return dict(row)


def _month_range(start, end):
    """YYYY-MM 闭区间展开；参数不合法返回 []。"""
    try:
        cur = date(int(start[:4]), int(start[5:7]), 1)
        last = date(int(end[:4]), int(end[5:7]), 1)
    except (TypeError, ValueError):
        return []
    months = []
    while cur <= last:
        months.append(cur.strftime("%Y-%m"))
        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)
    return months


def _month_coverage(month, today=None):
    """月份覆盖率：当前月按已过去天数折算，其余整月记 1。"""
    today = today or date.today()
    try:
        first = date(int(month[:4]), int(month[5:7]), 1)
    except (TypeError, ValueError):
        return 1.0
    if (first.year, first.month) == (today.year, today.month):
        last_day = date(today.year + (1 if today.month == 12 else 0),
                        1 if today.month == 12 else today.month + 1, 1)
        days = (last_day - first).days
        return (today.day / float(days)) if days else 1.0
    return 1.0


SERIES_MONTHS = 12
FORECAST_STEPS = 3
FORECAST_MIN_MONTHS = 3
FORECAST_MIN_SAMPLES = 4
FORECAST_METHODS = (
    ("weighted_linear", "加权线性趋势"),
    ("linear", "线性趋势"),
    ("ma3", "近 3 月均值"),
    ("seasonal", "同比（去年同月）"),
    ("last", "上一月延续"),
)
FORECAST_LABELS = dict(FORECAST_METHODS)


def _shift_month(month, delta):
    """YYYY-MM 加减月份，非法输入返回空串。"""
    try:
        year, mon = int(month[:4]), int(month[5:7])
    except (TypeError, ValueError):
        return ""
    total = year * 12 + (mon - 1) + int(delta)
    return "%04d-%02d" % (total // 12, total % 12 + 1)


def _month_index(month):
    try:
        return int(month[:4]) * 12 + int(month[5:7]) - 1
    except (TypeError, ValueError):
        return None


def _series_window(today=None):
    """截至 today 所在月的 12 个月（旧→新），作为折线图窗口。"""
    today = today or date.today()
    end = "%04d-%02d" % (today.year, today.month)
    return [_shift_month(end, -offset) for offset in range(SERIES_MONTHS - 1, -1, -1)]


def _round_int(value):
    """四舍五入成非负整数（预测值只显示整数）。"""
    if value is None:
        return None
    return max(0, int(math.floor(float(value) + 0.5)))


def _round1(value):
    return None if value is None else round(float(value), 1)


def _dense_history(history, current):
    """把稀疏的 (月份, 数量) 补成首个有数据月到当前月的连续序列。"""
    rows = sorted((str(month), float(qty or 0))
                  for month, qty in (history or []) if month)
    if not rows:
        return []
    lookup = dict(rows)
    return [(month, lookup.get(month, 0.0)) for month in _month_range(rows[0][0], current)]


def _predict_method(key, dense, target):
    """用 target 之前的完整月预测 target 月；样本不足或不可用返回 None。"""
    available = [(month, qty) for month, qty in dense if month < target]
    if not available:
        return None
    if key in ("weighted_linear", "linear"):
        if len(available) < FORECAST_MIN_MONTHS:
            return None
        xs = [_month_index(month) for month, _ in available]
        if any(x is None for x in xs):
            return None
        ys = [qty for _, qty in available]
        weights = [(index + 1) if key == "weighted_linear" else 1
                   for index in range(len(available))]
        total = float(sum(weights))
        mean_x = sum(w * x for w, x in zip(weights, xs)) / total
        mean_y = sum(w * y for w, y in zip(weights, ys)) / total
        variance = sum(w * (x - mean_x) ** 2 for w, x in zip(weights, xs))
        covariance = sum(w * (x - mean_x) * (y - mean_y)
                         for w, x, y in zip(weights, xs, ys))
        slope = (covariance / variance) if variance else 0.0
        target_x = _month_index(target)
        if target_x is None:
            return None
        return mean_y - slope * mean_x + slope * target_x
    if key == "ma3":
        if len(available) < 3:
            return None
        return sum(qty for _, qty in available[-3:]) / 3.0
    if key == "seasonal":
        wanted = _shift_month(target, -12)
        for month, qty in available:
            if month == wanted:
                return qty
        return None
    if key == "last":
        return available[-1][1]
    return None


def forecast_sales(history, today=None):
    """按近一年 walk-forward 回测自动选方法的未来 3 个月预测（整数）。

    history 是该编码全部月份的 (YYYY-MM, 数量)，稀疏也可以；
    回测只在窗口内非当前月上算 MAE，样本不足 4 个月时回退加权线性趋势。
    """
    today = today or date.today()
    current = "%04d-%02d" % (today.year, today.month)
    empty = {
        "months": [], "values": [], "method": "", "method_key": "",
        "fallback": False, "points": 0, "backtest": [], "current": None,
        "accuracy": {"mae": None, "samples": 0}, "candidates": [],
    }
    dense = _dense_history(history, current)
    if not dense:
        return empty
    actual = dict(dense)
    # 当月数据不完整（只到数据日），预测与回测都只用当月之前的完整月份
    complete = [(month, value) for month, value in dense if month < current]
    window = _series_window(today)
    stats = {}
    for key, _label in FORECAST_METHODS:
        predictions, errors = {}, []
        for month in window:
            if month >= current:
                continue
            value = _predict_method(key, complete, month)
            if value is None:
                continue
            predictions[month] = value
            errors.append(abs(value - actual.get(month, 0.0)))
        mae = (sum(errors) / len(errors)) if errors else None
        stats[key] = (len(errors), mae, predictions)
    chosen, fallback = None, False
    for key, _label in FORECAST_METHODS:
        samples, mae, _predictions = stats[key]
        if samples < FORECAST_MIN_SAMPLES:
            continue
        if chosen is None or mae < stats[chosen][1]:
            chosen = key
    if chosen is None:
        chosen, fallback = "weighted_linear", True
    future_months = [_shift_month(current, step) for step in range(1, FORECAST_STEPS + 1)]
    raw = [_predict_method(chosen, complete, month) for month in future_months]
    used = chosen
    if any(value is None for value in raw):
        fallback = True
        for candidate in ("weighted_linear", "linear", "ma3", "last"):
            values = [_predict_method(candidate, complete, month) for month in future_months]
            if all(value is not None for value in values):
                used, raw = candidate, values
                break
    samples, mae, predictions = stats[used]
    if any(value is None for value in raw):
        candidates = [{"key": key, "label": label, "mae": _round1(stats[key][1]),
                       "samples": stats[key][0]} for key, label in FORECAST_METHODS]
        return {**empty, "current": None, "fallback": True, "method_key": used,
                "points": samples,
                "accuracy": {"mae": _round1(mae), "samples": samples},
                "candidates": candidates}
    current_value = _predict_method(used, complete, current)
    backtest = []
    for month in window:
        if month >= current or month not in predictions:
            backtest.append(None)
        else:
            backtest.append(_round_int(predictions[month]))
    candidates = [{"key": key, "label": label, "mae": _round1(stats[key][1]),
                   "samples": stats[key][0]} for key, label in FORECAST_METHODS]
    return {
        "months": future_months,
        "values": [_round_int(value) for value in raw],
        "method": FORECAST_LABELS[used],
        "method_key": used,
        "fallback": fallback,
        "points": samples,
        "backtest": backtest,
        "current": ({"month": current, "value": _round_int(current_value)}
                    if current_value is not None else None),
        "accuracy": {"mae": _round1(mae), "samples": samples},
        "candidates": candidates,
    }


def weighted_monthly_average(months, counts, today=None):
    """近 6 个月加权月均：当月按覆盖天数折算成整月等效，权重从旧到新 1..k。"""
    tail = list(months)[-6:]
    if not tail:
        return {"avg": 0.0, "months_used": [], "weight_total": 0}
    numer = 0.0
    for index, month in enumerate(tail):
        coverage = _month_coverage(month, today)
        if coverage <= 0:
            continue
        numer += (index + 1) * (float(counts.get(month) or 0) / coverage)
    weight_total = sum(range(1, len(tail) + 1))
    return {
        "avg": round(numer / weight_total, 4) if weight_total else 0.0,
        "months_used": tail,
        "weight_total": weight_total,
    }


MONTHLY_SQL = """
WITH live AS (
  SELECT s.part_code AS part_code, substr(s.order_date, 1, 7) AS month,
         SUM(COALESCE(s.qty, 0)) AS qty, MAX(s.part_name) AS part_name
  FROM ship_lines s
  WHERE s.order_date <> '' AND s.part_code <> '' AND {bf}
  GROUP BY s.part_code, month
),
hist AS (
  SELECT h.part_code AS part_code, substr(h.reg_date, 1, 7) AS month,
         SUM(COALESCE(h.lines, 0)) AS qty, MAX(h.part_name) AS part_name
  FROM battery_sales_history h
  WHERE h.reg_date IS NOT NULL AND h.reg_date <> '' AND h.part_code <> ''
    {hist_guard}
    AND NOT EXISTS (
      SELECT 1 FROM ship_lines s
      WHERE s.group_no = h.order_no AND s.part_code = h.part_code
        AND s.warehouse_code = h.warehouse_code
        AND s.order_date <> '' AND {bf}
    )
  GROUP BY h.part_code, month
),
agg AS (
  SELECT part_code, month, SUM(qty) AS qty, MAX(part_name) AS part_name
  FROM (SELECT part_code, month, qty, part_name FROM live
        UNION ALL
        SELECT part_code, month, qty, part_name FROM hist) u
  GROUP BY part_code, month
)
SELECT a.part_code AS part_code, a.month AS month, a.qty AS qty,
       COALESCE(bp.part_name, a.part_name, '') AS part_name
FROM agg a
LEFT JOIN battery_parts bp ON bp.part_code = a.part_code
{where_sql}
ORDER BY a.part_code, a.month
"""


def monthly_table(conn, month_from="", month_to="", q="", today=None, include_history=True):
    """编码×月份销售数量透视表：实时 ship_lines 优先，历史表同「单号+编码」不重复计。"""
    bf = _battery_filter(_has_parts(conn))
    where, params = [], []
    if month_from:
        where.append("a.month >= ?")
        params.append(month_from)
    if month_to:
        where.append("a.month <= ?")
        params.append(month_to)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    sql = MONTHLY_SQL.format(
        bf=bf, where_sql=where_sql, hist_guard=("" if include_history else "AND 0=1")
    )
    counts, names = {}, {}
    for row in conn.execute(sql, params):
        code = row["part_code"]
        month = row["month"] or ""
        if not month:
            continue
        counts.setdefault(code, {})
        counts[code][month] = counts[code].get(month, 0.0) + float(row["qty"] or 0)
        if row["part_name"] and not names.get(code):
            names[code] = row["part_name"]
    months = sorted({m for per in counts.values() for m in per})
    if month_from and month_to:
        filled = _month_range(month_from, month_to)
        if filled:
            months = filled
    part_names = {r["part_code"]: r["part_name"]
                  for r in conn.execute("SELECT part_code, part_name FROM battery_parts")}
    needle = str(q or "").strip().lower()
    items = []
    for code, per in counts.items():
        name = part_names.get(code) or names.get(code) or ""
        if needle and needle not in code.lower() and needle not in name.lower():
            continue
        counts_row = {month: round(per.get(month, 0.0), 4) for month in months}
        items.append({
            "part_code": code,
            "part_name": name,
            "counts": counts_row,
            "total": round(sum(counts_row.values()), 4),
            "avg": weighted_monthly_average(months, counts_row, today)["avg"],
        })
    items.sort(key=lambda item: (-item["total"], item["part_code"]))
    month_totals = {month: round(sum(item["counts"].get(month, 0.0) for item in items), 4)
                    for month in months}
    avg_stats = weighted_monthly_average(months, month_totals, today)
    return {
        "months": months,
        "rows": items,
        "month_totals": month_totals,
        "grand_total": round(sum(month_totals.values()), 4),
        "avg_total": avg_stats["avg"],
        "avg_months": avg_stats["months_used"],
        "history": history_status(conn) if include_history else {
            "rows": 0, "codes": 0, "min_month": "", "max_month": "", "imported_at": "",
        },
        "live": _live_battery_status(conn),
    }


def monthly_series(conn, part_code, today=None, include_history=True):
    """单个编码近 12 个月月销量、加权月均与未来 3 个月预测。"""
    code = str(part_code or "").strip()
    today = today or date.today()
    months = _series_window(today)
    base = {
        "part_code": code,
        "part_name": "",
        "months": months,
        "values": [0.0 for _ in months],
        "total": 0.0,
        "avg": 0.0,
        "avg_months": [],
        "peak_month": "",
        "peak_qty": 0.0,
        "forecast": {"months": [], "values": [], "method": "", "method_key": "",
                     "fallback": False, "points": 0, "backtest": [], "current": None,
                     "accuracy": {"mae": None, "samples": 0}, "candidates": []},
    }
    if not code:
        return base
    bf = _battery_filter(_has_parts(conn))
    sql = MONTHLY_SQL.format(
        bf=bf, where_sql=" WHERE a.part_code = ?",
        hist_guard=("" if include_history else "AND 0=1"),
    )
    counts, name = {}, ""
    for row in conn.execute(sql, [code]):
        month = row["month"] or ""
        if not month:
            continue
        counts[month] = counts.get(month, 0.0) + float(row["qty"] or 0)
        if row["part_name"] and not name:
            name = row["part_name"]
    values = [round(counts.get(month, 0.0), 4) for month in months]
    total = round(sum(values), 4)
    stats = weighted_monthly_average(months, dict(zip(months, values)), today)
    peak_month, peak_qty = "", 0.0
    if values and max(values) > 0:
        peak_index = values.index(max(values))
        peak_month, peak_qty = months[peak_index], values[peak_index]
    return {
        "part_code": code,
        "part_name": name,
        "months": months,
        "values": values,
        "total": total,
        "avg": stats["avg"],
        "avg_months": stats["months_used"],
        "peak_month": peak_month,
        "peak_qty": peak_qty,
        "forecast": forecast_sales(sorted(counts.items()), today),
    }


def export_monthly(conn, month_from="", month_to="", q="", include_history=True):
    data = monthly_table(conn, month_from, month_to, q, include_history=include_history)
    header = ["编码", "名称"] + data["months"] + ["月均（加权）", "合计"]
    rows = []
    for item in data["rows"]:
        row = [item["part_code"], item["part_name"]]
        row.extend(item["counts"].get(month, 0) for month in data["months"])
        row.append(item["avg"])
        row.append(item["total"])
        rows.append(row)
    total_row = ["合计", ""]
    total_row.extend(data["month_totals"].get(month, 0) for month in data["months"])
    total_row.append(data["avg_total"])
    total_row.append(data["grand_total"])
    rows.append(total_row)
    return header, rows


BATTERY_EXPORT_HEADERS = [
    "登记日期", "订单组号", "经销商", "备件编码", "备件名称", "行数", "数量", "金额",
    "拣货行数", "复核行数", "库区", "单据类型", "是否免运费", "区域", "承运商", "送达城市", "地址", "状态",
]


def export_table(conn, order_from="", order_to="", q="", status="", with_amount=True,
                 reg_from="", reg_to=""):
    """动力电池登记明细（不分页，导出用）：返回 (表头, 行数据)。"""
    data = rows(conn, q=q, status=status, page=1, page_size=None,
                with_amount=with_amount, order_from=order_from, order_to=order_to,
                reg_from=reg_from, reg_to=reg_to)
    items = []
    for item in data["rows"]:
        items.append([
            item.get("order_date"), item.get("group_no"),
            item.get("dealer_short") or item.get("dealer_full"),
            item.get("part_code"), item.get("part_name"), item.get("lines"),
            item.get("qty"), item.get("amount"), item.get("picked"), item.get("checked"),
            item.get("zone"), item.get("doc_type"), item.get("freight_free"),
            item.get("region"), item.get("carrier"), item.get("dest_city"),
            item.get("address"), "已登记" if item.get("confirmed") else "待登记",
        ])
    return BATTERY_EXPORT_HEADERS, items


def export_csv(conn, date_from="", date_to="", q="", status="", with_amount=True):
    """CSV 文本（仅作超出 XLSX 行数上限时的回退）。"""
    headers, items = export_table(conn, date_from, date_to, q, status, with_amount)
    return exporting.csv_bytes([headers] + items)
