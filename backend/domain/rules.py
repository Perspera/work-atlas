# -*- coding: utf-8 -*-
"""业务口径：单量、作业进度、运输单、预警、趋势。

所有查询都在服务端完成，并统一注入「数据范围」过滤；金额是否可看由调用方
传入 with_amount 控制（无权限时整段不返回，而不是前端隐藏）。
"""
import json
import threading
from datetime import date, datetime, timedelta

from backend.core import cache
from backend.core import db

# 人效聚合结果缓存：键里带 db.get_version，数据一变就换键（见 backend/core/cache.py）。
_LABOR_STATS_CACHE = cache.TtlCache(ttl=300.0, maxsize=256)
_PREV_DATE_CACHE = cache.TtlCache(ttl=300.0, maxsize=128)
_LABOR_SUMMARY_CACHE = cache.TtlCache(ttl=300.0, maxsize=128)
# 区间「天 × 人 × 工种」原始记录缓存：周/月/季度汇总常共用同一区间，跨周期复用。
_LABOR_RECORDS_CACHE = cache.TtlCache(ttl=300.0, maxsize=8)


def conn_scope_key(conn):
    """当前请求连接上的仓库范围指纹（从 TEMP VIEW 解析，供进程内缓存隔离用）。"""
    try:
        from backend.domain import rollup

        codes = rollup._scope_warehouse_codes(conn)
    except Exception:  # noqa: BLE001 - 无法判断时按全局/账号隔离保守处理
        return "unknown"
    if codes is None:
        return "all"
    if not codes:
        return "none"
    return "codes:" + ",".join(sorted(codes))

BASE_LINES = """
SELECT s.id AS line_id,
       s.order_date, s.wave_no,
       -- 订单组号缺失的行（导出没填）按 wms 单号单独成组，避免几百行被并成一个空组
       COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no) AS group_no,
       s.group_no AS group_no_raw,
       s.wms_no, s.line_no,
       s.dealer_full,
       COALESCE(ov.dealer_override, m.short_name, s.dealer_full) AS dealer_short,
       COALESCE(ov.region_override,
                CASE WHEN s.doc_type = '调拨出库' THEN '省外调拨' ELSE m.region END) AS region,
       -- 空串在 COALESCE 里不是 NULL，会把经销商映射顶掉（承运商列显示未映射），统一按空值处理
       COALESCE(NULLIF(TRIM(ov.route_override), ''),
                NULLIF(TRIM(wr.carrier_override), ''),
                CASE WHEN s.doc_type = '调拨出库' THEN '顺丰速运' ELSE m.route END) AS route,
       COALESCE(NULLIF(TRIM(ov.assign_override), ''),
                NULLIF(TRIM(wr.carrier_override), ''), t.carrier) AS assignee,
       COALESCE(ov.include_flag, 1) AS include_flag,
       ov.note AS group_note,
       ov.dealer_override AS dealer_override,
       ov.lines_override AS lines_override,
       ov.amount_override AS amount_override,
       s.zone, s.doc_type, s.freight_free, s.part_code, s.part_name,
       s.qty, s.amount, s.status,
       s.wave_time, s.pick_time, s.check_time, s.out_time, s.pick_qty, s.out_qty,
       s.pick_person, s.check_person, s.wave_person, s.warehouse, s.warehouse_code,
       s.erp_required, s.erp_status, s.erp_message, s.erp_time,
       t.status AS tms_status, t.carrier AS tms_carrier,
       wr.note AS wave_note, wr.id AS wave_reg_id
FROM ship_lines s
LEFT JOIN dealer_lookup m ON m.key = s.dealer_full AND m.warehouse_code = s.warehouse_code
LEFT JOIN wave_registry wr
       ON wr.wave_no = s.wave_no AND wr.biz_date = ? AND wr.deleted_at IS NULL
      AND wr.warehouse_code = s.warehouse_code
LEFT JOIN order_overrides ov
       ON ov.biz_date = ? AND ov.group_no = COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no)
      AND ov.warehouse_code = s.warehouse_code
LEFT JOIN (
       SELECT wave_no, MAX(status) AS status, MAX(carrier) AS carrier
       FROM tms_status GROUP BY wave_no
) t ON t.wave_no = s.wave_no
WHERE wr.id IS NOT NULL
"""

# 当日全量口径：同一套维度增强，但只按订单日期过滤，不要求波次已登记
BASE_DAY = BASE_LINES.replace("WHERE wr.id IS NOT NULL", "WHERE s.order_date = ?")

# 「系统订单」口径不统计的单据类型：缓发出库单是暂缓发货的意向单，
# 属于后续作业，不计入当日订单量/金额、待组波与登记覆盖率。
EXCLUDED_DOC_TYPES = ("缓发出库单",)

DIM_EXPR = {
    "route": "route",
    "zone": "zone",
    "region": "region",
    "doc_type": "doc_type",
    "dealer": "dealer_short",
    "wave": "wave_no",
    "carrier_tms": "tms_carrier",
    "tms_status": "tms_status",
    "status": "status",
    "hour": "substr(out_time, 12, 2)",
    "date": "order_date",
    "pick_person": "pick_person",
    "check_person": "check_person",
    "warehouse": "warehouse",
    "freight_free": "freight_free",
    "erp_status": "COALESCE(erp_status, '未记录')",
}

DIM_LABEL = {
    "route": "承运商/线路",
    "zone": "库区",
    "region": "区域",
    "doc_type": "单据类型",
    "dealer": "经销商",
    "wave": "波次",
    "carrier_tms": "运输承运商",
    "tms_status": "运输单状态",
    "status": "发运状态",
    "hour": "小时",
    "date": "日期",
    "pick_person": "拣货人",
    "check_person": "复核人",
    "warehouse": "仓库",
    "freight_free": "是否免运费",
    "erp_status": "ERP回传状态",
    "mode": "满足方式",
    "bucket": "行数分档",
    "part_code": "零件编码",
}

FILTERABLE = (
    "region", "route", "zone", "doc_type", "wave", "status", "carrier_tms",
    "tms_status", "pick_person", "check_person", "warehouse", "freight_free",
    "erp_status",
)


def zone_name_map(conn):
    """库区代码 → 中文显示名；只用于展示，不参与筛选/分组。"""
    try:
        rows = conn.execute(
            "SELECT zone, display_name FROM zone_names "
            "ORDER BY (warehouse_code <> 'WMWHSE1'), warehouse_code"
        ).fetchall()
    except Exception:
        return {}
    return {
        str(row["zone"]).strip(): str(row["display_name"]).strip()
        for row in rows
        if str(row["display_name"] or "").strip()
    }


def zone_display(code, mapping=None):
    code = str(code or "").strip()
    if not code or code == "未映射" or mapping is None:
        return code or "未映射"
    name = mapping.get(code)
    return "%s %s" % (code, name) if name else code


# ---------------------------------------------------------------- 基础
def filter_values(raw):
    """把逗号分隔的筛选值拆成列表；单值返回原字符串（保持模糊匹配语义）。"""
    text = (raw or [""])[0] if isinstance(raw, list) else (raw or "")
    parts = [item.strip() for item in str(text).split(",") if item.strip()]
    if not parts:
        return ""
    return parts if len(parts) > 1 else parts[0]


def _multi_values(value):
    """多选筛选值：列表/元组/集合返回去空字符串列表；字符串返回空列表（走模糊匹配）。"""
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def order_filter_options(conn, biz_date, user_id=None, mode="live"):
    """订单组筛选下拉选项：按业务日与数据范围统计区域/承运商的取值与行数。"""
    if mode == "archive":
        rows = conn.execute(
            "SELECT COALESCE(region,'未映射') AS region, COALESCE(route,'未映射') AS route, "
            "COUNT(*) AS c FROM daily_archive WHERE biz_date=? GROUP BY 1,2",
            (biz_date,),
        ).fetchall()
    else:
        gsql, gp = groups_sql(conn, biz_date, user_id, include_excluded=True)
        rows = conn.execute(
            "SELECT COALESCE(g.region,'未映射') AS region, COALESCE(g.route,'未映射') AS route, "
            "COUNT(*) AS c FROM (%s) g GROUP BY 1,2" % gsql,
            gp,
        ).fetchall()

    def collect(key):
        counts = {}
        for row in rows:
            value = row[key] or "未映射"
            counts[value] = counts.get(value, 0) + int(row["c"] or 0)
        return [
            {"value": name, "count": count}
            for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        ]

    return {"regions": collect("region"), "routes": collect("route")}


def _in_clause(column, values, params):
    values = [str(v) for v in values]
    if not values:
        return "0=1"
    params.extend(values)
    return "%s IN (%s)" % (column, ",".join("?" * len(values)))


def _scope_conds(conn, user_id, filters, params, include_excluded=False):
    """组件筛选条件（供"已登记口径"和"当日全量口径"共用）。

    原 data_scopes 行级数据范围已下线（R5，2026-12-26）；user_id 参数保留以兼容调用点。
    """
    conds = []
    if not include_excluded:
        conds.append("COALESCE(f.include_flag, 1) = 1")

    for dim, value in (filters or {}).items():
        if dim not in FILTERABLE:
            continue
        if dim == "carrier_tms":
            column = "f.tms_carrier"
        elif dim == "tms_status":
            column = "f.tms_status"
        else:
            column = "f." + dim
        if isinstance(value, (list, tuple, set)):
            values = [v for v in value if v not in (None, "")]
            if values:
                conds.append(_in_clause(column, values, params))
        elif value not in (None, ""):
            conds.append(_in_clause(column, [value], params))
    return conds


def lines_sql(conn, biz_date, user_id=None, filters=None, include_excluded=False,
              warehouse_code=None):
    """返回（已注入数据范围与筛选的）行级事实 SELECT（已登记波次口径）。"""
    params = [biz_date, biz_date]
    conds = _scope_conds(conn, user_id, filters, params, include_excluded)
    # 归档等显式指定仓的调用：在 SQL 上直接限定仓库，不依赖请求时的 TEMP VIEW。
    if warehouse_code is not None:
        conds.append("f.warehouse_code = ?")
        params.append(warehouse_code)
    # 已登记口径：只要波次在所选业务日登记，波次内的行都算（不按订单日期过滤）
    sql = "SELECT f.* FROM (%s) f" % BASE_LINES
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return sql, params


def day_lines_sql(conn, biz_date, user_id=None, filters=None, include_excluded=True):
    """当日全量口径（不按波次登记过滤，按订单日期），用于"今日订单量/漏登记"。

    缓发出库单不计入系统订单：它只是暂缓发货，不应算进当天的订单量/金额和待组波。
    """
    params = [biz_date, biz_date, biz_date]
    conds = ["f.order_date = ?"]
    params.append(biz_date)
    conds.extend(_scope_conds(conn, user_id, filters, params, include_excluded))
    if EXCLUDED_DOC_TYPES:
        conds.append(
            "COALESCE(f.doc_type, '') NOT IN (%s)"
            % ", ".join("?" * len(EXCLUDED_DOC_TYPES))
        )
        params.extend(EXCLUDED_DOC_TYPES)
    sql = "SELECT f.* FROM (%s) f WHERE " % BASE_DAY + " AND ".join(conds)
    return sql, params


def groups_sql(conn, biz_date, user_id=None, filters=None, include_excluded=False,
               warehouse_code=None):
    """订单组级事实。

    未编号（订单组号为空）的行仍保留在行级数据中，但不形成订单组；
    订单组登记、订单组数、已登记行数/金额都只看有最终订单组号的行。
    """
    line_sql, params = lines_sql(conn, biz_date, user_id, filters, include_excluded,
                                 warehouse_code=warehouse_code)
    line_sql = "SELECT f.* FROM (%s) f WHERE COALESCE(TRIM(f.group_no_raw), '') <> ''" % line_sql
    sql = """
SELECT group_no,
       warehouse_code,
       MAX(wave_no) AS wave_no,
       MAX(dealer_short) AS dealer_short,
       MAX(dealer_full) AS dealer_full,
       MAX(dealer_override) AS dealer_override,
       MAX(lines_override) AS lines_override,
       MAX(amount_override) AS amount_override,
       MAX(region) AS region,
       MAX(route) AS route,
       MAX(assignee) AS assignee,
       MAX(include_flag) AS include_flag,
       MAX(group_note) AS group_note,
       MAX(wave_reg_id) AS wave_reg_id,
       MAX(zone) AS zone,
       MAX(doc_type) AS doc_type,
       MAX(freight_free) AS freight_free,
       -- 行数/金额可被订单组人工覆盖；未覆盖时仍按发运表汇总
       COALESCE(MAX(lines_override), COUNT(*)) AS lines,
       COALESCE(MAX(amount_override), SUM(amount)) AS amount,
       SUM(qty) AS qty,
       SUM(CASE WHEN pick_time IS NOT NULL AND pick_time <> '' THEN 1 ELSE 0 END) AS picked,
       -- 已复核 = 有复核时间 或 已出库（导出里少数行没有复核时间但已发货）
       SUM(CASE WHEN (check_time IS NOT NULL AND check_time <> '')
                  OR (out_time IS NOT NULL AND out_time <> '') THEN 1 ELSE 0 END) AS checked,
       SUM(CASE WHEN out_time IS NOT NULL AND out_time <> '' THEN 1 ELSE 0 END) AS out_lines,
       SUM(CASE WHEN (check_time IS NULL OR check_time = '')
                  AND (out_time IS NULL OR out_time = '') THEN 1 ELSE 0 END) AS unchecked,
       MAX(erp_required) AS erp_required,
       MAX(CASE WHEN erp_status = '回传ERP失败' THEN 3
                WHEN erp_status = '未回传ERP' THEN 2
                WHEN erp_status = '回传ERP成功' THEN 1 ELSE 0 END) AS erp_rank,
       MAX(erp_message) AS erp_message,
       MAX(erp_time) AS erp_time,
       SUM(CASE WHEN erp_status = '回传ERP失败' THEN 1 ELSE 0 END) AS erp_failed_lines,
       SUM(CASE WHEN erp_status = '未回传ERP' THEN 1 ELSE 0 END) AS erp_missing_lines,
       SUM(CASE WHEN erp_status = '回传ERP失败' THEN amount ELSE 0 END) AS erp_failed_amount,
       SUM(CASE WHEN erp_status = '未回传ERP' THEN amount ELSE 0 END) AS erp_missing_amount,
       MAX(tms_status) AS tms_status,
       MAX(tms_carrier) AS tms_carrier,
       MAX(status) AS status,
       MAX(wave_note) AS note,
       MIN(wave_time) AS wave_time,
       MIN(pick_time) AS pick_time,
       MIN(check_time) AS check_time,
       MAX(out_time) AS out_time,
       -- 时效（小时）：组级"开始→结束"跨度，空值表示该节点缺失
       CASE WHEN MIN(wave_time) <> '' AND MIN(pick_time) <> ''
            THEN (julianday(MIN(pick_time)) - julianday(MIN(wave_time))) * 24.0 END AS pick_lag_h,
       CASE WHEN MIN(pick_time) <> '' AND MIN(check_time) <> ''
            THEN (julianday(MIN(check_time)) - julianday(MIN(pick_time))) * 24.0 END AS check_lag_h,
       CASE WHEN MIN(check_time) <> '' AND MAX(out_time) <> ''
            THEN (julianday(MAX(out_time)) - julianday(MIN(check_time))) * 24.0 END AS out_lag_h,
       CASE WHEN MIN(wave_time) <> '' AND MAX(out_time) <> ''
            THEN (julianday(MAX(out_time)) - julianday(MIN(wave_time))) * 24.0 END AS cycle_h
FROM (%s)
GROUP BY warehouse_code, group_no
""" % line_sql
    return sql, params


def _row_dict(row):
    return {k: row[k] for k in row.keys()} if row is not None else {}


def _ratio(part, whole):
    """完成率统一收敛到 [0,1]。

    订单组的「行数」可被人工覆盖（比如把少导的 2 行补上），此时分子
    （已拣/已复核/已出库）仍按发运表原始行统计，可能出现分子 > 分母；
    展示上限固定为 100%，避免出现 120% 这种无法解释的完成率。
    """
    if not whole:
        return 0.0
    return max(0.0, min(1.0, float(part) / float(whole)))


# ---------------------------------------------------------------- KPI
def registered_waves(conn, biz_date):
    return [
        r["wave_no"]
        for r in conn.execute(
            "SELECT wave_no FROM wave_registry WHERE biz_date=? AND deleted_at IS NULL "
            "ORDER BY wave_no",
            (biz_date,),
        )
    ]


def tms_wave_set(conn):
    return {r["wave_no"] for r in conn.execute("SELECT DISTINCT wave_no FROM tms_status")}


def pending_waves(conn, biz_date):
    """已登记但当前发运表里还没有数据的波次。"""
    rows = conn.execute(
        "SELECT w.wave_no FROM wave_registry w WHERE w.biz_date=? AND w.deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM ship_lines s WHERE s.wave_no = w.wave_no "
        "AND s.warehouse_code = w.warehouse_code) "
        "ORDER BY w.id",
        (biz_date,),
    ).fetchall()
    return [r["wave_no"] for r in rows]


def wave_has_data(conn, wave_no, warehouse_code=None):
    sql = "SELECT 1 FROM ship_lines WHERE wave_no=?"
    params = [wave_no]
    if warehouse_code is not None:
        sql += " AND warehouse_code=?"
        params.append(warehouse_code)
    return bool(conn.execute(sql + " LIMIT 1", params).fetchone())


# 不需要组波登记的库区（整波都不出现时才排除该波次）
WAVE_CANDIDATE_EXCLUDED_ZONES = ("GDZZQ",)

# 候选波次中视为已结束的状态：这些行即使缺出库时间，也不能算作“未出库”
WAVE_CANDIDATE_TERMINAL_STATUSES = ("已全部发运", "关闭", "作废", "外部取消", "内部取消")


def wave_candidates(conn):
    """可登记波次：整波都有组波人、仍有未出库的未结束行，且不含被排除库区。

    组波人在组波时整波一次写入，缺人就说明还没组完，整波排除；
    「未出库」则按"还有没出库的行"判定——波次常常边拣边发，若一有行
    出库就藏掉，当天就再也登记不上，整波行数就会漏计。
    已全部发运/关闭/作废/取消的行即使缺少 out_time 也不算未出库，
    整波全为终态时不再作为候选；若只是部分行终态，仍保留整波行数。
    COALESCE 保证库区/组波人/出库时间为 NULL 的行按"无值"处理，不会
    因为 `NULL <> 'GDZZQ'` 为 NULL 把整波丢掉。

    已被登记过的波次（任意业务日、未删除）不再作为候选；登记被软删除后
    会重新出现，方便改错后重新登记。登记过滤放在聚合之后，避免对
    ship_lines 的每一行都执行一次 wave_registry 子查询（生产实测从
    二十多秒降到一秒内）。
    """
    zones = [str(z).strip() for z in WAVE_CANDIDATE_EXCLUDED_ZONES if str(z).strip()]
    excluded = ""
    params = []
    if zones:
        excluded = (
            "   AND SUM(CASE WHEN COALESCE(zone,'') IN (%s) THEN 1 ELSE 0 END) = 0 "
            % ",".join("?" * len(zones))
        )
        params = list(zones)
    terminal = [str(s).strip() for s in WAVE_CANDIDATE_TERMINAL_STATUSES if str(s).strip()]
    unworked = "SUM(CASE WHEN TRIM(COALESCE(out_time,'')) = '' THEN 1 ELSE 0 END) > 0"
    if terminal:
        unworked = (
            "SUM(CASE WHEN TRIM(COALESCE(out_time,'')) = '' "
            "AND COALESCE(TRIM(status),'') NOT IN (%s) THEN 1 ELSE 0 END) > 0"
            % ",".join("?" * len(terminal))
        )
        params = list(terminal) + params
    rows = conn.execute(
        "SELECT c.*, COALESCE(n.note,'') AS note FROM ("
        "SELECT wave_no, warehouse_code, COUNT(*) AS lines, COUNT(DISTINCT group_no) AS groups, "
        "COALESCE(SUM(amount),0) AS amount, MIN(wave_time) AS wave_time, "
        "MIN(order_date) AS order_date, MAX(status) AS status "
        "FROM ship_lines WHERE wave_no IS NOT NULL "
        "GROUP BY wave_no, warehouse_code "
        "HAVING SUM(CASE WHEN TRIM(COALESCE(wave_person,'')) = '' THEN 1 ELSE 0 END) = 0 "
        "   AND " + unworked + excluded +
        ") c LEFT JOIN wave_candidate_notes n ON n.wave_no = c.wave_no "
        "  AND n.warehouse_code = c.warehouse_code "
        "WHERE NOT EXISTS (SELECT 1 FROM wave_registry w "
        "                  WHERE w.wave_no = c.wave_no "
        "                    AND w.warehouse_code = c.warehouse_code "
        "                    AND w.deleted_at IS NULL) "
        "ORDER BY c.wave_no DESC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def data_range(conn):
    row = conn.execute(
        "SELECT MIN(order_date) AS mn, MAX(order_date) AS mx, "
        "COUNT(DISTINCT order_date) AS days FROM ship_lines WHERE order_date IS NOT NULL"
    ).fetchone()
    return {"min": row["mn"], "max": row["mx"], "days": row["days"] or 0}


# ---------------------------------------------------------------- 今日订单量 / 漏登记
def pending_lines(conn, biz_date, user_id=None, filters=None):
    """待组波：所选订单日期中，波次号为空/NULL 且未关闭的明细行。"""
    day_sql, day_params = day_lines_sql(conn, biz_date, user_id, filters)
    sql = (
        day_sql
        + " AND (f.wave_no IS NULL OR TRIM(f.wave_no) = '')"
        + " AND COALESCE(TRIM(f.status), '') NOT IN ('关闭', '作废', '外部取消', '内部取消')"
    )
    row = conn.execute(
        "SELECT COUNT(*) AS lines, COUNT(DISTINCT f.group_no) AS groups, "
        "COALESCE(SUM(f.amount),0) AS amount FROM (%s) f" % sql,
        day_params,
    ).fetchone()
    return {
        "lines": row["lines"] or 0,
        "groups": row["groups"] or 0,
        "amount": float(row["amount"] or 0),
    }


def pending_detail(conn, biz_date, user_id=None, page=1, page_size=50, filters=None):
    """待组波明细分页（空波次号且未关闭的行），按 WMS 单号合并数量/行数/金额。"""
    page = max(1, int(page or 1))
    page_size = max(1, min(200, int(page_size or 50)))
    day_sql, day_params = day_lines_sql(conn, biz_date, user_id, filters)
    where = (
        day_sql
        + " AND (f.wave_no IS NULL OR TRIM(f.wave_no) = '')"
        + " AND COALESCE(TRIM(f.status), '') NOT IN ('关闭', '作废', '外部取消', '内部取消')"
    )
    summary = conn.execute(
        "SELECT COUNT(*) AS lines, COUNT(DISTINCT f.group_no) AS groups, "
        "COALESCE(SUM(f.amount),0) AS amount FROM (%s) f" % where,
        day_params,
    ).fetchone()
    total = summary["lines"] or 0
    group_total = conn.execute(
        "SELECT COUNT(*) AS n FROM (SELECT f.wms_no FROM (%s) f GROUP BY f.wms_no)" % where,
        day_params,
    ).fetchone()["n"] or 0
    pages = max(1, (group_total + page_size - 1) // page_size) if group_total else 1
    if page > pages:
        page = pages
    rows = conn.execute(
        "SELECT f.wms_no, MAX(f.order_date) AS order_date, MAX(f.dealer_short) AS dealer_short, "
        "MAX(f.route) AS route, MAX(f.zone) AS zone, MAX(f.doc_type) AS doc_type, "
        "MAX(f.status) AS status, COUNT(*) AS line_count, SUM(f.qty) AS qty, "
        "SUM(f.amount) AS amount, f.wms_no AS line_ref "
        "FROM (%s) f GROUP BY f.wms_no ORDER BY SUM(f.amount) DESC, f.wms_no "
        "LIMIT ? OFFSET ?" % where,
        day_params + [page_size, (page - 1) * page_size],
    ).fetchall()
    return {
        "date": biz_date,
        "lines": total,
        "wms_groups": group_total,
        "groups": summary["groups"] or 0,
        "amount": float(summary["amount"] or 0),
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "rows": [{k: r[k] for k in r.keys()} for r in rows],
    }


def coverage(conn, biz_date, user_id=None):
    """今日订单量（当日全量） vs 已登记（波次覆盖）。"""
    day_sql, day_params = day_lines_sql(conn, biz_date, user_id)
    reg_sql, reg_params = lines_sql(conn, biz_date, user_id)

    def one(sql, params):
        row = conn.execute(
            "SELECT COUNT(*) AS lines, COUNT(DISTINCT group_no) AS groups, "
            "COALESCE(SUM(amount),0) AS amount FROM (%s) f" % sql,
            params,
        ).fetchone()
        return {
            "lines": row["lines"] or 0,
            "groups": row["groups"] or 0,
            "amount": float(row["amount"] or 0),
        }

    today = one(day_sql, day_params)
    # 已登记：只看“波次登记在所选业务日”，不限制行自身的订单日期
    registered_sql = reg_sql + " AND COALESCE(TRIM(f.group_no_raw), '') <> ''"
    registered_today = one(registered_sql, reg_params)
    registered_all = registered_today
    pending = pending_lines(conn, biz_date, user_id)
    return {
        "biz_date": biz_date,
        "today": today,
        "registered_today": registered_today,
        "registered_all": registered_all,
        "pending": pending,
        "unregistered": pending,
        "coverage_rate": ((today["lines"] - pending["lines"]) / today["lines"]) if today["lines"] else 0.0,
    }


# ---------------------------------------------------------------- 人工作业量
BASE_WORK_TMPL = """
SELECT s.id AS line_id, s.order_date, s.wave_no,
       COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no) AS group_no,
       s.dealer_full,
       COALESCE(m.short_name, s.dealer_full) AS dealer_short,
       COALESCE(ov.region_override,
                CASE WHEN s.doc_type = '调拨出库' THEN '省外调拨' ELSE m.region END) AS region,
       COALESCE(NULLIF(TRIM(ov.route_override), ''),
                NULLIF(TRIM(wr.carrier_override), ''),
                CASE WHEN s.doc_type = '调拨出库' THEN '顺丰速运' ELSE m.route END) AS route,
       COALESCE(ov.include_flag, 1) AS include_flag,
       s.zone, s.doc_type, s.amount,
       s.pick_person, s.check_person, s.pick_time, s.check_time
FROM ship_lines s
LEFT JOIN dealer_lookup m ON m.key = s.dealer_full AND m.warehouse_code = s.warehouse_code
LEFT JOIN wave_registry wr
       ON wr.wave_no = s.wave_no AND wr.biz_date = {date_key} AND wr.deleted_at IS NULL
      AND wr.warehouse_code = s.warehouse_code
LEFT JOIN order_overrides ov
       ON ov.biz_date = {date_key} AND ov.group_no = COALESCE(NULLIF(s.group_no, ''), 'NOGROUP-' || s.wms_no)
      AND ov.warehouse_code = s.warehouse_code
WHERE {where}
"""

WORK_ROLE = {
    "pick": ("s.pick_person", "s.pick_time", "pick_person", "pick_time"),
    "check": ("s.check_person", "s.check_time", "check_person", "check_time"),
}

LABOR_GROUPS = ("pick", "check", "receive", "flexible")
LABOR_GROUP_TITLE = {"pick": "拣货组", "check": "复核组", "receive": "收货组", "flexible": "机动组"}

# 作业类型：拣货/复核来自发运表，收货/上架来自「收货上架跟踪」。组只做归类，不限制作业类型。
WORK_KINDS = ("pick", "check", "receive", "putaway")
WORK_KIND_TITLE = {"pick": "拣货", "check": "复核", "receive": "收货", "putaway": "上架"}


def _labor_wh(conn, warehouse_code=None):
    """解析人效配置所属仓库：显式参数 > 当前连接范围唯一仓；多仓/不限返回 None。"""
    if warehouse_code:
        return str(warehouse_code).strip()
    key = conn_scope_key(conn)
    if key.startswith("codes:"):
        codes = [c for c in key[6:].split(",") if c]
        if len(codes) == 1:
            return codes[0]
    return None


def labor_roster_map(conn, warehouse_code=None):
    """人员名单映射 {person: 组} 与是否已配置（按仓库）。

    一人只归一个组（pick/check/receive/flexible）；名单为空表示未配置（不按作业记录猜分组）。
    """
    sql = "SELECT person, group_key FROM labor_group_members"
    params = []
    if warehouse_code:
        sql += " WHERE warehouse_code=?"
        params.append(str(warehouse_code).strip())
    mapping = {}
    for row in conn.execute(sql, params):
        person = str(row["person"] or "").strip()
        group = str(row["group_key"] or "").strip()
        if person and group in LABOR_GROUPS:
            mapping[person] = group
    return mapping, bool(mapping)


def labor_person_candidates(conn, warehouse_code=None):
    """数据中出现过的姓名 + 拣/复/收/上作业行数 + 最近作业日 + 当前分组。"""
    mapping, _ = labor_roster_map(conn, warehouse_code=warehouse_code)
    sql = """
        SELECT TRIM(person) AS person,
               SUM(pick_rows) AS pick_rows, SUM(check_rows) AS check_rows,
               SUM(receive_rows) AS receive_rows, SUM(putaway_rows) AS putaway_rows,
               MAX(last_work) AS last_work, MAX(wave_flag) AS wave_flag
        FROM (
          SELECT TRIM(pick_person) AS person, COUNT(*) AS pick_rows, 0 AS check_rows,
                 0 AS receive_rows, 0 AS putaway_rows,
                 MAX(substr(pick_time, 1, 10)) AS last_work, 0 AS wave_flag
            FROM ship_lines
           WHERE pick_person IS NOT NULL AND TRIM(pick_person) <> ''
           GROUP BY TRIM(pick_person)
          UNION ALL
          SELECT TRIM(check_person), 0, COUNT(*), 0, 0, MAX(substr(check_time, 1, 10)), 0
            FROM ship_lines
           WHERE check_person IS NOT NULL AND TRIM(check_person) <> ''
           GROUP BY TRIM(check_person)
          UNION ALL
          SELECT TRIM(wave_person), 0, 0, 0, 0, NULL, 1
            FROM ship_lines
           WHERE wave_person IS NOT NULL AND TRIM(wave_person) <> ''
           GROUP BY TRIM(wave_person)
          UNION ALL
          SELECT TRIM(recv_person), 0, 0, COUNT(*), 0, MAX(substr(recv_time, 1, 10)), 0
            FROM inbound_lines
           WHERE recv_person IS NOT NULL AND TRIM(recv_person) <> ''
           GROUP BY TRIM(recv_person)
          UNION ALL
          SELECT TRIM(put_person), 0, 0, 0, COUNT(*), MAX(substr(put_time, 1, 10)), 0
            FROM inbound_lines
           WHERE put_person IS NOT NULL AND TRIM(put_person) <> ''
           GROUP BY TRIM(put_person)
        )
        GROUP BY person
        ORDER BY (SUM(pick_rows) + SUM(check_rows) + SUM(receive_rows) + SUM(putaway_rows)) DESC
    """
    result = []
    for row in conn.execute(sql):
        person = str(row["person"] or "").strip()
        if not person:
            continue
        pick_rows = int(row["pick_rows"] or 0)
        check_rows = int(row["check_rows"] or 0)
        receive_rows = int(row["receive_rows"] or 0)
        putaway_rows = int(row["putaway_rows"] or 0)
        result.append(
            {
                "person": person,
                "pick_rows": pick_rows,
                "check_rows": check_rows,
                "receive_rows": receive_rows,
                "putaway_rows": putaway_rows,
                "last_work": row["last_work"] or "",
                "wave_person": bool(row["wave_flag"]),
                "group": mapping.get(person),
                "dual": bool(pick_rows and check_rows),
            }
        )
    return result


def labor_roster_update(conn, groups, user_id=None, warehouse_code="WMWHSE1"):
    """整体替换某仓名单（一人一组，四组不得重叠）。返回各组人数。"""
    if not isinstance(groups, dict):
        raise ValueError("参数格式不正确")
    warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
    cleaned = {}
    for role in LABOR_GROUPS:
        items = groups.get(role) or []
        if not isinstance(items, (list, tuple)):
            raise ValueError("人员名单格式不正确")
        names = []
        seen = set()
        for raw in items:
            if not isinstance(raw, str):
                raise ValueError("姓名必须是文本")
            name = raw.strip()
            if not name:
                continue
            if len(name) > 40:
                raise ValueError("姓名过长：%s" % name[:20])
            if name in seen:
                continue
            seen.add(name)
            names.append(name)
        if len(names) > 300:
            raise ValueError("每组最多 300 人")
        cleaned[role] = names
    seen_person = {}
    overlap = []
    for role in LABOR_GROUPS:
        for name in cleaned[role]:
            if name in seen_person:
                overlap.append(name)
            else:
                seen_person[name] = role
    if overlap:
        raise ValueError("同一人只能归一个组：" + "、".join(sorted(set(overlap))[:5]))
    now = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM labor_group_members WHERE warehouse_code=?", (warehouse_code,))
        for role in LABOR_GROUPS:
            for name in cleaned[role]:
                conn.execute(
                    "INSERT INTO labor_group_members"
                    "(warehouse_code, person, group_key, created_by, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (warehouse_code, name, role, user_id, now),
                )
    return {role: len(cleaned[role]) for role in LABOR_GROUPS}


def work_lines_sql(conn, biz_date, user_id=None, role="pick", filters=None,
                   include_excluded=False, person_allow=None, person_exclude=None,
                   warehouse_code=None):
    """按**作业时间日期**取人员作业行（拣货看拣货时间，复核看复核时间）。

    与业务日期口径不同：一个波次跨天时，行会按各自实际作业日期落到不同天。
    person_allow / person_exclude 用于按人员名单过滤（两队互斥使用）。
    """
    person_sql, time_sql, person_alias, _t = WORK_ROLE.get(role, WORK_ROLE["pick"])
    params = [biz_date, biz_date, biz_date]
    base_where = "substr(%s,1,10) = ? AND %s IS NOT NULL AND %s <> ''" % (
        time_sql, person_sql, person_sql,
    )
    if warehouse_code is not None:
        base_where += " AND s.warehouse_code = ?"
        params.append(warehouse_code)
    conds = _scope_conds(conn, user_id, filters, params, include_excluded)
    if person_allow is not None:
        if not person_allow:
            conds.append("0=1")
        else:
            conds.append(_in_clause("TRIM(f.%s)" % person_alias, person_allow, params))
    if person_exclude is not None and person_exclude:
        placeholders = ",".join("?" * len(person_exclude))
        conds.append("TRIM(f.%s) NOT IN (%s)" % (person_alias, placeholders))
        params.extend([str(v) for v in person_exclude])
    sql = "SELECT f.* FROM (%s) f" % BASE_WORK_TMPL.format(
        date_key="?", where=base_where
    )
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return sql, params


def work_break_ranges(conn, biz_date, warehouse_code=None):
    """把休息时段展开成当天的 (开始, 结束) datetime 列表（按仓库，相同区间去重）。"""
    try:
        base = datetime.strptime(biz_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return []
    sql = "SELECT start_time, end_time FROM work_breaks WHERE enabled=1"
    params = []
    if warehouse_code:
        sql += " AND warehouse_code=?"
        params.append(str(warehouse_code).strip())
    sql += " ORDER BY start_time"
    ranges = []
    seen = set()
    for row in conn.execute(sql, params):
        try:
            sh, sm = str(row["start_time"]).split(":")[:2]
            eh, em = str(row["end_time"]).split(":")[:2]
            start = base.replace(hour=int(sh), minute=int(sm), second=0)
            end = base.replace(hour=int(eh), minute=int(em), second=0)
        except (ValueError, AttributeError):
            continue
        if end <= start or (start, end) in seen:
            continue
        seen.add((start, end))
        ranges.append((start, end))
    return ranges


def labor_gap_minutes(conn, warehouse_code=None):
    wh = _labor_wh(conn, warehouse_code)
    key = ("labor_gap_minutes:" + wh) if wh else "labor_gap_minutes"
    try:
        return max(1, min(240, int(db.get_meta(conn, key) or 30)))
    except (TypeError, ValueError):
        return 30


def inbound_day_stats(conn, biz_date, warehouse_code=None):
    """当天收货/上架作业：{kind: {person: {"rows", "times", "amount"}}}。

    行数按报表行数照算（虚拟库拆行也算）；同一人同一作业可有多行。
    金额 = 数量 × 备件主数据调拨价（part_master 缺失时按 0 计），单位元。
    收货上架报表没有线路/组号，因此不受数据范围过滤。
    warehouse_code 传 None 时保持旧行为（不按仓过滤）；传仓编码时只统计该仓。
    """
    out = {"receive": {}, "putaway": {}}
    extra = ""
    if warehouse_code is not None:
        extra = " AND l.warehouse_code = ?"
    for kind, person_col, time_col, date_col, qty_col in (
        ("receive", "recv_person", "recv_time", "recv_date", "qty_recv"),
        ("putaway", "put_person", "put_time", "put_date", "qty_put"),
    ):
        sql = (
            "SELECT TRIM(l.%s) AS person, l.%s AS t, "
            "COALESCE(l.%s, 0) * COALESCE(p.price, 0) AS amount "
            "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE l.%s=? AND l.%s IS NOT NULL AND TRIM(l.%s)<>''%s ORDER BY person, t"
            % (person_col, time_col, qty_col, date_col, person_col, person_col, extra)
        )
        params = [biz_date]
        if warehouse_code is not None:
            params.append(warehouse_code)
        for row in conn.execute(sql, params):
            person = str(row["person"] or "").strip()
            if not person:
                continue
            info = out[kind].setdefault(person, {"rows": 0, "times": [], "amount": 0.0})
            info["rows"] += 1
            info["amount"] += float(row["amount"] or 0)
            if row["t"]:
                info["times"].append(str(row["t"]))
    return out


def labor_remarks_map(conn, biz_date, warehouse_code=None):
    """当天每人的备注 {person: {note, updated_at}}（按仓库）。"""
    sql = "SELECT person, note, updated_at FROM labor_remarks WHERE biz_date=?"
    params = [biz_date]
    if warehouse_code:
        sql += " AND warehouse_code=?"
        params.append(str(warehouse_code).strip())
    return {
        str(row["person"]): {"note": row["note"] or "", "updated_at": row["updated_at"]}
        for row in conn.execute(sql, params)
    }


def labor_remark_set(conn, biz_date, person, note, user_id=None, warehouse_code="WMWHSE1"):
    """写/删某仓备注（空备注=删除）。返回是否还保留备注。"""
    warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
    note = str(note or "").strip()[:200]
    if not note:
        conn.execute(
            "DELETE FROM labor_remarks WHERE biz_date=? AND person=? AND warehouse_code=?",
            (biz_date, person, warehouse_code),
        )
        return False
    conn.execute(
        "INSERT INTO labor_remarks(biz_date, person, note, updated_by, updated_at, warehouse_code) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(biz_date, person, warehouse_code) DO UPDATE SET "
        "note=excluded.note, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
        (biz_date, person, note, user_id, db.now_str(), warehouse_code),
    )
    return True


def _parse_dt(text):
    """解析作业时间，兼容毫秒/多余后缀。

    标准 19 位「YYYY-MM-DD HH:MM:SS」用 fromisoformat（比 strptime 快约 20 倍）；
    其它形态回退 strptime，结果与旧实现一致。
    """
    if not text:
        return None
    value = str(text)[:19]
    try:
        if len(value) == 19 and value[10] == " ":
            return datetime.fromisoformat(value)
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def work_minutes(points, gap_cap=30, breaks=None):
    """按相邻作业时间点累计作业分钟。

    - 相邻间隔 <= 阈值才计入；超过阈值视为休息，不计（不按阈值封顶）
    - 计入的区间再扣除与「全局休息时段」重叠的分钟
    - 只有 1 个时间点（无法推断时长）返回 0
    """
    if not points or len(points) < 2:
        return 0.0
    breaks = breaks or []
    total = 0.0
    for a, b in zip(points, points[1:]):
        if a is None or b is None:
            continue
        gap = (b - a).total_seconds() / 60.0
        if gap <= 0 or gap > gap_cap:
            continue
        overlap = 0.0
        for start, end in breaks:
            lo = max(a, start)
            hi = min(b, end)
            if hi > lo:
                overlap += (hi - lo).total_seconds() / 60.0
        total += max(0.0, gap - overlap)
    return total


def _break_overlap_minutes(a, b, breaks):
    """[a, b) 与休息时段重叠的分钟数。"""
    if not breaks or b <= a:
        return 0.0
    total = 0.0
    for start, end in breaks:
        lo = max(a, start)
        hi = min(b, end)
        if hi > lo:
            total += (hi - lo).total_seconds() / 60.0
    return total


def _break_ranges_horizon(conn, biz_date, days=3):
    """把休息时段展开到 biz_date 起连续 days 天。

    预计完成时间可能落在次日，_advance_work_minutes 必须拿到后续日期的休息时段，
    否则跨天的预计时间会把第二天的午休也算成作业时间。48 小时上限内最多跨 3 天。
    """
    try:
        base = datetime.strptime(biz_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return []
    ranges = []
    for offset in range(max(1, days)):
        ranges.extend(
            work_break_ranges(conn, (base + timedelta(days=offset)).strftime("%Y-%m-%d"))
        )
    return ranges


def _advance_work_minutes(cur, need, breaks):
    """从 cur 起累计 need 分钟作业时间，跳过休息时段，返回完成时刻。"""
    if need <= 0:
        return cur
    for start, end in sorted(breaks or []):
        if end <= cur:
            continue
        if cur < start:
            span = (start - cur).total_seconds() / 60.0
            if need <= span:
                return cur + timedelta(minutes=need)
            need -= span
            cur = end
        else:
            cur = max(cur, end)
    return cur + timedelta(minutes=need)


def _roster_signature(conn, warehouse_code=None):
    """人员名单指纹：名单变了，只按数据版本失效的缓存也要立刻换键。"""
    try:
        mapping, _configured = labor_roster_map(conn, warehouse_code=warehouse_code)
    except Exception:  # noqa: BLE001 - 名单表异常时退回只用数据版本
        return ()
    return tuple(sorted(mapping.items()))


def labor_stats(conn, biz_date, user_id=None, roster=None, apply_roster=True, include_all=False,
                warehouse_code=None):
    """按人 × 作业类型统计当天作业量（拣货 / 复核 / 收货 / 上架分开）。

    结果按「作业日 + 数据范围 + 数据版本」缓存 30 秒，并且同一个键同时只允许一个
    线程真正计算——人工作业量一页有十几个组件都会要这份数据，避免重复算十几遍。
    显式传入 roster 时不走缓存，避免与库内名单混用。
    include_all=True 时，名单内当天没有作业行的人也会返回（人员明细页用）。
    warehouse_code 传仓编码时只统计该仓的作业行；人工校正 labor_adjust 没有仓维度，
    仅在全局（warehouse_code=None）口径生效，避免把全局校正分摊到各仓。
    """
    if roster is not None:
        return _labor_stats_compute(conn, biz_date, user_id, roster, apply_roster, include_all,
                                    warehouse_code=warehouse_code)
    key = (
        "labor_stats", biz_date, user_id, bool(apply_roster), bool(include_all),
        warehouse_code, conn_scope_key(conn),
        _roster_signature(conn, warehouse_code), db.get_version(conn),
    )
    return _LABOR_STATS_CACHE.get_or_compute(
        key,
        lambda: _labor_stats_compute(conn, biz_date, user_id, None, apply_roster, include_all,
                                     warehouse_code=warehouse_code),
        copy_value=True,
    )


def _labor_person_slot(person, group):
    """一个人的结果槽：四种作业 + 合计，主页面/明细页/归档共用同一结构。"""
    return {
        "person": person,
        "group": group,
        "pick_rows": 0, "pick_groups": 0, "pick_hours": 0.0, "pick_amount": 0.0,
        "pick_hours_auto": 0.0, "pick_adjusted": None, "pick_rate": None,
        "check_rows": 0, "check_groups": 0, "check_hours": 0.0, "check_amount": 0.0,
        "check_hours_auto": 0.0, "check_adjusted": None, "check_rate": None,
        "receive_rows": 0, "receive_hours": 0.0, "receive_hours_auto": 0.0,
        "receive_adjusted": None, "receive_rate": None, "receive_amount": 0.0,
        "putaway_rows": 0, "putaway_hours": 0.0, "putaway_hours_auto": 0.0,
        "putaway_adjusted": None, "putaway_rate": None, "putaway_amount": 0.0,
        "amount": 0.0,
        "rows": 0, "rows_total": 0, "hours_total": 0.0, "rate_total": None,
    }


def _labor_finish_person(item):
    """把每种作业的行数/工时/人效归位，并算出「合计」列。"""
    total_rows = 0
    total_hours = 0.0
    for kind in WORK_KINDS:
        rows_count = item.get(kind + "_rows") or 0
        auto = item.get(kind + "_hours_auto")
        if auto is None:
            auto = item.get(kind + "_hours") or 0.0
        used = item.get(kind + "_hours") or 0.0
        item[kind + "_hours_auto"] = round(auto, 2)
        item[kind + "_hours"] = round(used, 2)
        item[kind + "_rate"] = (
            round(rows_count / used, 1) if used and used > 0 and rows_count else None
        )
        total_rows += rows_count
        total_hours += used
    amount_total = 0.0
    for kind in WORK_KINDS:
        amount_total += float(item.get(kind + "_amount") or 0)
    item["amount"] = round(amount_total, 2)
    item["pick_check_amount"] = round(
        float(item.get("pick_amount") or 0) + float(item.get("check_amount") or 0), 2
    )
    item["rows"] = total_rows
    item["rows_total"] = total_rows
    item["hours_total"] = round(total_hours, 2)
    item["rate_total"] = (
        round(total_rows / total_hours, 1) if total_hours > 0 and total_rows else None
    )
    return item


def _labor_totals(result):
    """合计行：四种作业完全计入（拣货 + 复核 + 收货 + 上架）。"""
    totals = {
        "people": len(result),
        "rows": sum(item["rows_total"] for item in result),
        "pick_check_rows": sum((item["pick_rows"] + item["check_rows"]) for item in result),
        "pick_rows": sum(item["pick_rows"] for item in result),
        "check_rows": sum(item["check_rows"] for item in result),
        "receive_rows": sum(item["receive_rows"] for item in result),
        "putaway_rows": sum(item["putaway_rows"] for item in result),
        "pick_groups": sum(item.get("pick_groups") or 0 for item in result),
        "check_groups": sum(item.get("check_groups") or 0 for item in result),
        "pick_people": sum(1 for item in result if item["pick_rows"]),
        "check_people": sum(1 for item in result if item["check_rows"]),
        "receive_people": sum(1 for item in result if item["receive_rows"]),
        "putaway_people": sum(1 for item in result if item["putaway_rows"]),
        "pick_hours": round(sum(item["pick_hours"] for item in result), 2),
        "check_hours": round(sum(item["check_hours"] for item in result), 2),
        "receive_hours": round(sum(item["receive_hours"] for item in result), 2),
        "putaway_hours": round(sum(item["putaway_hours"] for item in result), 2),
        "hours_total": round(sum(item["hours_total"] for item in result), 2),
        "amount": round(sum(item.get("amount") or 0 for item in result), 2),
        "pick_check_amount": round(
            sum(
                (item.get("pick_amount") or 0) + (item.get("check_amount") or 0)
                for item in result
            ),
            2,
        ),
        "pick_amount": round(sum(item.get("pick_amount") or 0 for item in result), 2),
        "check_amount": round(sum(item.get("check_amount") or 0 for item in result), 2),
        "receive_amount": round(sum(item.get("receive_amount") or 0 for item in result), 2),
        "putaway_amount": round(sum(item.get("putaway_amount") or 0 for item in result), 2),
    }
    for kind in WORK_KINDS:
        rows_count = totals[kind + "_rows"]
        hours = totals[kind + "_hours"]
        totals[kind + "_rate"] = round(rows_count / hours, 1) if hours and rows_count else None
    totals["rate_total"] = (
        round(totals["rows"] / totals["hours_total"], 1)
        if totals["hours_total"] and totals["rows"] else None
    )
    return totals


def _labor_roster_payload(mapping):
    data = {"configured": bool(mapping), "size": len(mapping)}
    for group in LABOR_GROUPS:
        data[group] = sum(1 for g in mapping.values() if g == group)
    return data


def _labor_stats_compute(conn, biz_date, user_id, roster, apply_roster, include_all=False,
                         warehouse_code=None):
    """按人 × 作业类型统计当天作业量。

    口径：
      - 日期归属：作业时间日期（拣货 pick_time / 复核 check_time / 收货 recv_time / 上架 put_time）
      - 名单：一人只归一个组；组只做归类，不限制作业类型（组内谁干了什么就记什么）
      - 有效作业小时：按「人 × 作业类型」相邻时间点累计，再扣休息时段；行数按报表行数照算
      - 人效 = 行数 ÷ 有效作业小时；人工校正优先
      - 名单已配置时名单外人员进 ungrouped；include_all=True 时名单内零作业人员也返回
    """
    mapping = roster if roster is not None else labor_roster_map(conn, warehouse_code=warehouse_code)[0]
    configured = bool(mapping)
    allowed = sorted(mapping) if (apply_roster and configured) else None
    allowed_set = set(allowed) if allowed is not None else None
    people = {}
    hourly = {}
    hourly_people = {}
    role_stats = {}
    ungrouped_people = {kind: set() for kind in WORK_KINDS}
    ungrouped_rows = {kind: 0 for kind in WORK_KINDS}
    ungrouped_amount = {kind: 0.0 for kind in WORK_KINDS}

    def slot(person):
        return people.setdefault(person, _labor_person_slot(person, mapping.get(person)))

    def hour_bucket(t):
        hour = str(t or "")[11:13] or "未记录"
        bucket = hourly.setdefault(
            hour,
            {
                "hour": hour,
                "pick_rows": 0, "check_rows": 0, "receive_rows": 0, "putaway_rows": 0,
                "pick_people": 0, "check_people": 0, "receive_people": 0, "putaway_people": 0,
                "group_pick_rows": 0, "group_check_rows": 0,
                "group_receive_rows": 0, "group_flexible_rows": 0,
            },
        )
        hourly_people.setdefault(hour, {kind: set() for kind in WORK_KINDS})
        return bucket

    gap_cap = labor_gap_minutes(conn, warehouse_code)
    breaks = work_break_ranges(conn, biz_date, warehouse_code)
    role_group_sets = {}


    for role in ("pick", "check"):
        person_expr = "pick_person" if role == "pick" else "check_person"
        time_expr = "pick_time" if role == "pick" else "check_time"
        # 一次取回该角色当天全部明细行，行数/组数/金额/时间点都在 Python 里聚合：
        # 原来 4 条 SQL（行数、时间点、合计、名单外）各扫一遍 ship_lines，合并成 1 条。
        sql, params = work_lines_sql(conn, biz_date, user_id, role, warehouse_code=warehouse_code)
        detail = conn.execute(
            "SELECT %s AS person, %s AS t, group_no, amount FROM (%s) x"
            % (person_expr, time_expr, sql),
            params,
        ).fetchall()
        role_group_sets[role] = set()
        rows_by_person = {}
        amount_by_person = {}
        groups_by_person = {}
        points_by_person = {}
        role_rows = 0
        role_amount = 0.0
        role_people = set()
        role_groups = set()
        for row in detail:
            person = row["person"]
            if allowed_set is not None and str(person or "").strip() not in allowed_set:
                if person:
                    ungrouped_people[role].add(person)
                ungrouped_rows[role] += 1
                ungrouped_amount[role] += float(row["amount"] or 0)
                continue
            group_no = row["group_no"]
            amount = float(row["amount"] or 0)
            role_rows += 1
            role_amount += amount
            if person is not None:
                role_people.add(person)
            if group_no is not None:
                role_groups.add(group_no)
                role_group_sets[role].add(group_no)
                groups_by_person.setdefault(person, set()).add(group_no)
            rows_by_person[person] = rows_by_person.get(person, 0) + 1
            amount_by_person[person] = amount_by_person.get(person, 0.0) + amount
            point = _parse_dt(row["t"])
            if point is None:
                # 时间记不出来的行仍算作业行，但不参与工时/小时趋势（与旧口径一致）。
                continue
            points_by_person.setdefault(person, []).append(point)
            bucket = hour_bucket(row["t"])
            bucket[role + "_rows"] += 1
            hourly_people[bucket["hour"]][role].add(person)
            group = mapping.get(person)
            if group in LABOR_GROUPS:
                bucket["group_%s_rows" % group] += 1

        for person, rows_count in rows_by_person.items():
            item = slot(person)
            item[role + "_rows"] = rows_count
            item[role + "_groups"] = len(groups_by_person.get(person) or ())
            item[role + "_amount"] = round(amount_by_person.get(person, 0.0) / 10000.0, 2)
            points = points_by_person.get(person) or []
            points.sort()
            minutes = work_minutes(points, gap_cap, breaks)
            item[role + "_hours"] = round(minutes / 60.0, 4)

        role_stats[role] = {
            "rows": role_rows,
            "groups": len(role_groups),
            "people": len(role_people),
            "amount": round(role_amount / 10000.0, 2),
        }

    # 收货 / 上架来自「收货上架跟踪」，行数按报表行数照算，工时与拣货/复核同口径
    inbound = inbound_day_stats(conn, biz_date, warehouse_code=warehouse_code)
    for kind in ("receive", "putaway"):
        kind_rows = 0
        kind_people = set()
        for person, info in (inbound.get(kind) or {}).items():
            amount_yuan = float(info.get("amount") or 0)
            if allowed_set is not None and person not in allowed_set:
                ungrouped_people[kind].add(person)
                ungrouped_rows[kind] += int(info["rows"] or 0)
                ungrouped_amount[kind] += amount_yuan
                continue
            item = slot(person)
            item[kind + "_rows"] = int(info["rows"] or 0)
            item[kind + "_groups"] = 0
            item[kind + "_amount"] = round(amount_yuan / 10000.0, 2)
            points = []
            for raw in info["times"]:
                bucket = hour_bucket(raw)
                bucket[kind + "_rows"] += 1
                hourly_people[bucket["hour"]][kind].add(person)
                group = mapping.get(person)
                if group in LABOR_GROUPS:
                    bucket["group_%s_rows" % group] += 1
                point = _parse_dt(raw)
                if point is not None:
                    points.append(point)
            points.sort()
            item[kind + "_hours"] = round(work_minutes(points, gap_cap, breaks) / 60.0, 4)
            kind_rows += item[kind + "_rows"]
            kind_people.add(person)
        role_stats[kind] = {
            "rows": kind_rows, "groups": 0,
            "people": len(kind_people),
            "amount": round(sum(i.get(kind + "_amount") or 0 for i in people.values()), 2),
        }

    for hour, bucket in hourly.items():
        sets = hourly_people.get(hour) or {}
        for kind in WORK_KINDS:
            bucket[kind + "_people"] = len(sets.get(kind) or ())

    adjust = {}
    adjust_sql = "SELECT person, role, hours FROM labor_adjust WHERE biz_date=? AND hours IS NOT NULL"
    adjust_params = [biz_date]
    if warehouse_code:
        adjust_sql += " AND warehouse_code=?"
        adjust_params.append(warehouse_code)
    for row in conn.execute(adjust_sql, adjust_params):
        adjust[(row["person"], row["role"])] = float(row["hours"])

    if include_all:
        # 人员明细页要看到名单内「当天没有作业行」的人；只补名单内人员，避免把
        # 全公司历史人名都列出来。
        for person in (allowed if allowed is not None else []):
            slot(person)
        for person, _role in list(adjust):
            if allowed_set is None or person in allowed_set:
                slot(person)

    result = []
    for item in people.values():
        for kind in WORK_KINDS:
            auto = item.get(kind + "_hours") or 0.0
            item[kind + "_hours_auto"] = round(auto, 2)
            adjusted = adjust.get((item["person"], kind))
            if adjusted is None and kind in ("pick", "check"):
                # 老数据的 role='all' 只覆盖拣货/复核，不扩散到收货/上架
                adjusted = adjust.get((item["person"], "all"))
            item[kind + "_adjusted"] = adjusted is not None
            if adjusted is not None:
                item[kind + "_hours"] = adjusted
        item["amount"] = round(
            sum(item.get(kind + "_amount") or 0 for kind in WORK_KINDS), 2
        )
        _labor_finish_person(item)
        result.append(item)
    result.sort(key=lambda x: (x["rows_total"], x["check_rows"], x["pick_rows"]), reverse=True)

    totals = _labor_totals(result)
    # 组数沿用旧口径：按角色统计当天出现过的订单组号，而不是把人头上的组数相加。
    totals["pick_groups"] = len(role_group_sets.get("pick") or ())
    totals["check_groups"] = len(role_group_sets.get("check") or ())
    totals["receive_groups"] = 0
    totals["putaway_groups"] = 0
    ungrouped_union = set().union(*(ungrouped_people[kind] for kind in WORK_KINDS))
    ungrouped_payload = {"people": len(ungrouped_union)}
    for kind in WORK_KINDS:
        ungrouped_payload[kind] = {
            "people": len(ungrouped_people[kind]),
            "rows": ungrouped_rows[kind],
            "amount": round(ungrouped_amount[kind] / 10000.0, 2),
        }

    hourly_list = [hourly[h] for h in sorted(hourly)]
    return {
        "biz_date": biz_date,
        "date": biz_date,
        "rows": result,
        "totals": totals,
        "hourly": hourly_list,
        "roster": _labor_roster_payload(mapping),
        "ungrouped": ungrouped_payload,
        "include_all": bool(include_all),
    }


def labor_archive_rows(conn, biz_date, user_id=None, warehouse_code=None):
    """把 labor_stats 摊平成 (person, role) 行，供归档使用（归档永远存全量人员）。"""
    data = labor_stats(conn, biz_date, user_id, apply_roster=False, warehouse_code=warehouse_code)
    rows = []
    for item in data["rows"]:
        for role in WORK_KINDS:
            if not item.get(role + "_rows") and not item.get(role + "_hours"):
                continue
            rows.append(
                {
                    "person": item["person"],
                    "role": role,
                    "rows": item[role + "_rows"],
                    "groups": item.get(role + "_groups") or 0,
                    "hours_auto": item[role + "_hours_auto"],
                    "hours_used": item[role + "_hours"],
                    "rate": item[role + "_rate"],
                    "amount": item.get(role + "_amount") or 0.0,
                }
            )
    return rows


def labor_archive_stats(conn, biz_date, roster=None, apply_roster=True, warehouse_code=None):
    """归档口径的人工作业量：结构与 labor_stats 一致（小时趋势为空）。

    归档表保存全量人员；页面读取时按名单过滤；数据源归档查看传 apply_roster=False。
    """
    mapping = roster if roster is not None else labor_roster_map(conn, warehouse_code=warehouse_code)[0]
    configured = bool(mapping)
    raw_rows = labor_archive_get(conn, biz_date, warehouse_code=warehouse_code)
    people = {}
    meta = raw_rows[0]["archived_at"] if raw_rows else None
    ungrouped = {
        role: {"people": set(), "rows": 0, "amount": 0.0} for role in WORK_KINDS
    }
    for row in raw_rows:
        role = row["role"]
        if role not in WORK_KINDS:
            continue
        amount = float(row.get("amount") or 0) if "amount" in row.keys() else 0.0
        group = mapping.get(row["person"])
        if apply_roster and configured and not group:
            ungrouped[role]["people"].add(row["person"])
            ungrouped[role]["rows"] += row["rows"] or 0
            ungrouped[role]["amount"] += amount
            continue
        item = people.setdefault(
            row["person"],
            _labor_person_slot(row["person"], group),
        )
        item[role + "_rows"] = row["rows"] or 0
        item[role + "_groups"] = row["groups"] or 0
        item[role + "_hours"] = row["hours_used"] or 0
        item[role + "_hours_auto"] = row["hours_auto"] or 0
        item[role + "_rate"] = row["rate"]
        if role in ("pick", "check", "receive", "putaway"):
            item[role + "_amount"] = round(amount, 2)
    result = sorted(
        people.values(), key=lambda x: (x["rows_total"], x["check_rows"], x["pick_rows"]), reverse=True
    )
    for item in result:
        _labor_finish_person(item)
    totals = _labor_totals(result)
    return {
        "biz_date": biz_date,
        "date": biz_date,
        "mode": "archive",
        "rows": result,
        "hourly": [],
        "totals": totals,
        "archived_at": meta,
        "archived_rows": len(raw_rows),
        "roster": _labor_roster_payload(mapping),
        "ungrouped": {
            "people": len(set().union(*(ungrouped[r]["people"] for r in WORK_KINDS))),
            "pick": {"people": len(ungrouped["pick"]["people"]), "rows": ungrouped["pick"]["rows"],
                     "amount": round(ungrouped["pick"]["amount"], 2)},
            "check": {"people": len(ungrouped["check"]["people"]), "rows": ungrouped["check"]["rows"],
                      "amount": round(ungrouped["check"]["amount"], 2)},
            "receive": {"people": len(ungrouped["receive"]["people"]),
                        "rows": ungrouped["receive"]["rows"],
                        "amount": round(ungrouped["receive"]["amount"], 2)},
            "putaway": {"people": len(ungrouped["putaway"]["people"]),
                        "rows": ungrouped["putaway"]["rows"],
                        "amount": round(ungrouped["putaway"]["amount"], 2)},
        },
    }


def labor_archive_dates(conn):
    return [
        {"biz_date": r["biz_date"], "rows": r["n"], "archived_at": r["ts"]}
        for r in conn.execute(
            "SELECT biz_date, COUNT(*) AS n, MAX(archived_at) AS ts FROM labor_archive "
            "GROUP BY biz_date ORDER BY biz_date DESC"
        )
    ]


def labor_archive_get(conn, biz_date, warehouse_code=None):
    sql = "SELECT * FROM labor_archive WHERE biz_date=?"
    params = [biz_date]
    if warehouse_code:
        sql += " AND warehouse_code=?"
        params.append(str(warehouse_code).strip())
    sql += " ORDER BY role, rows DESC"
    return [dict(r) for r in conn.execute(sql, params)]


# ---------------------------------------------------------------- 人工作业量汇总（周/月/季度）
def _labor_shift(day, period, offset):
    if period == "week":
        return day + timedelta(weeks=offset)
    months = offset * (3 if period == "quarter" else 1)
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    return date(year, month + 1, min(day.day, 28))


def _labor_period_range(anchor, period, offset):
    """返回 (start_date, end_date)，周=周一起算，月/季=自然周期。"""
    day = _as_date(anchor)
    d = _labor_shift(day, period, offset)
    if period == "week":
        start = d - timedelta(days=d.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = date(d.year, d.month, 1)
        nxt = date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)
        return start, nxt - timedelta(days=1)
    q = (d.month - 1) // 3
    start = date(d.year, q * 3 + 1, 1)
    nxt = date(d.year + 1, 1, 1) if q == 3 else date(d.year, q * 3 + 4, 1)
    return start, nxt - timedelta(days=1)


def _labor_period_label(start, end, period):
    if period == "month":
        return "%d年%d月" % (start.year, start.month)
    if period == "quarter":
        return "%d年 Q%d" % (start.year, (start.month - 1) // 3 + 1)
    end_text = end.strftime("%m-%d") if start.year == end.year else end.isoformat()
    return "%s ~ %s · 第%d周" % (start.isoformat(), end_text, start.isocalendar()[1])


def _labor_records(conn, start, end, user_id=None):
    """区间内「天 × 人 × 工种」的原始记录（带区间级缓存）。

    周/月/季度汇总的取数区间通常相同（季度起点 → anchor），缓存后周期切换不再重扫。
    键里带 DB 路径与 db.get_version：数据或作业设置一变就换键。
    """
    start_s = start.isoformat() if hasattr(start, "isoformat") else str(start)
    end_s = end.isoformat() if hasattr(end, "isoformat") else str(end)
    key = (
        "labor_records", str(db.DB_PATH), start_s, end_s, user_id,
        conn_scope_key(conn), db.get_version(conn),
    )
    return _LABOR_RECORDS_CACHE.get_or_compute(
        key,
        lambda: _labor_records_compute(conn, start_s, end_s, user_id),
        copy_value=True,
    )


def _labor_records_compute(conn, start_s, end_s, user_id=None):
    """区间内「天 × 人 × 工种」的行数、有效工时、金额（元）。

    与每日页同口径：作业时间日期、include_flag/数据范围过滤、相邻间隔累计 + 扣除休息时段。
    返回全部人员（名单在汇总时过滤），便于同时算排除人数。
    """
    gap_cap = labor_gap_minutes(conn)
    break_cache = {}

    def breaks_for(day):
        if day not in break_cache:
            break_cache[day] = work_break_ranges(conn, day)
        return break_cache[day]

    def add_record(records, key, day, person, role):
        rec = records.get(key)
        if rec is None:
            rec = records[key] = {
                "day": day, "person": person, "role": role,
                "rows": 0, "hours": 0.0, "amount": 0.0,
            }
        return rec

    records = {}
    for role in ("pick", "check"):
        person_sql, time_sql, person_alias, time_alias = WORK_ROLE[role]
        date_key = "substr(%s,1,10)" % time_sql
        day_outer = "substr(f.%s,1,10)" % time_alias
        person_outer = "TRIM(f.%s)" % person_alias
        time_outer = "f.%s" % time_alias
        where = "%s BETWEEN ? AND ? AND %s IS NOT NULL AND %s <> ''" % (
            date_key, person_sql, person_sql,
        )
        params = [start_s, end_s]
        conds = _scope_conds(conn, user_id, {}, params)
        base = BASE_WORK_TMPL.format(date_key=date_key, where=where)
        sql = "SELECT f.* FROM (%s) f" % base
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        current_key = None
        points = []

        def flush():
            nonlocal current_key, points
            if current_key is None:
                return
            rec = records.get(current_key)
            if rec is not None:
                minutes = work_minutes(points, gap_cap, breaks_for(current_key[0]))
                rec["hours"] = round(minutes / 60.0, 4)
            points = []

        # 一条 SQL 同时出行数/金额/时间点，避免对同一区间扫两遍。
        for row in conn.execute(
            "SELECT %s AS day, %s AS person, %s AS t, COALESCE(f.amount, 0) AS amount "
            "FROM (%s) f ORDER BY person, day, t"
            % (day_outer, person_outer, time_outer, sql),
            params,
        ):
            person = str(row["person"] or "").strip()
            if not person:
                continue
            key = (row["day"], person, role)
            if key != current_key:
                flush()
                current_key = key
            rec = add_record(records, key, row["day"], person, role)
            rec["rows"] += 1
            rec["amount"] += float(row["amount"] or 0)
            point = _parse_dt(row["t"])
            if point is not None:
                points.append(point)
        flush()

    # 收货 / 上架：来自「收货上架跟踪」，行数按报表行数照算，工时与拣货/复核同口径
    for role, person_col, time_col, date_col, qty_col in (
        ("receive", "recv_person", "recv_time", "recv_date", "qty_recv"),
        ("putaway", "put_person", "put_time", "put_date", "qty_put"),
    ):
        where = "%s BETWEEN ? AND ? AND TRIM(%s) <> ''" % (date_col, person_col)
        params_in = [start_s, end_s]
        current_key, points = None, []

        def flush_inbound(key, pts):
            rec = records.get(key)
            if rec is not None:
                minutes = work_minutes(pts, gap_cap, breaks_for(key[0]))
                rec["hours"] = round(minutes / 60.0, 4)

        for row in conn.execute(
            "SELECT l.%s AS day, TRIM(l.%s) AS person, l.%s AS t, "
            "COALESCE(l.%s, 0) * COALESCE(p.price, 0) AS amount "
            "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE l.%s ORDER BY TRIM(l.%s), l.%s, l.%s"
            % (date_col, person_col, time_col, qty_col, where,
               person_col, date_col, time_col),
            params_in,
        ):
            person = str(row["person"] or "").strip()
            if not person:
                continue
            key = (row["day"], person, role)
            if key != current_key:
                if current_key is not None:
                    flush_inbound(current_key, points)
                current_key, points = key, []
            rec = add_record(records, key, row["day"], person, role)
            rec["rows"] += 1
            rec["amount"] += float(row["amount"] or 0)
            point = _parse_dt(row["t"])
            if point is not None:
                points.append(point)
        if current_key is not None:
            flush_inbound(current_key, points)

    for rec in records.values():
        rec["amount"] = round(rec["amount"], 2)
    order = {"pick": 0, "check": 1, "receive": 2, "putaway": 3}
    return sorted(
        records.values(),
        key=lambda rec: (order[rec["role"]], rec["day"], rec["person"]),
    )


def _labor_new_group():
    data = {"people": set(), "days": set(), "amount": 0.0}
    for kind in WORK_KINDS:
        data[kind + "_rows"] = 0
        data[kind + "_hours"] = 0.0
        data[kind + "_amount"] = 0.0
    data["rows"] = 0
    data["hours"] = 0.0
    data["rows_total"] = 0
    data["hours_total"] = 0.0
    return data


def _labor_new_daily():
    data = {"rows": 0, "amount": 0.0}
    for kind in WORK_KINDS:
        data[kind + "_rows"] = 0
    return data


def _labor_sum_kinds(data):
    """把四种作业的行数/工时汇总到「合计」字段。"""
    data["rows_total"] = sum(data.get(kind + "_rows") or 0 for kind in WORK_KINDS)
    data["hours_total"] = sum(data.get(kind + "_hours") or 0.0 for kind in WORK_KINDS)
    data["rows"] = data["rows_total"]
    data["hours"] = data["hours_total"]
    return data


def _labor_aggregate(records, start_s, end_s, mapping):
    groups = {group: _labor_new_group() for group in LABOR_GROUPS}
    people = {}
    daily = {}
    ungrouped = {"people": set(), "amount": 0.0}
    for kind in WORK_KINDS:
        ungrouped[kind + "_rows"] = 0
        ungrouped[kind + "_amount"] = 0.0
    for rec in records:
        if rec["day"] < start_s or rec["day"] > end_s:
            continue
        role = rec["role"] if rec["role"] in WORK_KINDS else "pick"
        group = mapping.get(rec["person"])
        if not group:
            ungrouped["people"].add(rec["person"])
            ungrouped["amount"] += rec["amount"]
            ungrouped[role + "_rows"] += rec["rows"]
            ungrouped[role + "_amount"] += rec["amount"]
            continue
        G = groups[group]
        G["people"].add(rec["person"])
        G["days"].add(rec["day"])
        G[role + "_rows"] += rec["rows"]
        G[role + "_hours"] += rec["hours"]
        G[role + "_amount"] += rec["amount"]
        G["amount"] += rec["amount"]
        P = people.setdefault(
            rec["person"],
            {
                "person": rec["person"], "group": group, "days": set(),
                "amount": 0.0,
                **{k + "_rows": 0 for k in WORK_KINDS},
                **{k + "_hours": 0.0 for k in WORK_KINDS},
                **{k + "_amount": 0.0 for k in WORK_KINDS},
            },
        )
        P["days"].add(rec["day"])
        P[role + "_rows"] += rec["rows"]
        P[role + "_hours"] += rec["hours"]
        P[role + "_amount"] += rec["amount"]
        P["amount"] += rec["amount"]
        D = daily.setdefault(
            rec["day"],
            {"date": rec["day"], **{g: _labor_new_daily() for g in LABOR_GROUPS}},
        )
        S = D[group]
        S["rows"] += rec["rows"]
        S[role + "_rows"] += rec["rows"]
        S["amount"] += rec["amount"]
    for G in groups.values():
        _labor_sum_kinds(G)
    for P in people.values():
        _labor_sum_kinds(P)
    return groups, list(people.values()), [daily[k] for k in sorted(daily)], ungrouped


def _labor_person_rate(rows, hours):
    if not rows or not hours or hours < 0.1:
        return None
    return round(rows / hours, 1)


def _labor_group_payload(group):
    hours = round(group["hours_total"], 2)
    rows = group["rows_total"]
    payload = {
        "people": len(group["people"]),
        "days": len(group["days"]),
        "rows": rows,
        "hours": hours,
        "amount": round(group["amount"] / 10000.0, 2),
        "rate": round(rows / hours, 1) if hours > 0 and rows else None,
        "avg_daily": round(rows / len(group["days"]), 1) if group["days"] else 0.0,
    }
    for kind in WORK_KINDS:
        payload[kind + "_rows"] = group.get(kind + "_rows") or 0
        payload[kind + "_hours"] = round(group.get(kind + "_hours") or 0.0, 2)
        payload[kind + "_amount"] = round((group.get(kind + "_amount") or 0.0) / 10000.0, 2)
    payload["pick_check_amount"] = round(
        payload["pick_amount"] + payload["check_amount"], 2
    )
    return payload


def _labor_person_payload(person):
    rows = person["rows_total"]
    hours = round(person["hours_total"], 2)
    payload = {
        "person": person["person"],
        "group": person["group"],
        "days": len(person["days"]),
        "rows": rows,
        "hours": hours,
        "rate": _labor_person_rate(rows, person["hours_total"]),
        "amount": round(person["amount"] / 10000.0, 2),
    }
    for kind in WORK_KINDS:
        kind_rows = person.get(kind + "_rows") or 0
        kind_hours = person.get(kind + "_hours") or 0.0
        payload[kind + "_rows"] = kind_rows
        payload[kind + "_hours"] = round(kind_hours, 2)
        payload[kind + "_rate"] = _labor_person_rate(kind_rows, kind_hours)
        payload[kind + "_amount"] = round((person.get(kind + "_amount") or 0.0) / 10000.0, 2)
    payload["pick_check_amount"] = round(
        payload["pick_amount"] + payload["check_amount"], 2
    )
    return payload


def _labor_daily_payload(day):
    payload = {"date": day["date"]}
    for group in LABOR_GROUPS:
        data = day.get(group) or _labor_new_daily()
        item = {"rows": data["rows"], "amount": round(data["amount"] / 10000.0, 2)}
        for kind in WORK_KINDS:
            item[kind + "_rows"] = data.get(kind + "_rows") or 0
        payload[group] = item
    return payload


def _labor_hide_amounts(payload):
    """无金额权限时把金额字段置 None（前端统一隐藏）。"""
    amount_keys = (
        "amount", "pick_amount", "check_amount", "receive_amount",
        "putaway_amount", "pick_check_amount",
    )

    def hide(item):
        for key in amount_keys:
            if key in item:
                item[key] = None

    for group in (payload.get("groups") or {}).values():
        hide(group)
    for group in (payload.get("prev", {}).get("groups") or {}).values():
        hide(group)
    for person in payload.get("people") or []:
        hide(person)
    for day in payload.get("daily") or []:
        for group in LABOR_GROUPS:
            day[group]["amount"] = None
    for strip in payload.get("strip") or []:
        for group in (strip.get("groups") or {}).values():
            hide(group)
    if payload.get("totals"):
        hide(payload["totals"])
    ungrouped = payload.get("ungrouped")
    if isinstance(ungrouped, dict):
        ungrouped["amount"] = None
        for kind in WORK_KINDS:
            if isinstance(ungrouped.get(kind), dict):
                ungrouped[kind]["amount"] = None
    payload["with_amount"] = False


def labor_summary(conn, anchor, period="week", offset=0, user_id=None, with_amount=True):
    """周 / 月 / 季度的组工作量汇总（按当前发运明细实时计算，含金额）。

    结果按「锚点 + 周期 + 偏移 + 数据范围 + 数据版本」缓存 30 秒：汇总页的周/月/季
    三条趋势和各 KPI 组件反复要同一份区间数据，一次计算（原来 1.2s）够用一阵。
    """
    key = (
        "labor_summary", anchor, period, offset, user_id, bool(with_amount),
        conn_scope_key(conn), _roster_signature(conn), db.get_version(conn),
    )
    return _LABOR_SUMMARY_CACHE.get_or_compute(
        key,
        lambda: _labor_summary_uncached(
            conn, anchor, period, offset, user_id, with_amount
        ),
        copy_value=True,
    )


def _labor_summary_uncached(conn, anchor, period="week", offset=0, user_id=None, with_amount=True):
    """周 / 月 / 季度的组工作量汇总（按当前发运明细实时计算，含金额）。"""
    period = period if period in ("week", "month", "quarter") else "week"
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    offset = max(-520, min(0, offset))
    mapping, configured = labor_roster_map(conn)
    anchor_day = _as_date(anchor or db.today_str())
    anchor_s = anchor_day.isoformat()
    if not configured:
        return {
            "configured": False, "period": period, "offset": offset,
            "anchor": anchor_s, "with_amount": bool(with_amount),
        }

    cur_start, cur_end = _labor_period_range(anchor_day, period, offset)
    cur_clip = min(cur_end, anchor_day)
    elapsed = max(1, (cur_clip - cur_start).days + 1)
    prev_start, prev_end = _labor_period_range(anchor_day, period, offset - 1)
    prev_clip = min(prev_end, prev_start + timedelta(days=elapsed - 1))

    strip_ranges = {}
    starts = [cur_start, prev_start]
    ends = [cur_clip, prev_clip]
    for p in ("week", "month", "quarter"):
        s, e = _labor_period_range(anchor_day, p, 0)
        ce = min(e, anchor_day)
        strip_ranges[p] = (s, ce)
        starts.append(s)
        ends.append(ce)

    records = _labor_records(conn, min(starts), max(ends), user_id)

    def agg(start, end):
        return _labor_aggregate(records, start.isoformat(), end.isoformat(), mapping)

    g_cur, p_cur, d_cur, u_cur = agg(cur_start, cur_clip)
    g_prev, _p_prev, _d_prev, _u_prev = agg(prev_start, prev_clip)

    strips = []
    for p in ("week", "month", "quarter"):
        s, e = strip_ranges[p]
        gg, _pp, _dd, _uu = agg(s, e)
        strips.append(
            {
                "period": p,
                "label": _labor_period_label(s, e, p),
                "start": s.isoformat(),
                "end": e.isoformat(),
                "groups": {group: _labor_group_payload(gg[group]) for group in LABOR_GROUPS},
            }
        )

    groups = {group: _labor_group_payload(g_cur[group]) for group in LABOR_GROUPS}
    prev_groups = {group: _labor_group_payload(g_prev[group]) for group in LABOR_GROUPS}
    people = [_labor_person_payload(p) for p in p_cur]
    people.sort(
        key=lambda x: (
            LABOR_GROUPS.index(x["group"]) if x["group"] in LABOR_GROUPS else 9,
            -x["rows"],
            x["person"],
        )
    )
    daily = [_labor_daily_payload(d) for d in d_cur]
    group_values = list(groups.values())
    total_rows = sum(g["rows"] for g in group_values)
    total_hours = round(sum(g["hours"] for g in group_values), 2)
    total_amount = round(sum(g["amount"] or 0 for g in group_values), 2)
    people_union = set()
    for group in LABOR_GROUPS:
        people_union |= g_cur[group]["people"]
    totals = {
        "people": len(people_union),
        "rows": total_rows,
        "hours": total_hours,
        "amount": total_amount,
        "rate": round(total_rows / total_hours, 1) if total_hours > 0 and total_rows else None,
    }
    for kind in WORK_KINDS:
        totals[kind + "_rows"] = sum(g[kind + "_rows"] for g in group_values)
        totals[kind + "_hours"] = round(sum(g[kind + "_hours"] for g in group_values), 2)
        totals[kind + "_amount"] = round(
            sum(g[kind + "_amount"] or 0 for g in group_values), 2
        )
    totals["pick_check_rows"] = totals["pick_rows"] + totals["check_rows"]
    totals["pick_check_amount"] = round(
        totals["pick_amount"] + totals["check_amount"], 2
    )
    payload = {
        "configured": True,
        "period": period,
        "offset": offset,
        "anchor": anchor_s,
        "with_amount": bool(with_amount),
        "range": {
            "start": cur_start.isoformat(),
            "end": cur_end.isoformat(),
            "clipped_end": cur_clip.isoformat(),
            "prev_start": prev_start.isoformat(),
            "prev_end": prev_end.isoformat(),
            "prev_clipped_end": prev_clip.isoformat(),
            "label": _labor_period_label(cur_start, cur_end, period),
            "prev_label": _labor_period_label(prev_start, prev_end, period),
        },
        "groups": groups,
        "prev": {"groups": prev_groups},
        "totals": totals,
        "people": people,
        "daily": daily,
        "strip": strips,
        "roster": _labor_roster_payload(mapping),
        "ungrouped": {
            "people": len(u_cur["people"]),
            "pick_rows": u_cur.get("pick_rows") or 0,
            "check_rows": u_cur.get("check_rows") or 0,
            "receive_rows": u_cur.get("receive_rows") or 0,
            "putaway_rows": u_cur.get("putaway_rows") or 0,
            "amount": round(u_cur["amount"] / 10000.0, 2),
            "receive_amount": round((u_cur.get("receive_amount") or 0) / 10000.0, 2),
            "putaway_amount": round((u_cur.get("putaway_amount") or 0) / 10000.0, 2),
        },
        "coverage": {
            "days": len(daily),
            "first": daily[0]["date"] if daily else None,
            "last": daily[-1]["date"] if daily else None,
        },
    }
    if not with_amount:
        _labor_hide_amounts(payload)
    return payload


def previous_labor_date(conn, biz_date):
    """该作业日期之前最近一个有作业记录的日期（用于“较上一作业日”）。

    结果按「基准日 + 数据版本」缓存 60 秒：人效页每个“较上一作业日”的 KPI 都会要它。
    """
    key = ("prev_labor_date", biz_date, conn_scope_key(conn), db.get_version(conn))
    return _PREV_DATE_CACHE.get_or_compute(
        key, lambda: _previous_labor_date_uncached(conn, biz_date)
    )


def _previous_labor_date_uncached(conn, biz_date):
    row = conn.execute(
        """
        SELECT MAX(d) AS d FROM (
          SELECT substr(pick_time,1,10) AS d FROM ship_lines
           WHERE pick_time <> '' AND pick_person IS NOT NULL AND pick_person <> ''
             AND substr(pick_time,1,10) < ?
          UNION ALL
          SELECT substr(check_time,1,10) AS d FROM ship_lines
           WHERE check_time <> '' AND check_person IS NOT NULL AND check_person <> ''
             AND substr(check_time,1,10) < ?
        )
        """,
        (biz_date, biz_date),
    ).fetchone()
    return row["d"] if row and row["d"] else None


# ---------------------------------------------------------------- 线路完成情况（预警用）
def route_completion(conn, biz_date, user_id=None, warehouse_code=None):
    """按线路的复核完成率（按行数），预警引擎与看板共用。"""
    gsql, gp = groups_sql(conn, biz_date, user_id, warehouse_code=warehouse_code)
    rows = conn.execute(
        "SELECT COALESCE(route,'未映射') AS route, COUNT(*) AS groups, "
        "COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(checked),0) AS checked "
        "FROM (%s) g GROUP BY route ORDER BY lines DESC" % gsql,
        gp,
    ).fetchall()
    result = []
    for r in rows:
        lines = r["lines"] or 0
        checked = r["checked"] or 0
        result.append(
            {
                "route": r["route"],
                "groups": r["groups"] or 0,
                "lines": lines,
                "checked": checked,
                "remaining": max(0, lines - checked),
                "rate": _ratio(checked, lines),
                "done": lines > 0 and checked >= lines,
            }
        )
    return result


def kpi(conn, biz_date, user_id=None, with_amount=True):
    from backend.domain import rollup

    # 快路径：优先读发运日 KPI 汇总表（按需惰性刷新脏日期）；缺失/异常时回退明细。
    row = rollup.ship_kpi(conn, biz_date)
    if row is None:
        gsql, gp = groups_sql(conn, biz_date, user_id)
        row = conn.execute(
            "SELECT COUNT(*) AS groups, "
            "COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(amount),0) AS amount, "
            "COALESCE(SUM(picked),0) AS picked, COALESCE(SUM(checked),0) AS checked, "
            "COALESCE(SUM(out_lines),0) AS out_lines, "
            "COALESCE(SUM(CASE WHEN out_lines >= lines THEN 1 ELSE 0 END),0) AS ship_groups "
            "FROM (%s) g" % gsql,
            gp,
        ).fetchone()
    waves = registered_waves(conn, biz_date)
    pending_list = pending_waves(conn, biz_date)
    tms = tms_wave_set(conn)
    lines = row["lines"] or 0
    groups = row["groups"] or 0
    out_lines = row["out_lines"] or 0
    result = {
        "groups": groups,
        "lines": lines,
        "picked": row["picked"] or 0,
        "checked": row["checked"] or 0,
        "out": out_lines,
        "out_rate": _ratio(out_lines, lines),
        "picked_rate": _ratio(row["picked"] or 0, lines),
        "checked_rate": _ratio(row["checked"] or 0, lines),
        "ship_groups": row["ship_groups"] or 0,
        "ship_rate": ((row["ship_groups"] or 0) / groups) if groups else 0.0,
        "waves": len(waves),
        "pending_waves": len(pending_list),
        "tms_waves": sum(1 for w in waves if w in tms),
        "tms_rate": (sum(1 for w in waves if w in tms) / len(waves)) if waves else 0.0,
        "pending": max(0, lines - out_lines),
    }
    if with_amount:
        result["amount"] = row["amount"] or 0.0
    return result


def completion_eta(conn, biz_date, user_id=None, role="pick", filters=None, now=None):
    """今日「拣货/复核完成率」卡的预计完成时间。

    用今天首条作业时间到现在的均速估算剩余行数；休息时段不计入已作业时长，
    预计完成时间也会跳过尚未到来的休息时段。只对今天有效，数据太少或已全部
    完成时返回口径化文案。返回 {"eta", "remaining", "rate_per_hour"}。

    均速只统计「当天完成」的行：跨天作业的波次里常有前一天拣完/复核完的行，
    若用全量行的最早时间做起点，隔夜时间会被当成作业时长，均速被压到几十分之一，
    预计完成时间就会被推到次日甚至两天后（超过 48 小时则显示「—」）。
    """
    if role not in ("pick", "check"):
        return None
    if biz_date != db.today_str():
        return None
    moment = now or datetime.now()
    metric = "picked" if role == "pick" else "checked"
    gsql, gp = groups_sql(conn, biz_date, user_id, filters)
    row = conn.execute(
        "SELECT COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(%s),0) AS done "
        "FROM (%s) g" % (metric, gsql),
        gp,
    ).fetchone()
    total = int(row["lines"] or 0)
    done = int(row["done"] or 0)
    remaining = max(0, total - done)
    result = {"eta": "—", "remaining": remaining, "rate_per_hour": None}
    if total <= 0:
        return result
    if remaining <= 0:
        result["eta"] = "已完成"
        return result
    lsql, lp = lines_sql(conn, biz_date, user_id, filters)
    if role == "pick":
        done_cond = "pick_time IS NOT NULL AND pick_time <> ''"
        time_expr = "pick_time"
    else:
        done_cond = ("((check_time IS NOT NULL AND check_time <> '') "
                     "OR (out_time IS NOT NULL AND out_time <> ''))")
        time_expr = "COALESCE(NULLIF(check_time,''), out_time)"
    today_row = conn.execute(
        "SELECT COUNT(*) AS n, MIN(%s) AS t FROM (%s) f "
        "WHERE (%s) AND substr(%s, 1, 10) = ?" % (time_expr, lsql, done_cond, time_expr),
        lp + [biz_date],
    ).fetchone()
    done_today = int(today_row["n"] or 0) if today_row else 0
    started = _parse_dt(today_row["t"]) if today_row and today_row["t"] else None
    if started is None or started > moment or done_today <= 0:
        return result
    breaks = _break_ranges_horizon(conn, biz_date)
    elapsed_min = (moment - started).total_seconds() / 60.0
    worked_min = elapsed_min - _break_overlap_minutes(started, moment, breaks)
    if worked_min < 5:
        return result
    rate_per_min = done_today / worked_min
    result["rate_per_hour"] = round(done_today / (worked_min / 60.0), 1)
    eta_dt = _advance_work_minutes(moment, remaining / rate_per_min, breaks)
    if (eta_dt - moment) > timedelta(hours=48):
        return result
    if eta_dt.date() == moment.date():
        result["eta"] = eta_dt.strftime("%H:%M")
    elif (eta_dt.date() - moment.date()).days == 1:
        result["eta"] = "次日 " + eta_dt.strftime("%H:%M")
    return result


def previous_biz_date(conn, biz_date):
    row = conn.execute(
        "SELECT biz_date FROM wave_registry WHERE deleted_at IS NULL AND biz_date < ? "
        "GROUP BY biz_date ORDER BY biz_date DESC LIMIT 1",
        (biz_date,),
    ).fetchone()
    return row["biz_date"] if row else None


# ---------------------------------------------------------------- 总览
def overview(conn, biz_date, user_id=None, with_amount=True):
    k = kpi(conn, biz_date, user_id, with_amount)
    prev_date = previous_biz_date(conn, biz_date)
    prev = kpi(conn, prev_date, user_id, with_amount) if prev_date else None

    line_sql, params = lines_sql(conn, biz_date, user_id)

    status_rows = conn.execute(
        "SELECT COALESCE(status,'未知') AS label, COUNT(*) AS value FROM (%s) "
        "GROUP BY label ORDER BY value DESC" % line_sql,
        params,
    ).fetchall()

    hour_rows = conn.execute(
        "SELECT substr(pick_time,12,2) AS h, COUNT(*) AS c FROM (%s) "
        "WHERE pick_time IS NOT NULL AND pick_time<>'' GROUP BY h" % line_sql,
        params,
    ).fetchall()
    hour_out = conn.execute(
        "SELECT substr(out_time,12,2) AS h, COUNT(*) AS c FROM (%s) "
        "WHERE out_time IS NOT NULL AND out_time<>'' GROUP BY h" % line_sql,
        params,
    ).fetchall()
    hours = sorted({r["h"] for r in hour_rows if r["h"]} | {r["h"] for r in hour_out if r["h"]})
    pick_map = {r["h"]: r["c"] for r in hour_rows}
    out_map = {r["h"]: r["c"] for r in hour_out}

    route_rows = conn.execute(
        "SELECT COALESCE(route,'未映射') AS label, COUNT(*) AS lines, COALESCE(SUM(amount),0) AS amount "
        "FROM (%s) GROUP BY label ORDER BY lines DESC" % line_sql,
        params,
    ).fetchall()
    zone_rows = conn.execute(
        "SELECT COALESCE(zone,'未映射') AS label, COUNT(*) AS lines, COALESCE(SUM(amount),0) AS amount "
        "FROM (%s) GROUP BY label ORDER BY lines DESC" % line_sql,
        params,
    ).fetchall()

    funnel = [
        {"label": "波次生成", "value": k["lines"]},
        {"label": "已拣货", "value": k["picked"]},
        {"label": "已复核", "value": k["checked"]},
        {"label": "已出库", "value": k["out"]},
    ]

    result = {
        "biz_date": biz_date,
        "kpi": k,
        "prev": prev,
        "prev_date": prev_date,
        "data_range": data_range(conn),
        "status": [{"label": r["label"], "value": r["value"]} for r in status_rows],
        "funnel": funnel,
        "hourly": {
            "categories": hours,
            "series": [
                {"name": "拣货行数", "values": [pick_map.get(h, 0) for h in hours]},
                {"name": "出库行数", "values": [out_map.get(h, 0) for h in hours]},
            ],
        },
        "routes": {
            "categories": [r["label"] for r in route_rows],
            "series": [{"name": "行数", "values": [r["lines"] for r in route_rows]}],
        },
        "zones": {
            "categories": [r["label"] for r in zone_rows],
            "series": [{"name": "行数", "values": [r["lines"] for r in zone_rows]}],
        },
    }
    if with_amount:
        result["routes"]["series"].append(
            {"name": "金额(万元)", "values": [round((r["amount"] or 0) / 10000.0, 2) for r in route_rows]}
        )
        result["zones"]["series"].append(
            {"name": "金额(万元)", "values": [round((r["amount"] or 0) / 10000.0, 2) for r in zone_rows]}
        )
    return result


# ---------------------------------------------------------------- 作业进度
def progress(conn, biz_date, user_id=None, with_amount=True, cutoff="16:00"):
    gsql, gp = groups_sql(conn, biz_date, user_id)

    wave_rows = conn.execute(
        "SELECT wave_no, COUNT(*) AS groups, COALESCE(SUM(lines),0) AS lines, "
        "COALESCE(SUM(amount),0) AS amount, COALESCE(SUM(picked),0) AS picked, "
        "COALESCE(SUM(checked),0) AS checked, COALESCE(SUM(out_lines),0) AS out_lines, "
        "MAX(tms_status) AS tms_status, MAX(tms_carrier) AS tms_carrier, MAX(note) AS note "
        "FROM (%s) g GROUP BY wave_no ORDER BY wave_no" % gsql,
        gp,
    ).fetchall()

    waves = []
    registered = set(registered_waves(conn, biz_date))
    for r in wave_rows:
        waves.append(
            {
                "wave_no": r["wave_no"],
                "groups": r["groups"],
                "lines": r["lines"],
                "amount": round((r["amount"] or 0) / 10000.0, 2) if with_amount else None,
                "picked": r["picked"],
                "checked": r["checked"],
                "out": r["out_lines"],
                "rate": _ratio(r["out_lines"], r["lines"]),
                "done": r["out_lines"] >= r["lines"],
                "tms_status": r["tms_status"],
                "tms_carrier": r["tms_carrier"],
                "note": r["note"],
            }
        )
    seen = {w["wave_no"] for w in waves}
    for wave in registered - seen:
        has_data = wave_has_data(conn, wave)
        waves.append(
            {
                "wave_no": wave,
                "groups": 0,
                "lines": 0,
                "amount": 0.0 if with_amount else None,
                "picked": 0,
                "checked": 0,
                "out": 0,
                "rate": 0.0,
                "done": False,
                "tms_status": None,
                "tms_carrier": None,
                "note": None,
                "empty": True,
                "pending": not has_data,
                "excluded_all": has_data,
            }
        )

    route_rows = conn.execute(
        "SELECT COALESCE(route,'未映射') AS label, COUNT(*) AS groups, COALESCE(SUM(lines),0) AS lines, "
        "COALESCE(SUM(picked),0) AS picked, COALESCE(SUM(checked),0) AS checked, "
        "COALESCE(SUM(out_lines),0) AS out_lines, COALESCE(SUM(amount),0) AS amount "
        "FROM (%s) g GROUP BY label ORDER BY lines DESC" % gsql,
        gp,
    ).fetchall()

    now_str = db.now_str()
    after_cutoff = now_str[11:16] >= cutoff
    alert_rows = conn.execute(
        "SELECT group_no, wave_no, dealer_short, route, zone, lines, out_lines, amount, "
        "tms_status, tms_carrier, wave_time FROM (%s) g "
        "WHERE out_lines < lines ORDER BY (lines - out_lines) DESC LIMIT 50" % gsql,
        gp,
    ).fetchall()

    line_sql, lp = lines_sql(conn, biz_date, user_id)
    timing = conn.execute(
        "SELECT AVG((julianday(out_time) - julianday(wave_time)) * 24.0) AS avg_h, "
        "MAX(out_time) AS last_out, MAX(wave_time) AS last_wave_time "
        "FROM (%s) WHERE out_time IS NOT NULL AND out_time<>'' "
        "AND wave_time IS NOT NULL AND wave_time<>''" % line_sql,
        lp,
    ).fetchone()
    duration_rows = conn.execute(
        "SELECT (julianday(out_time) - julianday(wave_time)) * 24.0 AS h FROM (%s) "
        "WHERE out_time IS NOT NULL AND out_time<>'' "
        "AND wave_time IS NOT NULL AND wave_time<>''" % line_sql,
        lp,
    ).fetchall()
    durations = sorted(r["h"] for r in duration_rows if r["h"] is not None and r["h"] >= 0)
    median_hours = durations[len(durations) // 2] if durations else 0.0

    return {
        "biz_date": biz_date,
        "waves": waves,
        "routes": [
            {
                "label": r["label"],
                "groups": r["groups"],
                "lines": r["lines"],
                "picked": r["picked"],
                "checked": r["checked"],
                "out": r["out_lines"],
                "rate": _ratio(r["out_lines"], r["lines"]),
                "amount": round((r["amount"] or 0) / 10000.0, 2) if with_amount else None,
            }
            for r in route_rows
        ],
        "alerts": [
            {
                "group_no": r["group_no"],
                "wave_no": r["wave_no"],
                "dealer": r["dealer_short"],
                "route": r["route"],
                "zone": r["zone"],
                "lines": r["lines"],
                "out": r["out_lines"],
                "remaining": r["lines"] - r["out_lines"],
                "amount": round((r["amount"] or 0) / 10000.0, 2) if with_amount else None,
                "tms_status": r["tms_status"],
                "tms_carrier": r["tms_carrier"],
                "wave_time": r["wave_time"],
            }
            for r in alert_rows
        ],
        "unfinished": [
            {
                "group_no": r["group_no"],
                "wave_no": r["wave_no"],
                "dealer": r["dealer_short"],
                "route": r["route"],
                "lines": r["lines"],
                "remaining": r["lines"] - r["out_lines"],
                "tms_status": r["tms_status"],
            }
            for r in alert_rows[:20]
        ],
        "timing": {
            "avg_hours": round(timing["avg_h"] or 0, 2),
            "median_hours": round(median_hours, 2),
            "last_out": timing["last_out"],
            "last_wave_time": timing["last_wave_time"],
            "cutoff": cutoff,
            "after_cutoff": after_cutoff,
            "alert_count": len(alert_rows),
        },
        "tms": {
            "registered": len(registered),
            "matched": sum(1 for w in registered if w in tms_wave_set(conn)),
            "unmatched": sorted(w for w in registered if w not in tms_wave_set(conn)),
        },
    }


# ---------------------------------------------------------------- 单量分析
def volume(conn, biz_date, user_id=None, with_amount=True):
    gsql, gp = groups_sql(conn, biz_date, user_id)

    def breakdown(dim):
        rows = conn.execute(
            "SELECT COALESCE(%s,'未映射') AS label, COUNT(*) AS groups, "
            "COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(amount),0) AS amount "
            "FROM (%s) g GROUP BY label ORDER BY lines DESC" % (DIM_EXPR.get(dim, dim), gsql),
            gp,
        ).fetchall()
        series = [{"name": "行数", "values": [r["lines"] for r in rows]}]
        if with_amount:
            series.append(
                {"name": "金额(万元)", "values": [round((r["amount"] or 0) / 10000.0, 2) for r in rows]}
            )
        return {
            "categories": [r["label"] for r in rows],
            "series": series,
            "groups": [r["groups"] for r in rows],
        }

    detail_rows = conn.execute(
        "SELECT group_no, wave_no, dealer_short, route, zone, region, doc_type, lines, amount, "
        "picked, checked, out_lines, tms_status FROM (%s) g "
        "ORDER BY lines DESC LIMIT 300" % gsql,
        gp,
    ).fetchall()

    totals = conn.execute(
        "SELECT COUNT(*) AS groups, COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(amount),0) AS amount "
        "FROM (%s) g" % gsql,
        gp,
    ).fetchone()

    return {
        "biz_date": biz_date,
        "totals": {
            "groups": totals["groups"],
            "lines": totals["lines"],
            "amount": round((totals["amount"] or 0) / 10000.0, 2) if with_amount else None,
        },
        "by_route": breakdown("route"),
        "by_zone": breakdown("zone"),
        "by_region": breakdown("region"),
        "by_doc_type": breakdown("doc_type"),
        "top_dealers": breakdown("dealer"),
        "detail": [
            {
                "group_no": r["group_no"],
                "wave_no": r["wave_no"],
                "dealer": r["dealer_short"],
                "route": r["route"],
                "zone": r["zone"],
                "region": r["region"],
                "doc_type": r["doc_type"],
                "lines": r["lines"],
                "amount": round((r["amount"] or 0) / 10000.0, 2) if with_amount else None,
                "progress": _ratio(r["out_lines"], r["lines"]),
                "tms_status": r["tms_status"],
            }
            for r in detail_rows
        ],
    }


def orders_page(conn, biz_date, user_id=None, with_amount=True, q="", route="", zone="",
                page=1, size=50):
    gsql, gp = groups_sql(conn, biz_date, user_id)
    conds = []
    params = list(gp)
    if q:
        conds.append("(group_no LIKE ? OR dealer_short LIKE ? OR wave_no LIKE ?)")
        like = "%" + q + "%"
        params.extend([like, like, like])
    if route:
        conds.append("COALESCE(route,'未映射') = ?")
        params.append(route)
    if zone:
        conds.append("COALESCE(zone,'未映射') = ?")
        params.append(zone)
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    total = conn.execute("SELECT COUNT(*) AS c FROM (%s) g%s" % (gsql, where), params).fetchone()["c"]
    size = max(1, min(int(size or 50), 500))
    page = max(1, int(page or 1))
    rows = conn.execute(
        "SELECT group_no, wave_no, dealer_short, route, zone, region, doc_type, lines, amount, "
        "picked, checked, out_lines, tms_status FROM (%s) g%s ORDER BY lines DESC LIMIT ? OFFSET ?"
        % (gsql, where),
        params + [size, (page - 1) * size],
    ).fetchall()
    return {
        "total": total,
        "page": page,
        "size": size,
        "rows": [
            {
                "group_no": r["group_no"],
                "wave_no": r["wave_no"],
                "dealer": r["dealer_short"],
                "route": r["route"],
                "zone": r["zone"],
                "region": r["region"],
                "doc_type": r["doc_type"],
                "lines": r["lines"],
                "amount": round((r["amount"] or 0) / 10000.0, 2) if with_amount else None,
                "picked": r["picked"],
                "checked": r["checked"],
                "out": r["out_lines"],
                "progress": _ratio(r["out_lines"], r["lines"]),
                "tms_status": r["tms_status"],
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------- 订单组台账
def archive_meta(conn, biz_date):
    row = conn.execute(
        "SELECT MAX(archived_at) AS ts, COUNT(*) AS n FROM daily_archive WHERE biz_date=?",
        (biz_date,),
    ).fetchone()
    return {"archived_at": row["ts"], "archived_rows": row["n"] or 0}


def group_label(group_no):
    """订单组号的展示文案：导出没填组号的行按 wms 单号成组，显示为"未编号"。"""
    text = str(group_no or "")
    if text.startswith("NOGROUP-"):
        return "未编号（%s）" % text[len("NOGROUP-"):]
    return text


ERP_RANK_LABEL = {3: "回传ERP失败", 2: "未回传ERP", 1: "回传ERP成功", 0: "未记录"}


def _wave_filter(wave, column="g.wave_no"):
    """把「WAVE-A,WAVE-B」拆成精确 IN 条件；空值表示不过滤。

    页面下拉给的是精确波次号，多选时用逗号拼接。改成精确匹配后，
    选 WAVE-AAA 不会再误带出 WAVE-AAA2；模糊搜索仍可用关键字 q。
    """
    parts = []
    seen = set()
    for token in str(wave or "").split(","):
        token = token.strip()
        if token and token not in seen:
            seen.add(token)
            parts.append(token)
    if not parts:
        return "", []
    return "%s IN (%s)" % (column, ", ".join("?" for _ in parts)), parts


def order_groups(conn, biz_date, user_id=None, with_amount=True, mode="live",
                 wave="", route="", region="", q="", included="all",
                 sort="reg", page=1, size=100, erp=None, warehouse_code=None):
    """订单组台账：字段与现行《单据登记表》一致，默认按波次登记顺序。"""
    try:
        size = int(size or 100)
    except (TypeError, ValueError):
        size = 100
    size = max(1, min(size, 1000))
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1
    offset = (page - 1) * size

    if mode == "archive":
        return _order_groups_archive(
            conn, biz_date, with_amount, wave, route, region, q, included,
            sort, page, size, offset,
        )

    gsql, gp = groups_sql(conn, biz_date, user_id, include_excluded=True,
                          warehouse_code=warehouse_code)
    # 表格筛选与 KPI 筛选分开：KPI 始终按「已登记口径」统计，不受 included 视图筛选影响。
    filter_conds, filter_params = [], []
    wave_cond, wave_params = _wave_filter(wave, "g.wave_no")
    if wave_cond:
        filter_conds.append(wave_cond)
        filter_params.extend(wave_params)
    route_values = _multi_values(route)
    if route_values:
        filter_conds.append(
            "COALESCE(g.route,'未映射') IN (%s)" % ",".join("?" * len(route_values))
        )
        filter_params.extend(route_values)
    elif route:
        filter_conds.append("COALESCE(g.route,'未映射') LIKE ?")
        filter_params.append("%" + str(route).strip() + "%")
    region_values = _multi_values(region)
    if region_values:
        filter_conds.append(
            "COALESCE(g.region,'未映射') IN (%s)" % ",".join("?" * len(region_values))
        )
        filter_params.extend(region_values)
    elif region:
        filter_conds.append("COALESCE(g.region,'未映射') LIKE ?")
        filter_params.append("%" + str(region).strip() + "%")
    if q:
        filter_conds.append("(g.group_no LIKE ? OR g.dealer_short LIKE ? OR g.wave_no LIKE ?)")
        like = "%" + q + "%"
        filter_params.extend([like, like, like])
    if erp == "failed":
        filter_conds.append("COALESCE(g.erp_rank,0) >= 3")
    elif erp == "missing":
        filter_conds.append("COALESCE(g.erp_rank,0) = 2")

    table_conds = list(filter_conds)
    table_params = list(gp) + filter_params
    if str(included) in ("1", "0"):
        table_conds.append("COALESCE(g.include_flag,1) = ?")
        table_params.append(int(included))
    where = (" WHERE " + " AND ".join(table_conds)) if table_conds else ""
    base = "SELECT * FROM (%s) g%s" % (gsql, where)
    total = conn.execute("SELECT COUNT(*) AS c FROM (%s) t" % base, table_params).fetchone()["c"]
    order = "COALESCE(wave_reg_id, 999999), lines DESC, group_no" if sort != "wave" else "wave_no, lines DESC, group_no"
    rows = conn.execute(
        "%s ORDER BY %s LIMIT ? OFFSET ?" % (base, order), table_params + [size, offset]
    ).fetchall()

    summary_conds = filter_conds + ["COALESCE(g.include_flag,1) = 1"]
    summary_base = "SELECT * FROM (%s) g WHERE %s" % (gsql, " AND ".join(summary_conds))
    summary_params = list(gp) + filter_params
    summary_total = conn.execute(
        "SELECT COUNT(*) AS c FROM (%s) t" % summary_base, summary_params
    ).fetchone()["c"]
    agg = conn.execute(
        "SELECT COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(amount),0) AS amount "
        "FROM (%s) t" % summary_base, summary_params,
    ).fetchone()

    items = []
    for idx, r in enumerate(rows):
        items.append(
            {
                "seq": offset + idx + 1,
                "group_no": r["group_no"],
                "group_no_label": group_label(r["group_no"]),
                "warehouse_code": r["warehouse_code"],
                "dealer": r["dealer_short"],
                "lines": r["lines"],
                "amount": round(float(r["amount"] or 0), 2) if with_amount else None,
                "zone": r["zone"],
                "doc_type": r["doc_type"],
                "freight_free": r["freight_free"],
                "region": r["region"],
                "route": r["route"],
                "wave_no": r["wave_no"],
                "tms_status": r["tms_status"],
                "assignee": r["assignee"],
                "note": r["group_note"],
                "included": int(r["include_flag"]) if r["include_flag"] is not None else 1,
                "dealer_override": r["dealer_override"],
                "lines_override": r["lines_override"],
                "amount_override": (float(r["amount_override"]) if with_amount else None)
                if r["amount_override"] is not None else None,
                "progress": _ratio(r["out_lines"], r["lines"]),
                "erp_status": ERP_RANK_LABEL.get(int(r["erp_rank"] or 0), "未记录"),
                "erp_message": r["erp_message"],
                "erp_time": r["erp_time"],
                "erp_required": r["erp_required"],
                "erp_failed_lines": r["erp_failed_lines"] or 0,
                "erp_missing_lines": r["erp_missing_lines"] or 0,
            }
        )
    meta = archive_meta(conn, biz_date)
    return {
        "mode": "live",
        "biz_date": biz_date,
        "total": total,
        "page": page,
        "size": size,
        "summary": {
            "groups": summary_total,
            "lines": agg["lines"] or 0,
            "amount": round(float(agg["amount"] or 0), 2) if with_amount else None,
        },
        "rows": items,
        "archived_at": meta["archived_at"],
        "archive_rows": meta["archived_rows"],
    }


def erp_detail(conn, biz_date, user_id=None, status="failed", with_amount=True, limit=300):
    """回传失败 / 未回传的订单组明细，列与「订单组登记」一致 + ERP 状态/信息。"""
    status = "missing" if status == "missing" else "failed"
    try:
        size = max(1, min(int(limit or 300), 500))
    except (TypeError, ValueError):
        size = 300
    data = order_groups(
        conn, biz_date, user_id, with_amount, mode="live", erp=status,
        sort="reg", page=1, size=size,
    )
    rows = []
    for item in data.get("rows") or []:
        rows.append(
            {
                "seq": item["seq"],
                "group_no": item.get("group_no_label") or item["group_no"],
                "dealer": item["dealer"],
                "lines": item["lines"],
                "amount": item["amount"],
                "zone": item["zone"],
                "doc_type": item["doc_type"],
                "freight_free": item["freight_free"],
                "region": item["region"],
                "route": item["route"],
                "wave_no": item["wave_no"],
                "tms_status": item["tms_status"],
                "assignee": item["assignee"],
                "erp_status": item["erp_status"],
                "erp_lines": item["erp_failed_lines"] if status == "failed" else item["erp_missing_lines"],
                "erp_message": item["erp_message"],
                "erp_time": item["erp_time"],
            }
        )
    return {
        "total": data.get("total") or 0,
        "rows": rows,
        "summary": data.get("summary") or {},
        "status": status,
    }


def _order_groups_archive(conn, biz_date, with_amount, wave, route, region, q,
                          included, sort, page, size, offset):
    filter_conds = ["biz_date = ?"]
    filter_params = [biz_date]
    wave_cond, wave_params = _wave_filter(wave, "wave_no")
    if wave_cond:
        filter_conds.append(wave_cond)
        filter_params.extend(wave_params)
    route_values = _multi_values(route)
    if route_values:
        filter_conds.append(
            "COALESCE(route,'未映射') IN (%s)" % ",".join("?" * len(route_values))
        )
        filter_params.extend(route_values)
    elif route:
        filter_conds.append("COALESCE(route,'未映射') LIKE ?")
        filter_params.append("%" + str(route).strip() + "%")
    region_values = _multi_values(region)
    if region_values:
        filter_conds.append(
            "COALESCE(region,'未映射') IN (%s)" % ",".join("?" * len(region_values))
        )
        filter_params.extend(region_values)
    elif region:
        filter_conds.append("COALESCE(region,'未映射') LIKE ?")
        filter_params.append("%" + str(region).strip() + "%")
    if q:
        filter_conds.append("(group_no LIKE ? OR dealer_short LIKE ? OR wave_no LIKE ?)")
        like = "%" + q + "%"
        filter_params.extend([like, like, like])
    table_conds = list(filter_conds)
    table_params = list(filter_params)
    if str(included) in ("1", "0"):
        table_conds.append("included = ?")
        table_params.append(int(included))
    where = " WHERE " + " AND ".join(table_conds)
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM daily_archive" + where, table_params
    ).fetchone()["c"]
    order = "seq" if sort != "wave" else "wave_no, seq"
    rows = conn.execute(
        "SELECT * FROM daily_archive" + where + " ORDER BY %s LIMIT ? OFFSET ?" % order,
        table_params + [size, offset],
    ).fetchall()

    summary_where = " WHERE " + " AND ".join(
        filter_conds + ["COALESCE(included,1) = 1"]
    )
    summary_total = conn.execute(
        "SELECT COUNT(*) AS c FROM daily_archive" + summary_where, filter_params
    ).fetchone()["c"]
    agg = conn.execute(
        "SELECT COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(amount),0) AS amount "
        "FROM daily_archive" + summary_where, filter_params,
    ).fetchone()
    items = []
    for idx, r in enumerate(rows):
        items.append(
            {
                "seq": r["seq"] if r["seq"] else offset + idx + 1,
                "group_no": r["group_no"],
                "group_no_label": group_label(r["group_no"]),
                "dealer": r["dealer_short"],
                "lines": r["lines"],
                "amount": round(float(r["amount"] or 0), 2) if with_amount else None,
                "zone": r["zone"],
                "doc_type": r["doc_type"],
                "freight_free": r["freight_free"],
                "region": r["region"],
                "route": r["route"],
                "wave_no": r["wave_no"],
                "tms_status": r["tms_status"],
                "assignee": r["assignee"],
                "note": r["note"],
                "included": int(r["included"] if r["included"] is not None else 1),
                "progress": 0.0,
            }
        )
    meta = archive_meta(conn, biz_date)
    return {
        "mode": "archive",
        "biz_date": biz_date,
        "total": total,
        "page": page,
        "size": size,
        "summary": {
            "groups": summary_total,
            "lines": agg["lines"] or 0,
            "amount": round(float(agg["amount"] or 0), 2) if with_amount else None,
        },
        "rows": items,
        "archived_at": meta["archived_at"],
        "archive_rows": meta["archived_rows"],
    }


# ---------------------------------------------------------------- 趋势
def trend(conn, days=30):
    rows = conn.execute(
        "SELECT biz_date, groups, lines, amount, waves, out_rate, ship_rate "
        "FROM daily_snapshot ORDER BY biz_date DESC LIMIT ?",
        (max(1, min(int(days or 30), 365)),),
    ).fetchall()
    rows = list(reversed(rows))
    return {
        "dates": [r["biz_date"] for r in rows],
        "groups": [r["groups"] for r in rows],
        "lines": [r["lines"] for r in rows],
        "amount": [round((r["amount"] or 0) / 10000.0, 2) for r in rows],
        "waves": [r["waves"] for r in rows],
        "out_rate": [r["out_rate"] for r in rows],
        "ship_rate": [r["ship_rate"] for r in rows],
    }


REBUILD_WINDOW_DAYS = 45


def _settled_snapshot_dates(conn):
    """已日结（finalized）的业务日：原始行可能已冷归档清理，快照不得再重算。"""
    try:
        rows = conn.execute(
            "SELECT DISTINCT biz_date FROM settle_state WHERE status='finalized'"
        ).fetchall()
    except Exception:  # noqa: BLE001 - 结算表尚未建立（M4）时全部视为未日结
        return set()
    return {r["biz_date"] for r in rows if r["biz_date"]}


def rebuild_snapshots(conn, window_days=None, biz_dates=None):
    """只刷新热窗口内、尚未日结的业务日快照（M2：避免 DELETE 旧原始行后被重算成 0/残值）。
    传入 biz_dates 时仅重算指定日期（仍跳过已日结日期），避免单日写操作触发全窗口重算。"""
    settled = _settled_snapshot_dates(conn)
    if biz_dates is not None:
        dates = sorted({str(d).strip() for d in biz_dates if d and str(d).strip() not in settled})
    else:
        try:
            days = int(window_days or REBUILD_WINDOW_DAYS)
        except (TypeError, ValueError):
            days = REBUILD_WINDOW_DAYS
        cutoff = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
        dates = [
            r["biz_date"]
            for r in conn.execute(
                "SELECT DISTINCT biz_date FROM wave_registry WHERE deleted_at IS NULL ORDER BY biz_date"
            )
            if r["biz_date"] and r["biz_date"] >= cutoff and r["biz_date"] not in settled
        ]
    for biz_date in dates:
        k = kpi(conn, biz_date, None, True)
        conn.execute(
            "INSERT INTO daily_snapshot(biz_date, groups, lines, amount, waves, out_rate, ship_rate, payload, built_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(biz_date) DO UPDATE SET "
            "groups=excluded.groups, lines=excluded.lines, amount=excluded.amount, waves=excluded.waves, "
            "out_rate=excluded.out_rate, ship_rate=excluded.ship_rate, payload=excluded.payload, "
            "built_at=excluded.built_at",
            (
                biz_date, k["groups"], k["lines"], k["amount"], k["waves"],
                k["out_rate"], k["ship_rate"], json.dumps(k, ensure_ascii=False), db.now_str(),
            ),
        )
    return dates


_SNAP_LOCK = threading.Lock()
_SNAP_PENDING_DATES = set()
_SNAP_ALL = False
_SNAP_TIMER = None
_SNAP_DONE = threading.Event()
_SNAP_DONE.set()


def _run_scheduled_snapshots():
    global _SNAP_ALL, _SNAP_TIMER
    with _SNAP_LOCK:
        dates = None if _SNAP_ALL else sorted(_SNAP_PENDING_DATES)
        _SNAP_PENDING_DATES.clear()
        _SNAP_ALL = False
        _SNAP_TIMER = None
    conn = None
    try:
        conn = db.connect()
        rebuild_snapshots(conn, biz_dates=dates)
        conn.commit()
    except Exception:  # noqa: BLE001 - 后台快照刷新失败不阻断主请求
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        with _SNAP_LOCK:
            if not _SNAP_PENDING_DATES and not _SNAP_ALL and _SNAP_TIMER is None:
                _SNAP_DONE.set()


def schedule_rebuild_snapshots(biz_dates=None, delay=0.3):
    """防抖合并并异步刷新每日快照，避免波次/订单组写接口同步重算阻塞写锁。"""
    global _SNAP_ALL, _SNAP_TIMER
    with _SNAP_LOCK:
        if biz_dates is None:
            _SNAP_ALL = True
        else:
            for d in biz_dates:
                if d:
                    _SNAP_PENDING_DATES.add(str(d).strip())
        _SNAP_DONE.clear()
        if _SNAP_TIMER is not None:
            _SNAP_TIMER.cancel()
        timer = threading.Timer(max(0.01, float(delay)), _run_scheduled_snapshots)
        timer.daemon = True
        _SNAP_TIMER = timer
        timer.start()


def wait_scheduled_snapshots(timeout=5.0):
    """等待当前排队的异步快照刷新完成（供测试与平滑退出使用）。"""
    return _SNAP_DONE.wait(timeout)


# ---------------------------------------------------------------- 单量表矩阵
ZONE_ORDER = ["A/Q", "A", "Q", "B", "C", "D", "E", "F"]


def _zone_sort_key(zone):
    try:
        return (ZONE_ORDER.index(zone), "")
    except ValueError:
        return (len(ZONE_ORDER), zone or "")


def summary_matrix(conn, biz_date, user_id=None, with_amount=True):
    """承运商/线路 × 库区 的交叉表，用于打印版单量表与导出。"""
    gsql, gp = groups_sql(conn, biz_date, user_id)
    rows = conn.execute(
        "SELECT COALESCE(route,'未映射') AS route, COALESCE(zone,'未映射') AS zone, "
        "COALESCE(SUM(lines),0) AS lines, COALESCE(SUM(amount),0) AS amount, COUNT(*) AS groups "
        "FROM (%s) g GROUP BY route, zone" % gsql,
        gp,
    ).fetchall()
    zmap = zone_name_map(conn)
    rows = [
        {**dict(r), "zone": zone_display(r["zone"], zmap)}
        for r in rows
    ]

    zones = sorted({r["zone"] for r in rows}, key=_zone_sort_key)
    by_route = {}
    zone_totals = {z: {"lines": 0, "amount": 0.0} for z in zones}
    grand = {"lines": 0, "amount": 0.0, "groups": 0}
    for r in rows:
        item = by_route.setdefault(
            r["route"], {"label": r["route"], "lines": 0, "amount": 0.0, "groups": 0, "cells": {}}
        )
        lines = r["lines"] or 0
        amount = r["amount"] or 0.0
        item["lines"] += lines
        item["amount"] += amount
        item["groups"] += r["groups"] or 0
        item["cells"][r["zone"]] = {"lines": lines, "amount": amount}
        zone_totals[r["zone"]]["lines"] += lines
        zone_totals[r["zone"]]["amount"] += amount
        grand["lines"] += lines
        grand["amount"] += amount
        grand["groups"] += r["groups"] or 0

    routes = sorted(by_route.values(), key=lambda item: -item["lines"])
    for item in routes:
        item["amount"] = round(item["amount"] / 10000.0, 2) if with_amount else None
        for cell in item["cells"].values():
            cell["amount"] = round(cell["amount"] / 10000.0, 2) if with_amount else None
    return {
        "biz_date": biz_date,
        "routes": routes,
        "zones": zones,
        "zone_totals": {
            z: {
                "lines": v["lines"],
                "amount": round(v["amount"] / 10000.0, 2) if with_amount else None,
            }
            for z, v in zone_totals.items()
        },
        "totals": {
            "lines": grand["lines"],
            "groups": grand["groups"],
            "amount": round(grand["amount"] / 10000.0, 2) if with_amount else None,
        },
        "with_amount": with_amount,
    }


# ---------------------------------------------------------------- 汇总包
def dashboard_bundle(conn, biz_date, user_id, with_amount=True):
    """一次返回总览 + 状态分布（用于 CLI 复算与总览页）。"""
    data = overview(conn, biz_date, user_id, with_amount)
    data["status"] = data["status"]
    return data


def biz_dates(conn):
    """日期选择器用的日期清单：今天 + 已登记 + 已存档 + 有发运数据的日期，倒序。

    关键点：即使今天还没登记，也要出现在列表里——否则用户只能选到"上次登记的日期"，
    新一天的登记会全部记到旧日期上（历史 bug）。
    """
    today = db.today_str()
    bucket = {}

    def slot(day):
        return bucket.setdefault(
            day, {"biz_date": day, "waves": 0, "rows": 0, "archived": False,
                  "data_lines": 0, "labor_rows": 0, "labor_archived": False}
        )

    for r in conn.execute(
        "SELECT biz_date, COUNT(*) AS n FROM wave_registry WHERE deleted_at IS NULL GROUP BY biz_date"
    ):
        slot(r["biz_date"])["waves"] = r["n"]
    for r in conn.execute(
        "SELECT biz_date, COUNT(*) AS n FROM wave_registry WHERE deleted_at IS NOT NULL GROUP BY biz_date"
    ):
        # 只保留"有登记过但已全删"的痕迹，避免日期里出现毫无意义的空档
        slot(r["biz_date"])
    for r in conn.execute("SELECT biz_date, COUNT(*) AS n FROM daily_archive GROUP BY biz_date"):
        slot(r["biz_date"])["archived"] = True
    for r in conn.execute(
        "SELECT order_date AS d, COUNT(*) AS n FROM ship_lines "
        "WHERE order_date IS NOT NULL GROUP BY order_date"
    ):
        slot(r["d"])["data_lines"] = r["n"]
    # 人工作业量的日期锚点是"作业时间"，单独补进日期清单
    for r in conn.execute(
        "SELECT substr(pick_time,1,10) AS d, COUNT(*) AS n FROM ship_lines "
        "WHERE pick_time <> '' AND pick_person IS NOT NULL AND pick_person <> '' GROUP BY d"
    ):
        if r["d"]:
            slot(r["d"])["labor_rows"] += r["n"] or 0
    for r in conn.execute(
        "SELECT substr(check_time,1,10) AS d, COUNT(*) AS n FROM ship_lines "
        "WHERE check_time <> '' AND check_person IS NOT NULL AND check_person <> '' GROUP BY d"
    ):
        if r["d"]:
            slot(r["d"])["labor_rows"] += r["n"] or 0
    for r in conn.execute("SELECT biz_date, COUNT(*) AS n FROM labor_archive GROUP BY biz_date"):
        slot(r["biz_date"])["labor_archived"] = True
    slot(today)

    result = []
    for day in sorted(bucket, reverse=True):
        item = bucket[day]
        item["is_today"] = day == today
        result.append(item)
    return result


def default_biz_date(conn):
    """默认业务日 = 系统当天。

    登记必须落到"今天"，而不是"上一次登记的那天"——否则跨天时新登记会串到昨天。
    想回看历史，用顶部的业务日期选择器；列表里同时包含今天、已登记、已存档和有数据的日期。
    """
    return db.today_str()


# ---------------------------------------------------------------- 单量分析周期
def _as_date(value):
    from datetime import datetime as _dt
    return _dt.strptime(str(value or ""), "%Y-%m-%d").date()


def _shift_year(day, years=-1):
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def volume_ranges(anchor, period="today"):
    """返回当前周期、环比周期、同比周期的日期范围。"""
    from datetime import timedelta
    day = _as_date(anchor)
    period = period if period in ("today", "week", "month", "quarter") else "today"
    if period == "today":
        start = end = day
        prev_start = prev_end = day - timedelta(days=1)
        yoy_start = yoy_end = _shift_year(day)
    elif period == "week":
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=6)
        prev_start, prev_end = start - timedelta(days=7), end - timedelta(days=7)
        yoy_start, yoy_end = _shift_year(start), _shift_year(end)
    elif period == "month":
        start = day.replace(day=1)
        if start.month == 12:
            nxt = start.replace(year=start.year + 1, month=1, day=1)
        else:
            nxt = start.replace(month=start.month + 1, day=1)
        end = nxt - timedelta(days=1)
        prev_end = start - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
        yoy_start = _shift_year(start)
        yoy_end = _shift_year(end)
    else:
        q = (day.month - 1) // 3
        start = day.replace(month=q * 3 + 1, day=1)
        if q == 3:
            nxt = start.replace(year=start.year + 1, month=1, day=1)
        else:
            nxt = start.replace(month=start.month + 3, day=1)
        end = nxt - timedelta(days=1)
        prev_end = start - timedelta(days=1)
        prev_start = prev_end.replace(month=((prev_end.month - 1) // 3) * 3 + 1, day=1)
        yoy_start = _shift_year(start)
        yoy_end = _shift_year(end)
    return {
        "period": period,
        "start": start.isoformat(), "end": end.isoformat(),
        "prev_start": prev_start.isoformat(), "prev_end": prev_end.isoformat(),
        "yoy_start": yoy_start.isoformat(), "yoy_end": yoy_end.isoformat(),
    }


def _period_base(conn, start, end, user_id):
    params = [start, start, start, end]
    conds = ["f.order_date BETWEEN ? AND ?"]
    # range 条件参数已经放在 base 的占位符中；scope 条件追加
    params = [start, start, start, end]  # wave / override 用锚点，range 用起止
    conds = ["1=1"]
    conds.extend(_scope_conds(conn, user_id, {}, params, include_excluded=True))
    sql = "SELECT f.* FROM (%s) f" % BASE_DAY.replace("WHERE s.order_date = ?", "WHERE s.order_date BETWEEN ? AND ?")
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return sql, params


def _period_totals(conn, start, end, user_id, with_amount=True):
    base, params = _period_base(conn, start, end, user_id)
    row = conn.execute(
        "SELECT COUNT(*) AS lines, COUNT(DISTINCT CASE WHEN COALESCE(TRIM(group_no_raw),'') <> '' "
        "THEN group_no END) AS groups, COALESCE(SUM(amount),0) AS amount FROM (%s) f" % base,
        params,
    ).fetchone()
    return {
        "lines": int(row["lines"] or 0),
        "groups": int(row["groups"] or 0),
        "amount": round((row["amount"] or 0) / 10000.0, 2) if with_amount else None,
    }


def _period_breakdown(conn, start, end, user_id, dim):
    base, params = _period_base(conn, start, end, user_id)
    expr = DIM_EXPR.get(dim, dim)
    rows = conn.execute(
        "SELECT COALESCE(%s,'未映射') AS label, COUNT(*) AS lines, "
        "COUNT(DISTINCT CASE WHEN COALESCE(TRIM(group_no_raw),'') <> '' THEN group_no END) AS groups, "
        "COALESCE(SUM(amount),0) AS amount FROM (%s) f GROUP BY label ORDER BY lines DESC" % (expr, base),
        params,
    ).fetchall()
    return {
        r["label"]: {
            "lines": int(r["lines"] or 0),
            "groups": int(r["groups"] or 0),
            "amount": round((r["amount"] or 0) / 10000.0, 2),
        }
        for r in rows
    }


def volume_period(conn, anchor, period="today", user_id=None, with_amount=True):
    ranges = volume_ranges(anchor, period)
    current = _period_totals(conn, ranges["start"], ranges["end"], user_id, with_amount)
    prev = _period_totals(conn, ranges["prev_start"], ranges["prev_end"], user_id, with_amount)
    yoy = _period_totals(conn, ranges["yoy_start"], ranges["yoy_end"], user_id, with_amount)
    dims = ["route", "zone", "region", "doc_type", "dealer"]
    zmap = zone_name_map(conn)
    breakdowns = {}
    for dim in dims:
        cur = _period_breakdown(conn, ranges["start"], ranges["end"], user_id, dim)
        old = _period_breakdown(conn, ranges["prev_start"], ranges["prev_end"], user_id, dim)
        year = _period_breakdown(conn, ranges["yoy_start"], ranges["yoy_end"], user_id, dim)
        labels = sorted(set(cur) | set(old) | set(year), key=lambda k: -(cur.get(k, {}).get("lines", 0)))
        breakdowns[dim] = [
            {
                "label": zone_display(label, zmap) if dim == "zone" else label,
                "lines": cur.get(label, {}).get("lines", 0),
                "groups": cur.get(label, {}).get("groups", 0),
                "amount": cur.get(label, {}).get("amount", 0),
                "prev_lines": old.get(label, {}).get("lines", 0),
                "prev_amount": old.get(label, {}).get("amount", 0),
                "yoy_lines": year.get(label, {}).get("lines", 0),
                "yoy_amount": year.get(label, {}).get("amount", 0),
            }
            for label in labels
        ]
    base, params = _period_base(conn, ranges["start"], ranges["end"], user_id)
    detail = conn.execute(
        "SELECT group_no, MAX(wave_no) AS wave_no, MAX(dealer_short) AS dealer_short, "
        "MAX(route) AS route, MAX(zone) AS zone, MAX(region) AS region, MAX(doc_type) AS doc_type, "
        "COUNT(*) AS lines, COALESCE(SUM(amount),0) AS amount FROM (%s) f "
        "WHERE COALESCE(TRIM(group_no_raw),'') <> '' GROUP BY group_no "
        "ORDER BY lines DESC LIMIT 300" % base,
        params,
    ).fetchall()
    return {
        "range": ranges,
        "totals": current,
        "prev": prev,
        "yoy": yoy,
        "breakdowns": breakdowns,
        "detail": [
            {
                "group_no": r["group_no"], "wave_no": r["wave_no"],
                "dealer": r["dealer_short"], "route": r["route"],
                "zone": zone_display(r["zone"], zmap),
                "region": r["region"], "doc_type": r["doc_type"],
                "lines": int(r["lines"] or 0),
                "amount": round((r["amount"] or 0) / 10000.0, 2) if with_amount else None,
            }
            for r in detail
        ],
        "with_amount": with_amount,
    }
