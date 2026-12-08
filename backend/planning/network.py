# -*- coding: utf-8 -*-
"""V2.0 多仓计划：3 个总仓 -> 10 个分仓，按覆盖率优先级分配。

只做总仓到分仓，不做分仓间调拨；不写回 PMS/ERP。
"""
import calendar
from collections import defaultdict

from backend.core import db
from backend.planning import engine, forecast, parsers, v15

BRANCHES = (
    "华南分仓", "华北分仓", "华东分仓", "华中分仓", "四川分仓",
    "云南分仓", "贵州分仓", "重庆分仓", "西北分仓", "新疆前置仓",
)
DCS = ("电商总仓", "生态总仓", "生态空港仓")


def _f(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _param(params, key, default):
    value = params.get(key)
    return default if value is None or value == "" else value


def _sales_maps(conn, branches, months):
    result = {branch: defaultdict(float) for branch in branches}
    placeholders = ",".join("?" * len(branches))
    month_ph = ",".join("?" * len(months))
    rows = conn.execute(
        "SELECT warehouse, month, part_code, qty FROM plan_sales_month "
        "WHERE warehouse IN (%s) AND month IN (%s)" % (placeholders, month_ph),
        tuple(list(branches) + list(months)),
    )
    for row in rows:
        result[row["warehouse"]][(row["part_code"], row["month"])] = _f(row["qty"])
    return result


def compute_run(conn, run, config, progress=None):
    run = dict(run)
    run_id = run["id"]
    period = run["period"]
    months = engine.months_before(period, 6)
    nat_months = engine.months_before(period, 3)

    paths = engine.run_sources(conn, run_id)
    for kind in ("asn", "stock", "orders", "supply", "price"):
        engine._require(paths, kind)
    engine._progress(progress, 2, "读取源文件")
    asn, _, _ = parsers.parse_asn(engine._require(paths, "asn"))
    stock, _, _ = parsers.parse_stock(engine._require(paths, "stock"))
    orders = parsers.parse_orders(engine._require(paths, "orders"))
    cache = engine.load_cache(conn)
    if not cache["derived_no_transfer"]:
        engine.refresh_no_transfer(conn, engine._require(paths, "supply"), engine._require(paths, "price"))
        cache = engine.load_cache(conn)
    engine.ensure_sales_panel(conn, config, months + nat_months, "华南分仓", progress)

    params = cache["params"]
    reserve = max(0.0, min(1.0, _f(_param(params, "dc_reserve_ratio", 0.1), 0.1)))
    max_ratio = max(0.0, _f(_param(params, "max_transfer_ratio", 1.5), 1.5))
    service_level = _f(_param(params, "service_level", 0.95), 0.95)
    lead_time = _f(_param(params, "lead_time_days", 7), 7)
    review = _f(_param(params, "review_period_days", 3), 3)
    pack_rule = _param(params, "pack_rule", "transfer_first")
    pack_mode = "parity" if pack_rule == "wrap_first" else "new"

    # 每个分仓生成/读取预测；没有历史的仓跳过并在质量里标记。
    fmap = {}
    missing_branches = []
    for index, branch in enumerate(BRANCHES):
        engine._progress(progress, 5 + int(30 * index / len(BRANCHES)), "预测 %s" % branch)
        current = forecast.forecast_map(conn, period, branch) or {}
        if not current:
            try:
                forecast.generate(conn, period, branch, progress)
            except Exception:  # noqa: BLE001
                current = {}
            current = forecast.forecast_map(conn, period, branch) or {}
        if not current:
            missing_branches.append(branch)
        fmap[branch] = current
    if not any(fmap.values()):
        raise engine.PlanError("所有分仓都没有可用预测，请先导入历史订单池")

    sales = _sales_maps(conn, BRANCHES, months)
    national, national_count = engine._national_map(conn, nat_months)
    year, month_no = [int(x) for x in period.split("-")[:2]]
    days_in_month = calendar.monthrange(year, month_no)[1]

    # 零件全集：任一分仓有预测/库存/订单/在途，或总仓有库存。
    parts = set(asn)
    for branch in BRANCHES:
        parts |= set(fmap.get(branch) or {})
        parts |= {code for (wh, code) in orders["by_warehouse"] if wh == branch}
    for code, by_wh in stock.items():
        if any(_f(by_wh.get(wh)) > 0 for wh in BRANCHES + DCS):
            parts.add(code)
    parts.discard("")
    if not parts:
        raise engine.PlanError("源文件没有可用零件")
    engine._progress(progress, 38, "分配 %d 个零件" % len(parts))

    lines = []
    quality = {"missing_master": [], "missing_price": [], "no_transfer": 0,
               "negative_stock": 0, "missing_branch": missing_branches}
    for code in sorted(parts):
        item = cache["master"].get(code)
        price_item = cache["price"].get(code) or {}
        price = _f(price_item.get("price"))
        if not item:
            quality["missing_master"].append(code)
        if not price_item:
            quality["missing_price"].append(code)
        pack = engine._pack(item, pack_mode)
        vol = _f(item.get("volume")) if item else 0.0
        dc = {wh: _f(stock.get(code, {}).get(wh)) for wh in DCS}
        dc_total = max(0.0, sum(dc.values()) * (1 - reserve))
        ag = 1 if code in cache["no_transfer"] else 0
        if ag:
            quality["no_transfer"] += 1
        nat_count = sum(int(national_count.get((code, month), 0) or 0) for month in nat_months)
        nat_qty = sum(_f(national.get((code, month))) for month in nat_months)

        candidates = []
        for branch in BRANCHES:
            monthly = [_f(sales[branch].get((code, month))) for month in months]
            f = fmap.get(branch, {}).get(code) or {}
            fqty = _f(f.get("qty"))
            if not fqty and not any(monthly) and not _f(stock.get(code, {}).get(branch)):
                continue
            safe = forecast.safety(monthly, fqty, service_level, lead_time, review)
            target = _f(f.get("target_stock"))
            ss = _f(f.get("safety_stock"))
            if target > 0:
                safe = {"ss": ss}
            else:
                target = safe["target"]
            q = _f(stock.get(code, {}).get(branch))
            # ASN 目前只有本仓（华南）口径；其他分仓没有分仓在途字段，按 0 处理，避免每仓重复计入。
            u = _f(asn.get(code)) if branch == "华南分仓" else 0.0
            gap = max(0.0, target - q - u)
            need = min(gap, max_ratio * target) if target > 0 else 0.0
            if need <= 0:
                continue
            coverage = (q + u) / target if target > 0 else 99.0
            candidates.append({
                "branch": branch, "monthly": monthly, "f": f, "fqty": fqty,
                "safe": safe, "target": target, "q": q, "u": u, "gap": gap,
                "need": need, "coverage": coverage,
            })
        if not candidates:
            continue
        candidates.sort(key=lambda row: (row["coverage"], -row["gap"]))
        remaining = dc_total
        for row in candidates:
            alloc = min(row["need"], remaining)
            if alloc <= 0:
                continue
            alloc = engine.ceil_div(alloc, pack)
            if pack > 0:
                alloc = min(alloc, int(remaining // pack * pack))
            if alloc <= 0:
                continue
            remaining = max(0.0, remaining - alloc)
            l_count = sum(1 for value in row["monthly"] if value > 0)
            # 与 V1.0 相同门槛：没有连续销量/不做调拨/无价格/近两月无销量 -> 0。
            aa = 0.0
            if not (l_count < 2 or ag or price <= 0 or
                    (row["monthly"][-2] + row["monthly"][-1]) <= 0 or row["fqty"] <= 0):
                aa = int(alloc)
            ab = int(aa)
            if aa > 0:
                reason_code = ""
            elif ag:
                reason_code = "NO_TRANSFER"
            elif l_count < 2:
                reason_code = "LOW_FREQ"
            elif price <= 0:
                reason_code = "NO_PRICE"
            elif (row["monthly"][-2] + row["monthly"][-1]) <= 0:
                reason_code = "NO_DEMAND"
            elif row["fqty"] <= 0:
                reason_code = "NO_FORECAST"
            elif row["gap"] <= 0:
                reason_code = "STOCK_COVER"
            else:
                reason_code = "OTHER"
            ad = ab / pack if pack > 0 else 0.0
            af = (min(sum(dc.values()), ab) / pack * vol) if pack > 0 else 0.0
            an = price * ab / 10000.0
            source = max(dc, key=lambda wh: dc[wh]) if dc else ""
            j6 = sum((i + 1) * row["monthly"][i] for i in range(6)) / 21.0
            lines.append((
                run_id, row["branch"], code,
                (item or {}).get("part_name") or price_item.get("part_name") or "",
                row["monthly"][0], row["monthly"][1], row["monthly"][2],
                row["monthly"][3], row["monthly"][4], row["monthly"][5],
                _f(orders["by_warehouse"].get((row["branch"], code))), j6, 0.0, l_count,
                nat_count, nat_qty, 0.0, 0.0, row["q"],
                dc.get("生态总仓", 0.0), dc.get("电商总仓", 0.0), dc.get("生态空港仓", 0.0),
                row["u"], 0.0, 0.0,
                (row["q"] + row["u"]) / row["target"] if row["target"] > 0 else 0.0,
                row["target"], 0.0, aa, ab, pack, ad, vol, af, ag, "", row["q"] + row["u"], 0,
                price, engine.round_up(row["target"] - row["q"]), j6,
                an, j6, 0.0, row["fqty"], row["safe"]["ss"], row["target"],
                row["f"].get("method") or "", row["f"].get("wape"),
                row["f"].get("demand_class") or "", row["coverage"], source, row["gap"], reason_code,
            ))
    engine._progress(progress, 90, "写入 %d 条分仓建议" % len(lines))
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_line WHERE run_id=?", (run_id,))
        for chunk in engine._chunks(lines, 1000):
            conn.executemany(
                "INSERT INTO plan_line(%s) VALUES(%s)"
                % (",".join(v15.LINE_COLUMNS), ",".join("?" * len(v15.LINE_COLUMNS))),
                chunk,
            )
    v15._write_quality(conn, run_id, quality)
    branch_summary = {}
    for line in lines:
        branch_summary[line[1]] = branch_summary.get(line[1], 0) + 1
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
        "plan_version": "v2.0",
        "warehouse": "ALL",
        "period": period,
        "lines": stats["lines"] or 0,
        "suggest_parts": stats["suggest_parts"] or 0,
        "suggest_qty": stats["suggest_qty"] or 0,
        "amount_wan": round(stats["amount_wan"] or 0, 2),
        "suggest_volume": round(stats["suggest_volume"] or 0, 2),
        "branches": len(BRANCHES),
        "dcs": list(DCS),
        "dc_reserve_ratio": reserve,
        "max_transfer_ratio": max_ratio,
        "branch_lines": branch_summary,
        "missing_branches": missing_branches,
    }
    return summary
