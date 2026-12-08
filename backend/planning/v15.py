# -*- coding: utf-8 -*-
"""V1.5 预测版计划：用 forecast.py 的需求预测 + 安全库存生成调拨建议。

V1.0 的公式与口径保持不动；本模块只新增 plan_version='v1.5' 的批次。
"""
import calendar
import json
import math

from backend.core import db
from backend.planning import engine, forecast, parsers, sources

DC_WAREHOUSES = ("电商总仓", "生态总仓", "生态空港仓")

#: plan_line 的 52 个业务列（不含自增 id）。
LINE_COLUMNS = [
    "run_id", "warehouse", "part_code", "part_name",
    "m1", "m2", "m3", "m4", "m5", "m6",
    "i_order", "j_avg", "k_sub", "l_count", "m_nat_count", "n_nat_qty",
    "o_hb", "p_hd", "q_hn", "r_ec", "s_ec_shop", "t_air",
    "u_intransit", "v_bo", "w_dealer", "x_months", "y_std", "z_std",
    "aa_suggest", "ab_final", "ac_pack", "ad_cartons", "ae_volume",
    "af_volume_total", "ag_no_transfer", "ah_prev", "ai_prev_stock",
    "aj_prev_count", "ak_price", "al_gap", "am_avg", "an_amount",
    "j6_avg", "current_est",
    "forecast_demand", "safety_stock", "target_stock",
    "forecast_method", "forecast_wape", "demand_class",
    "alloc_priority", "dc_source", "network_gap", "reason_code",
]


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _param(params, key, default):
    value = params.get(key)
    return default if value is None or value == "" else value


def compute_run(conn, run, config, progress=None):
    run = dict(run)
    run_id = run["id"]
    period = run["period"]
    warehouse = run["warehouse"] or "华南分仓"
    months = engine.months_before(period, 6)
    nat_months = engine.months_before(period, 3)

    paths = engine.run_sources(conn, run_id)
    for kind in ("asn", "stock", "orders", "supply", "price"):
        engine._require(paths, kind)

    engine._progress(progress, 2, "读取源文件")
    asn, _, _ = parsers.parse_asn(engine._require(paths, "asn"))
    stock, _, _ = parsers.parse_stock(engine._require(paths, "stock"))
    orders = parsers.parse_orders(engine._require(paths, "orders"))
    engine._progress(progress, 15, "读取缓存与历史面板")

    cache = engine.load_cache(conn)
    if not cache["derived_no_transfer"]:
        engine.refresh_no_transfer(conn, engine._require(paths, "supply"), engine._require(paths, "price"))
        cache = engine.load_cache(conn)
    engine.ensure_sales_panel(conn, config, months + nat_months + ["2000-01"], warehouse, progress)

    sales = engine._sales_map(conn, warehouse, months)
    national, national_count = engine._national_map(conn, nat_months)
    params = cache["params"]
    service_level = _float(_param(params, "service_level", 0.95), 0.95)
    lead_time = _float(_param(params, "lead_time_days", 7), 7)
    review = _float(_param(params, "review_period_days", 3), 3)
    max_ratio = _float(_param(params, "max_transfer_ratio", 1.5), 1.5)
    pack_rule = _param(params, "pack_rule", "transfer_first")
    demand_mode = (_param(params, "demand_mode", "blend_current") or "blend_current").strip()
    current_weight = max(0.0, min(0.5, _float(_param(params, "current_weight", 0.2), 0.2)))
    cap_ratio = max(1.0, min(3.0, _float(_param(params, "current_cap_ratio", 1.5), 1.5)))

    fmap = forecast.forecast_map(conn, period, warehouse, source="ml") or {}
    if not fmap:
        engine._progress(progress, 22, "生成 %s 的统计预测" % warehouse)
        forecast.generate(conn, period, warehouse, progress)
        fmap = forecast.forecast_map(conn, period, warehouse) or {}
    if not fmap:
        raise engine.PlanError("没有可用预测：%s %s" % (warehouse, period))

    year, month_no = [int(item) for item in period.split("-")[:2]]
    days_in_month = calendar.monthrange(year, month_no)[1]
    observed_days = int(orders.get("month_days", {}).get((period, warehouse), 0) or 0)
    demand_beta = 0.0
    if demand_mode in ("blend_current", "current_scaled", "current_raw") and observed_days > 0:
        demand_beta = current_weight if demand_mode == "blend_current" else 1.0

    stock_scope = {
        code for code, by_wh in stock.items()
        if any(_float(by_wh.get(wh, 0)) > 0 for wh in engine.ANALYSIS_WAREHOUSES)
    }
    parts = stock_scope | set(asn) | set(fmap) | {
        code for (wh, code) in orders["by_warehouse"] if wh == warehouse
    }
    parts.discard("")
    if not parts:
        raise engine.PlanError("源文件没有可用零件")
    engine._progress(progress, 45, "计算 %d 个零件" % len(parts))

    # AJ：旧编码当月订单 + 旧编码 6-11 月有销量月份数。先批量查，避免逐零件查库。
    prev_codes = {cache["sub_by_new"].get(code, {}).get("old_code") for code in parts}
    prev_codes.discard("")
    old_counts = {}
    if prev_codes:
        placeholders = ",".join("?" * len(prev_codes))
        for row in conn.execute(
            "SELECT part_code, COUNT(*) AS c FROM plan_sales_month "
            "WHERE warehouse=? AND month IN (%s) AND qty>0 AND part_code IN (%s) GROUP BY part_code"
            % (",".join("?" * len(months)), placeholders),
            tuple([warehouse] + list(months) + list(prev_codes)),
        ):
            old_counts[row["part_code"]] = int(row["c"] or 0)

    lines = []
    quality = {"missing_master": [], "missing_price": [], "no_transfer": 0, "negative_stock": 0}
    for code in sorted(parts):
        item = cache["master"].get(code)
        price_item = cache["price"].get(code) or {}
        price = _float(price_item.get("price"))
        if not item:
            quality["missing_master"].append(code)
        if not price_item:
            quality["missing_price"].append(code)
        pack = engine._pack(item, "parity" if pack_rule == "wrap_first" else "new")
        vol = _float(item.get("volume")) if item else 0.0
        monthly = [_float(sales.get((code, month))) for month in months]
        j6 = sum((i + 1) * monthly[i] for i in range(6)) / 21.0
        i_order = _float(orders["by_warehouse"].get((warehouse, code), 0))
        current_est = 0.0
        if observed_days > 0:
            current_est = i_order * days_in_month / float(observed_days)
            current_est = min(current_est, cap_ratio * max(j6, monthly[-1]))
        j = (1 - demand_beta) * j6 + demand_beta * current_est

        f = fmap.get(code) or {}
        fqty = _float(f.get("qty"))
        target = _float(f.get("target_stock"))
        ss = _float(f.get("safety_stock"))
        if target <= 0:
            safe = forecast.safety(monthly, fqty, service_level, lead_time, review)
            target = safe["target"]
            ss = safe["ss"]
        sub = cache["sub_by_new"].get(code) or {}
        prev = sub.get("old_code") or ""
        k_sub = _float(sub.get("monthly_avg"))
        aj = old_counts.get(prev, 0) + (1 if prev and _float(orders["by_warehouse"].get((warehouse, prev), 0)) > 0 else 0)
        l_count = sum(1 for value in monthly if value > 0) + aj
        q = _float(stock.get(code, {}).get(warehouse))
        r = _float(stock.get(code, {}).get("生态总仓"))
        s = _float(stock.get(code, {}).get("电商总仓"))
        t = _float(stock.get(code, {}).get("生态空港仓"))
        u = _float(asn.get(code))
        ag = 1 if code in cache["no_transfer"] else 0
        if ag:
            quality["no_transfer"] += 1
        if q < 0:
            quality["negative_stock"] += 1
        if i_order and current_est > cap_ratio * max(j6, monthly[-1]):
            quality.setdefault("current_capped", 0)
            quality["current_capped"] += 1
        gap = max(0.0, target - q - u)
        gap = min(gap, max_ratio * target) if target > 0 else 0.0
        aa = 0.0
        if not (l_count < 2 or ag or price <= 0 or (monthly[-2] + monthly[-1]) <= 0 or fqty <= 0):
            aa = engine.ceil_div(gap, pack)
        if aa > 0:
            reason_code = ""
        elif ag:
            reason_code = "NO_TRANSFER"
        elif l_count < 2:
            reason_code = "LOW_FREQ"
        elif price <= 0:
            reason_code = "NO_PRICE"
        elif (monthly[-2] + monthly[-1]) <= 0:
            reason_code = "NO_DEMAND"
        elif fqty <= 0:
            reason_code = "NO_FORECAST"
        elif gap <= 0:
            reason_code = "STOCK_COVER"
        else:
            reason_code = "OTHER"
        ab = aa
        ad = ab / pack if pack > 0 else 0.0
        ae = vol
        af = (min(r + s + t, ab) / pack * ae) if pack > 0 else 0.0
        ai = q + u
        al = engine.round_up(target - q)
        am = j + k_sub
        an = price * ab / 10000.0
        nat_count = sum(int(national_count.get((code, month), 0) or 0) for month in nat_months)
        nat_qty = sum(_float(national.get((code, month))) for month in nat_months)
        lines.append((
            run_id, warehouse, code, (item or {}).get("part_name") or price_item.get("part_name") or "",
            monthly[0], monthly[1], monthly[2], monthly[3], monthly[4], monthly[5],
            i_order, j, k_sub, l_count,
            nat_count, nat_qty, 0.0, 0.0, q, r, s, t,
            u, 0.0, 0.0, (q + u) / max(j + k_sub, monthly[-1]) if max(j + k_sub, monthly[-1]) > 0 else 0.0,
            target, 0.0, aa, ab, pack, ad, ae, af, ag, prev, ai, aj, price, al, am, an,
            j6, current_est, fqty, ss, target,
            f.get("method") or "", f.get("wape"), f.get("demand_class") or "",
            0.0, "", gap, reason_code,
        ))
    engine._progress(progress, 88, "写入 %d 个零件" % len(lines))
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_line WHERE run_id=?", (run_id,))
        for chunk in engine._chunks(lines, 500):
            conn.executemany(
                "INSERT INTO plan_line(%s) VALUES(%s)"
                % (",".join(LINE_COLUMNS), ",".join("?" * len(LINE_COLUMNS))),
                chunk,
            )
    _write_quality(conn, run_id, quality)
    stats = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "SUM(CASE WHEN ab_final>0 THEN 1 ELSE 0 END) AS suggest_parts, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN ab_final ELSE 0 END),0) AS suggest_qty, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN an_amount ELSE 0 END),0) AS amount_wan, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN af_volume_total ELSE 0 END),0) AS suggest_volume "
        "FROM plan_line WHERE run_id=?",
        (run_id,),
    ).fetchone()
    summary = {
        "plan_version": "v1.5",
        "warehouse": warehouse,
        "period": period,
        "lines": stats["lines"] or 0,
        "suggest_parts": stats["suggest_parts"] or 0,
        "suggest_qty": stats["suggest_qty"] or 0,
        "amount_wan": round(stats["amount_wan"] or 0, 2),
        "suggest_volume": round(stats["suggest_volume"] or 0, 2),
        "forecast_parts": len(fmap),
        "forecast_method": _param(params, "forecast_method", "auto"),
        "service_level": service_level,
        "lead_time_days": lead_time,
        "review_period_days": review,
        "months": months,
        "demand_mode": demand_mode,
        "observed_days": observed_days,
        "days_in_month": days_in_month,
    }
    return summary


def _write_quality(conn, run_id, quality):
    rows = []
    if quality.get("missing_master"):
        rows.append((run_id, "missing_master", "warn", "主数据缺失",
                     "以下编码没有翻包/调拨 SNP 或体积，按 1 个/箱、0 体积计算",
                     len(quality["missing_master"]),
                     json.dumps(quality["missing_master"][:500], ensure_ascii=False)))
    if quality.get("missing_price"):
        rows.append((run_id, "missing_price", "warn", "价格缺失",
                     "以下编码没有批售价，建议量按 0 处理",
                     len(quality["missing_price"]),
                     json.dumps(quality["missing_price"][:500], ensure_ascii=False)))
    if quality.get("negative_stock"):
        rows.append((run_id, "negative_stock", "warn", "负库存",
                     "库存可用数为负，建议量可能偏大", quality["negative_stock"], ""))
    if quality.get("current_capped"):
        rows.append((run_id, "current_capped", "info", "当月折算封顶",
                     "当月订单折算超过 6 月加权/最近完整月的 1.5 倍，已封顶",
                     quality["current_capped"], ""))
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_quality_issue WHERE run_id=?", (run_id,))
        if rows:
            conn.executemany(
                "INSERT INTO plan_quality_issue(run_id, code, level, title, message, count, detail_json) "
                "VALUES(?,?,?,?,?,?,?)", rows)
