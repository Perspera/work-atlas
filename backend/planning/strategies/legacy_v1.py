# -*- coding: utf-8 -*-
"""V1.0 现行单仓策略：复刻华南 AWH03 Excel 模板口径。

6 月加权月均（权重 1..6）+ 当月折算 20% 权重 -> 标准库存 Y（分档 x1.8/1.6/0.8）
-> gap = Y - 库存 - 在途 -> 按包装向上取整。
"""
import calendar
import json

from backend.core import db
from backend.planning import parsers, schema
from backend.planning.common import zero_reason
from backend.planning.engine import (
    ANALYSIS_WAREHOUSES, MONTHS, NATIONAL_MONTHS, WEIGHTS, PlanError,
    _chunks, _national_map, _pack, _progress, _require, _sales_map,
    ceil_div, ensure_sales_panel, load_cache, months_before,
    refresh_no_transfer, round_up, run_sources,
)


def compute_run(conn, run, config, progress=None):
    """计算一个计划运行，写 plan_line 并把 run 置为 ready。"""
    run = dict(run)
    run_id = run["id"]
    period = run["period"]
    warehouse = run["warehouse"] or "华南分仓"
    mode = run.get("source_mode") or "new"
    months = months_before(period, MONTHS)
    nat_months = months_before(period, NATIONAL_MONTHS)

    paths = run_sources(conn, run_id)
    for kind in ("asn", "stock", "orders", "supply", "price"):
        _require(paths, kind)

    _progress(progress, 2, "读取源文件")
    asn, asn_parts, asn_rows = parsers.parse_asn(_require(paths, "asn"))
    stock, stock_parts, stock_rows = parsers.parse_stock(_require(paths, "stock"))
    orders = parsers.parse_orders(_require(paths, "orders"))
    _progress(progress, 18, "读取缓存与月度面板")

    cache = load_cache(conn, warehouse)
    if not cache["derived_no_transfer"]:
        refresh_no_transfer(conn, _require(paths, "supply"), _require(paths, "price"))
        cache = load_cache(conn, warehouse)

    panel = ensure_sales_panel(conn, config, months + nat_months, warehouse, progress)
    sales = _sales_map(conn, warehouse, months)
    national, national_count = _national_map(conn, nat_months)

    # 计划零件全集：分析表 6 个仓有正库存 ∪ 本仓订单 ∪ 在途。
    # 库存原始表有 20,772 个零件行，但像模板一样只保留“6 仓里真正有可用数”的；
    # 否则会把全库零库存零件也拉进计划，行数和卡顿都会失控。
    stock_scope = {
        code for code, by_wh in stock.items()
        if any(float(by_wh.get(wh, 0) or 0) > 0 for wh in ANALYSIS_WAREHOUSES)
    }
    parts = stock_scope | set(asn) | {
        code for (wh, code) in orders["by_warehouse"] if wh == warehouse
    }
    # 有历史需求但当前无库存/在途/订单的编码也要进入计划；
    # 替代关系里的新编码同样自动进入计算，避免新编码因不在源文件而漏算。
    # 已被替代的旧编码只要仍有历史需求，也要保留自己的计划行（手工模板同样保留），
    # 不能因为它是旧编码就把它从计算集合中剔除。
    new_codes = set(cache["sub_by_new"])
    demand_codes = {code for (code, month), qty in sales.items() if qty > 0}
    parts |= demand_codes
    parts |= new_codes
    parts.discard("")
    if not parts:
        raise PlanError("源文件没有可用零件")
    _progress(progress, 82, "计算 %d 个零件" % len(parts))

    pack_rule = cache["params"].get("pack_rule") or "transfer_first"
    if mode == "parity":
        pack_mode = "parity"
    elif pack_rule == "wrap_first":
        pack_mode = "parity"
    else:
        pack_mode = "new"

    # Phase 0：当月订单池销量按已覆盖天数还原，20% 权重进入月均；
    # 标准库存 H 仍用最近完整月，避免 4 天样本直接抬高目标库存。
    params = schema.effective_params(conn, run.get("warehouse") or "")
    demand_mode = (params.get("demand_mode") or "blend_current").strip()
    if demand_mode not in ("complete_months", "blend_current", "current_scaled", "current_raw"):
        demand_mode = "blend_current"
    try:
        current_weight = float(params.get("current_weight") or 0.2)
    except (TypeError, ValueError):
        current_weight = 0.2
    current_weight = max(0.0, min(0.5, current_weight))
    try:
        cap_ratio = float(params.get("current_cap_ratio") or 1.5)
    except (TypeError, ValueError):
        cap_ratio = 1.5
    cap_ratio = max(1.0, min(3.0, cap_ratio))

    year, month_no = [int(item) for item in period.split("-")[:2]]
    days_in_month = calendar.monthrange(year, month_no)[1]
    observed_days = int(orders.get("month_days", {}).get((period, warehouse), 0) or 0)
    demand_beta = 0.0
    if demand_mode in ("blend_current", "current_scaled", "current_raw"):
        if observed_days <= 0:
            demand_mode = "complete_months"
        elif demand_mode == "blend_current":
            demand_beta = current_weight
        else:
            demand_beta = 1.0

    lines = []
    quality = {
        "missing_master": [],
        "missing_price": [],
        "no_transfer": 0,
        "negative_stock": 0,
        "current_capped": 0,
        "old_code_missing": [],
    }
    suggest_parts = 0
    suggest_qty = 0.0
    amount = 0.0
    j6_total = 0.0
    current_est_total = 0.0
    for code in parts:
        item = cache["master"].get(code) or {}
        price_item = cache["price"].get(code) or {}
        sub = cache["sub_by_new"].get(code) or {}
        name = (
            item.get("part_name")
            or price_item.get("part_name")
            or stock_parts.get(code)
            or orders["parts"].get(code)
            or asn_parts.get(code)
            or ""
        )
        m = [float(sales.get((code, month), 0) or 0) for month in months]
        h = m[-1] if m else 0.0
        weighted = sum(value * weight for value, weight in zip(m, WEIGHTS))
        j6 = weighted / sum(WEIGHTS) if weighted else 0.0
        old = sub.get("old_code") or ""
        # 替代前月均 M 取旧编码的六月加权 J，不能用替换表里的
        # “替代前编码月均销量”列（当前导出该列恒为 0）。
        old_m = [float(sales.get((old, month), 0) or 0) for month in months] if old else []
        old_weighted = sum(value * weight for value, weight in zip(old_m, WEIGHTS))
        k = old_weighted / sum(WEIGHTS) if old_weighted else 0.0
        i_order = float(orders["by_warehouse"].get((warehouse, code), 0) or 0)

        current_est = 0.0
        if demand_beta > 0 and observed_days > 0:
            raw_current = i_order * days_in_month / float(observed_days)
            if demand_mode == "current_raw":
                current_est = raw_current
            else:
                cap = cap_ratio * max(j6, h)
                current_est = raw_current if cap <= 0 else min(raw_current, cap)
                if current_est < raw_current - 1e-9:
                    quality["current_capped"] += 1
        j = (1.0 - demand_beta) * j6 + demand_beta * current_est

        # 模板 AJ 是旧编码在“当前订单 + 6 个月销量”7 列里的 COUNTIFS 计数。
        # 当前订单只看计划期月份，避免订单池同时带上一篇月份时重复计入。
        old_period_qty = (
            float(orders["month_warehouse"].get((period, warehouse, old), 0) or 0)
            if old else 0.0
        )
        aj = 1 if old_period_qty > 0 else 0
        if old:
            aj += sum(1 for month in months if sales.get((old, month), 0) > 0)
            if aj == 0:
                quality["old_code_missing"].append(old)
        period_qty = float(
            orders["month_warehouse"].get((period, warehouse, code), 0) or 0
        )
        # 近 7 月采购次数 N：本编码 6 个完整月 + 本编码计划期当月 + 旧编码 7 个月。
        l_count = sum(1 for value in m if value > 0) + (1 if period_qty > 0 else 0) + aj
        nat_qty = sum(national.get((code, month), 0) for month in nat_months)
        nat_count = sum(national_count.get((code, month), 0) for month in nat_months)
        stock_row = stock.get(code) or {}
        o = float(stock_row.get("华北分仓", 0) or 0)
        p = float(stock_row.get("华东分仓", 0) or 0)
        q = float(stock_row.get("华南分仓", 0) or 0)
        r = float(stock_row.get("生态总仓", 0) or 0)
        s = float(stock_row.get("电商总仓", 0) or 0)
        t = float(stock_row.get("生态空港仓", 0) or 0)
        u = float(asn.get(code, 0) or 0)
        v = 0.0
        w = 0.0

        # 标准库存按 J + M 计算：J 为六月加权，M 为旧编码六月加权。
        target_base = max(j6 + k, h)
        if target_base >= 3:
            y = round_up(target_base * 1.8)
        elif (j6 + k) >= 0.5:
            y = round_up((j6 + k) * 1.6)
        else:
            y = round_up((j6 + k) * 0.8)
        x = (q + u) / target_base if target_base > 0 else 0.0
        z = j6 * 1.5
        ac = _pack(item, pack_mode)
        if not item:
            quality["missing_master"].append(code)
        if not price_item:
            quality["missing_price"].append(code)
        ak = float(price_item.get("price") or 0)
        ag = 1 if code in cache["no_transfer"] else 0
        if ag:
            quality["no_transfer"] += 1
        if q < 0 or o < 0 or p < 0:
            quality["negative_stock"] += 1

        gap = y - q - u - v + w
        # 模板用 H+I：最近完整月 + 计划期当月需求。
        no_demand = (h + period_qty) == 0
        if l_count < 2 or ag or ak == 0 or no_demand:
            aa = 0.0
        else:
            aa = 0.0 if gap <= 0 else ceil_div(gap, ac)
        reason_code = zero_reason(
            suggest=aa,
            no_transfer=ag,
            low_freq=l_count < 2,
            no_price=ak == 0,
            # V1 用 == 0，与 V1.5/V2 的 <= 0 语义不同，留在调用方
            no_demand=no_demand,
            # V1 没有预测
            no_forecast=False,
            stock_cover=gap <= 0,
        )
        ab = aa
        ad = (ab / ac) if ac > 0 else 0.0
        ae = float(item.get("volume") or 0)
        if ac > 0:
            af = ((r + s + t) / ac * ae) if (r + s + t) < ab else (ab / ac * ae)
        else:
            af = 0.0
        old_stock = stock.get(old) or {}
        ai = float(old_stock.get("华南分仓", 0) or 0) + float(asn.get(old, 0) or 0) if old else 0.0
        al = round_up(y - q)
        am = j6 + k
        an = ak * ab / 10000.0
        j6_total += j6
        current_est_total += current_est

        lines.append((
            run_id, code, name, *m, i_order, j, k, l_count, nat_count, nat_qty,
            o, p, q, r, s, t, u, v, w, x, y, z, aa, ab, ac, ad, ae, af, ag, old, ai,
            aj, ak, al, am, an, j6, current_est, reason_code, db.now_str(),
        ))
        if aa > 0:
            suggest_parts += 1
            suggest_qty += ab
            amount += an

    _progress(progress, 94, "写入建议明细")
    sql = (
        "INSERT INTO plan_line("
        "run_id, part_code, part_name, m1, m2, m3, m4, m5, m6, i_order, j_avg, k_sub, "
        "l_count, m_nat_count, n_nat_qty, o_hb, p_hd, q_hn, r_ec, s_ec_shop, t_air, "
        "u_intransit, v_bo, w_dealer, x_months, y_std, z_std, aa_suggest, ab_final, "
        "ac_pack, ad_cartons, ae_volume, af_volume_total, ag_no_transfer, ah_prev, "
        "ai_prev_stock, aj_prev_count, ak_price, al_gap, am_avg, an_amount, "
        "j6_avg, current_est, reason_code, updated_at"
        ") VALUES(" + ",".join("?" * 45) + ")"
    )
    quality_rows = []
    if quality["missing_master"]:
        quality_rows.append((
            run_id, "missing_master", "warn", "备件主数据缺失",
            "以下零件在主数据缓存中不存在，包装按 1、体积按 0 计算",
            len(quality["missing_master"]), json.dumps(quality["missing_master"][:500], ensure_ascii=False),
        ))
    if quality["missing_price"]:
        quality_rows.append((
            run_id, "missing_price", "warn", "销售价格缺失",
            "以下零件没有批售价，建议量按 0 处理",
            len(quality["missing_price"]), json.dumps(quality["missing_price"][:500], ensure_ascii=False),
        ))
    if quality["no_transfer"]:
        quality_rows.append((
            run_id, "no_transfer", "info", "不做调拨命中",
            "以下零件命中供应信息/销售价格/手工清单，建议量置 0",
            quality["no_transfer"], None,
        ))
    if quality["negative_stock"]:
        quality_rows.append((
            run_id, "negative_stock", "warn", "负库存",
            "华南/华北/华东存在负可用数，请核对库存源文件",
            quality["negative_stock"], None,
        ))
    if demand_beta > 0 and observed_days < 7:
        quality_rows.append((
            run_id, "current_month_partial", "info", "当月订单池样本不足",
            "当月订单池只覆盖 %d 天，已按自然日折算并降权 %.0f%%"
            % (observed_days, demand_beta * 100),
            1, None,
        ))
    if quality["current_capped"]:
        quality_rows.append((
            run_id, "current_capped", "warn", "当月折算触发上限",
            "当月折算值超过 %.1f 倍 max(六月加权均值, 上月销量)，按上限计入"
            % cap_ratio,
            quality["current_capped"], None,
        ))
    old_missing = sorted(set(quality["old_code_missing"]))
    if old_missing:
        quality_rows.append((
            run_id, "old_code_missing", "warn", "替代前编码销量缺失",
            "以下旧编码既无当月订单也无 6-11 月销量，M 与 AJ 按 0 计",
            len(old_missing), json.dumps(old_missing[:500], ensure_ascii=False),
        ))

    summary = {
        "parts": len(lines),
        "suggest_parts": suggest_parts,
        "suggest_qty": round(suggest_qty, 2),
        "amount_wan": round(amount, 2),
        "no_transfer": quality["no_transfer"],
        "missing_master": len(quality["missing_master"]),
        "missing_price": len(quality["missing_price"]),
        "months": months,
        "national_months": nat_months,
        "demand_mode": demand_mode,
        "current_weight": current_weight,
        "current_beta": round(demand_beta, 4),
        "observed_days": observed_days,
        "days_in_month": days_in_month,
        "current_cap_ratio": cap_ratio,
        "formula_version": "v1.2",
        "base_mode": "j6_plus_prev_j6",
        "j6_total": round(j6_total, 2),
        "current_est_total": round(current_est_total, 2),
        "history_files": panel.get("files", 0),
        "parsed_history": panel.get("parsed", 0),
        "source_rows": {
            "asn": asn_rows,
            "stock": stock_rows,
            "orders": orders["rows"],
            "orders_kept": orders["kept"],
            "orders_date_min": orders.get("date_min", ""),
            "orders_date_max": orders.get("date_max", ""),
        },
    }
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_line WHERE run_id=?", (run_id,))
        conn.execute("DELETE FROM plan_quality_issue WHERE run_id=?", (run_id,))
        for chunk in _chunks(lines):
            conn.executemany(sql, chunk)
        if quality_rows:
            conn.executemany(
                "INSERT INTO plan_quality_issue(run_id,code,level,title,message,count,detail_json) "
                "VALUES(?,?,?,?,?,?,?)",
                quality_rows,
            )
        conn.execute(
            "UPDATE plan_run SET status='ready', progress=100, finished_at=?, "
            "summary_json=?, error=NULL WHERE id=?",
            (db.now_str(), json.dumps(summary, ensure_ascii=False), run_id),
        )
    _progress(progress, 100, "计算完成")
    return summary
