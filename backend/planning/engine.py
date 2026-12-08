# -*- coding: utf-8 -*-
"""分仓调拨计划的计算引擎（v1：华南 AWH03 复刻口径 + 新口径）。

计算只发生在后台线程里；本模块不碰 HTTP，也不改现有业务表。
输入全部来自 plan_source 指向的 xlsx，输出写入 plan_line。
"""
import json
import math
import os
import sqlite3
import calendar
from collections import defaultdict

from backend.core import db
from backend.planning import parsers, schema, sources

WEIGHTS = (1, 2, 3, 4, 5, 6)
MONTHS = 6
NATIONAL_MONTHS = 3

#: 当前分析表只有这 6 个仓；西北分仓按 A8 暂不进分析表。
ANALYSIS_WAREHOUSES = {
    "华北分仓", "华东分仓", "华南分仓",
    "生态总仓", "电商总仓", "生态空港仓",
}


class PlanError(ValueError):
    """计算前置条件不满足（缺源文件/缺月度面板/缺编码）。"""


def months_before(period, count):
    """period=YYYY-MM，返回 count 个完整月份（最早在前，不含 period 本身）。"""
    year, month = [int(item) for item in str(period).split("-")[:2]]
    result = []
    for _ in range(count):
        month -= 1
        if month == 0:
            month = 12
            year -= 1
        result.append("%04d-%02d" % (year, month))
    return list(reversed(result))


def ceil_div(value, step):
    if step is None or step <= 0:
        return 0.0
    return int(math.ceil(value / step - 1e-9) * step)


def round_up(value):
    return math.ceil(value - 1e-9)


def _chunks(items, size=1000):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _progress(callback, pct, message=""):
    if callback:
        callback(int(pct), message)


# ---------------------------------------------------------------- 读取
def load_cache(conn):
    """把主数据/价格/替代关系/不做调拨/参数读进内存。"""
    master = {}
    for row in conn.execute("SELECT * FROM plan_part"):
        master[row["part_code"]] = dict(row)

    price = {}
    for row in conn.execute("SELECT * FROM plan_price"):
        price[row["part_code"]] = dict(row)

    sub_by_new = {}
    for row in conn.execute(
        "SELECT old_code, new_code, monthly_avg, purchase_count, status "
        "FROM plan_substitution ORDER BY old_code"
    ):
        item = dict(row)
        # 同一新编码多条替代关系时，取月均销量最高的一条，避免低估需求。
        current = sub_by_new.get(item["new_code"])
        if current is None or item["monthly_avg"] > current["monthly_avg"]:
            sub_by_new[item["new_code"]] = item

    no_transfer = set()
    for row in conn.execute("SELECT part_code FROM plan_no_transfer"):
        no_transfer.add(row["part_code"])
    derived_count = len(no_transfer)
    manual = set()
    for row in conn.execute("SELECT part_code FROM plan_no_transfer_manual WHERE active=1"):
        manual.add(row["part_code"])
    no_transfer |= manual

    params = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM plan_param")}
    warehouses = [dict(row) for row in conn.execute("SELECT * FROM plan_warehouse ORDER BY sort, code")]
    return {
        "master": master,
        "price": price,
        "sub_by_new": sub_by_new,
        "no_transfer": no_transfer,
        "derived_no_transfer": derived_count,
        "manual_no_transfer": manual,
        "params": params,
        "warehouses": warehouses,
    }


def run_sources(conn, run_id):
    rows = conn.execute(
        "SELECT rs.kind, s.path, s.id, s.rows, s.uploaded_at "
        "FROM plan_run_source rs JOIN plan_source s ON s.id=rs.source_id "
        "WHERE rs.run_id=?",
        (run_id,),
    ).fetchall()
    return {row["kind"]: dict(row) for row in rows}


def _require(paths, kind):
    item = paths.get(kind)
    if not item or not item.get("path") or not os.path.exists(item["path"]):
        raise PlanError("缺少源文件：%s" % sources.KINDS.get(kind, kind))
    return item["path"]


# ---------------------------------------------------------------- 不做调拨
def refresh_master(conn, path):
    data = parsers.parse_master(path)
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_part")
        conn.executemany(
            "INSERT INTO plan_part(part_code, part_name, wrap_snp, transfer_snp, volume, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            [
                (code, item["part_name"], item["wrap_snp"], item["transfer_snp"], item["volume"], stamp)
                for code, item in data.items()
            ],
        )
    return {"parts": len(data)}


def refresh_price(conn, path):
    data, dup = parsers.parse_price(path)
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_price")
        conn.executemany(
            "INSERT INTO plan_price(part_code, part_name, price, sales_status, updated_at) "
            "VALUES(?,?,?,?,?)",
            [
                (code, item["part_name"], item["price"], item["sales_status"], stamp)
                for code, item in data.items()
            ],
        )
    return {"parts": len(data), "duplicates": dup}


def refresh_substitution(conn, path):
    data = parsers.parse_substitution(path)
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_substitution")
        conn.executemany(
            "INSERT INTO plan_substitution(old_code, new_code, monthly_avg, purchase_count, status, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            [
                (item["old_code"], item["new_code"], item["monthly_avg"],
                 item["purchase_count"], item["status"], stamp)
                for item in data.values()
            ],
        )
    return {"pairs": len(data)}


def refresh_no_transfer(conn, supply_path, price_path):
    """重算派生“不做调拨清单”：供应(状态≠停用) ∪ 价格(销售状态 否/空)。

    手工清单在 plan_no_transfer_manual，单独保留，不在这里重建。
    """
    supply, supply_rows = parsers.parse_supply(supply_path)
    price, price_dup = parsers.parse_price(price_path)
    derived = {}
    for code, item in supply.items():
        if parsers.supply_is_no_transfer(item):
            derived[code] = {"part_name": item.get("part_name") or "", "sources": "supply"}
    price_hit = 0
    for code, item in price.items():
        if item.get("sales_status") in ("否", ""):
            price_hit += 1
            current = derived.get(code)
            if current is None:
                derived[code] = {"part_name": item.get("part_name") or "", "sources": "price"}
            else:
                current["sources"] = "supply,price"
    hidden = set()
    try:
        hidden = {
            row["part_code"]
            for row in conn.execute("SELECT part_code FROM plan_no_transfer_hidden")
        }
    except sqlite3.OperationalError:
        # 旧库尚未建 hidden 表时由 ensure_schema 补建；这里不阻断刷新。
        hidden = set()
    if hidden:
        derived = {code: item for code, item in derived.items() if code not in hidden}
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_no_transfer")
        conn.executemany(
            "INSERT INTO plan_no_transfer(part_code, part_name, sources, updated_at) VALUES(?,?,?,?)",
            [(code, item["part_name"], item["sources"], stamp) for code, item in derived.items()],
        )
        # 供应信息的 L/T（月）落到零件级提前期，默认 30 天；0/空按 30 天兜底。
        lead_rows = []
        for code, item in supply.items():
            lead = item.get("lead_months")
            days = float(lead) * 30.0 if lead and float(lead) > 0 else 30.0
            lead_rows.append((code, item.get("part_name") or "", days, stamp))
        conn.executemany(
            "INSERT INTO plan_part(part_code, part_name, lead_time_days, updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(part_code) DO UPDATE SET "
            "lead_time_days=excluded.lead_time_days, "
            "part_name=CASE WHEN excluded.part_name<>'' THEN excluded.part_name ELSE plan_part.part_name END, "
            "updated_at=excluded.updated_at",
            lead_rows,
        )
    return {
        "supply_rows": supply_rows,
        "price_rows": len(price),
        "price_dup": price_dup,
        "supply_parts": len(supply),
        "price_hit": price_hit,
        "total": len(derived),
    }


# ---------------------------------------------------------------- 月度面板
def _panel_months(conn, warehouse):
    rows = conn.execute(
        "SELECT DISTINCT month FROM plan_sales_month WHERE warehouse=?", (warehouse,)
    ).fetchall()
    return {row["month"] for row in rows}


def ensure_sales_panel(conn, config, months, warehouse, progress=None):
    """把历史订单池文件夹聚合成 plan_sales_month / plan_national_month。

    17 个文件只解析一次；后续计算直接读表。历史文件不限月份，全部入库，
    供 v1.5 预测和回测使用。v2 起写入全部分仓（不只目标仓），
    这样 V2 多仓计划与 V1.5 分仓预测都能复用同一份面板。
    """
    panel_version = 0
    try:
        panel_version = int(db.get_meta(conn, "plan_panel_version") or 0)
    except (TypeError, ValueError):
        panel_version = 0
    have = _panel_months(conn, warehouse)
    through = db.get_meta(conn, "plan_sales_panel_through:%s" % warehouse) or ""
    if panel_version >= 2 and through and str(max(months)) <= str(through):
        return {"parsed": 0, "months": len(have), "through": through}
    root = sources.history_root(config)
    files = sources.all_history_files(config)
    if not files:
        raise PlanError("历史订单池目录没有 xlsx：%s" % root)

    stamp = db.now_str()
    parsed = 0
    total_rows = 0
    max_month = ""
    for index, path in enumerate(files):
        _progress(progress, 5 + int(70 * index / max(1, len(files))), "解析历史订单池 %s" % os.path.basename(path))
        try:
            data = parsers.parse_orders(path)
        except parsers.PlanParseError as exc:
            # 历史目录里可能混入非订单池文件；只跳过明显不是订单池的表，
            # 文件名像订单池的仍按错误抛出，避免静默漏数。
            if "订单池" in os.path.basename(path):
                raise PlanError("历史订单池解析失败：%s（%s）" % (os.path.basename(path), exc))
            continue
        except Exception as exc:  # noqa: BLE001
            raise PlanError("历史订单池解析失败：%s（%s）" % (os.path.basename(path), exc))
        total_rows += data["rows"]
        # v2：全部分仓月销量都入库，V2 多仓计划不再只依赖华南。
        wh_rows = []
        for (month, wh, code), qty in data["month_warehouse"].items():
            count = data["month_warehouse_orders"].get((month, wh, code), 0)
            wh_rows.append((wh, month, code, qty, count, stamp))
        # 全国月销量
        nat_rows = [
            (month, code, qty, data["month_all_orders"].get((month, code), 0), stamp)
            for (month, code), qty in data["month_all"].items()
        ]
        months_touched = {row[1] for row in wh_rows} | {row[0] for row in nat_rows}
        if months_touched:
            max_month = max([max_month] + list(months_touched))
        with db.transaction(conn):
            for month in months_touched:
                conn.execute("DELETE FROM plan_sales_month WHERE month=?", (month,))
                conn.execute("DELETE FROM plan_national_month WHERE month=?", (month,))
            conn.executemany(
                "INSERT OR REPLACE INTO plan_sales_month"
                "(warehouse, month, part_code, qty, order_count, updated_at) VALUES(?,?,?,?,?,?)",
                wh_rows,
            )
            conn.executemany(
                "INSERT OR REPLACE INTO plan_national_month"
                "(month, part_code, qty, order_count, updated_at) VALUES(?,?,?,?,?)",
                nat_rows,
            )
        parsed += 1
    _progress(progress, 80, "已聚合 %d 个历史文件" % parsed)
    if max_month:
        db.set_meta(conn, "plan_sales_panel_through:%s" % warehouse, max_month)
        db.set_meta(conn, "plan_panel_version", "2")
    return {"parsed": parsed, "files": len(files), "rows": total_rows, "through": max_month}


# ---------------------------------------------------------------- 计算
def _sales_map(conn, warehouse, months):
    result = defaultdict(float)
    placeholders = ",".join("?" * len(months))
    rows = conn.execute(
        "SELECT month, part_code, qty FROM plan_sales_month "
        "WHERE warehouse=? AND month IN (%s)" % placeholders,
        tuple([warehouse] + list(months)),
    )
    for row in rows:
        result[(row["part_code"], row["month"])] = float(row["qty"] or 0)
    return result


def _national_map(conn, months):
    result = defaultdict(float)
    counts = defaultdict(int)
    placeholders = ",".join("?" * len(months))
    rows = conn.execute(
        "SELECT month, part_code, qty, order_count FROM plan_national_month "
        "WHERE month IN (%s)" % placeholders,
        tuple(months),
    )
    for row in rows:
        result[(row["part_code"], row["month"])] = float(row["qty"] or 0)
        counts[(row["part_code"], row["month"])] = int(row["order_count"] or 0)
    return result, counts


def _pack(item, mode):
    if not item:
        # 模板 AC 用 IFERROR(VLOOKUP(...),1)：主数据缺失时按 1 个/箱，不能按 0。
        return 1.0
    transfer = float(item.get("transfer_snp") or 0)
    wrap = float(item.get("wrap_snp") or 0)
    if mode == "parity":
        return wrap if wrap > 0 else 1.0
    # 新口径：调拨SNP > 翻包SNP > 1
    if transfer > 0:
        return transfer
    if wrap > 0:
        return wrap
    return 1.0


def compute_run(conn, run, config, progress=None):
    """计算一个计划运行，写 plan_line 并把 run 置为 ready。"""
    run = dict(run)
    version = (run.get("plan_version") or "v1.0").strip()
    if version == "v1.5":
        from backend.planning import v15
        return v15.compute_run(conn, run, config, progress)
    if version == "v2.0":
        from backend.planning import network
        return network.compute_run(conn, run, config, progress)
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

    cache = load_cache(conn)
    if not cache["derived_no_transfer"]:
        refresh_no_transfer(conn, _require(paths, "supply"), _require(paths, "price"))
        cache = load_cache(conn)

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
        k = float(sub.get("monthly_avg") or 0)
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

        old = sub.get("old_code") or ""
        # 模板 AJ 是旧编码在“当前订单 + 6 个月销量”7 列里的 COUNTIFS 计数；
        # plan_substitution.purchase_count 在当前源里恒为 0，不能再用。
        aj = (1 if old and orders["by_warehouse"].get((warehouse, old), 0) > 0 else 0)
        if old:
            aj += sum(1 for month in months if sales.get((old, month), 0) > 0)
            if aj == 0:
                quality["old_code_missing"].append(old)
        l_count = sum(1 for value in m if value > 0) + aj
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

        target_base = max(j + k, h)
        if target_base >= 3:
            y = round_up(target_base * 1.8)
        elif (j + k) >= 0.5:
            y = round_up((j + k) * 1.6)
        else:
            y = round_up((j + k) * 0.8)
        x = (q + u) / target_base if target_base > 0 else 0.0
        z = j * 1.5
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
        if l_count < 2 or ag or ak == 0 or (m[-2] + m[-1] if len(m) >= 2 else 0) == 0:
            aa = 0.0
        else:
            aa = 0.0 if gap <= 0 else ceil_div(gap, ac)
        if aa > 0:
            reason_code = ""
        elif ag:
            reason_code = "NO_TRANSFER"
        elif l_count < 2:
            reason_code = "LOW_FREQ"
        elif ak == 0:
            reason_code = "NO_PRICE"
        elif (m[-2] + m[-1] if len(m) >= 2 else 0) == 0:
            reason_code = "NO_DEMAND"
        elif gap <= 0:
            reason_code = "STOCK_COVER"
        else:
            reason_code = "OTHER"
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
        am = j + k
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
            "以下旧编码既无当月订单也无 6-11 月销量，AJ 按 0 计",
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
        "formula_version": "v1.1",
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
