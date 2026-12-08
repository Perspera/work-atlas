# -*- coding: utf-8 -*-
"""V1.5 统计预测与安全库存（纯标准库，不引入 numpy/pandas）。

输入是分仓月度需求序列（按时间升序），输出下月需求点预测、方法、回测 WAPE、
需求分类和安全库存。所有方法都按“只用预测期之前的完整月份”训练。
"""
import math

from backend.core import db
from backend.planning import schema

METHODS = ("ses", "holt", "winters", "croston", "sba", "tsb", "weighted")
METHOD_LABELS = {
    "ses": "SES 指数平滑",
    "holt": "Holt 阻尼趋势",
    "winters": "Holt-Winters 季节",
    "croston": "Croston 间歇",
    "sba": "SBA 间歇",
    "tsb": "TSB 间歇",
    "weighted": "6 月加权",
}


def _mean(values):
    return sum(values) / float(len(values)) if values else 0.0


def _std(values):
    if len(values) < 2:
        return 0.0
    avg = _mean(values)
    return math.sqrt(sum((x - avg) ** 2 for x in values) / float(len(values) - 1))


def winsorize(values, pct=0.99):
    """按分位数缩尾，避免单月大单把预测拉飞。"""
    if not values or not (0.5 < pct < 1.0):
        return list(values)
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(math.ceil(pct * len(ordered))) - 1))
    cap = ordered[index]
    return [min(x, cap) for x in values]


def classify(series):
    """ADI/CV² 四分类：平滑、波动、间歇、块状。"""
    values = [float(x) for x in series if x is not None]
    n = len(values)
    if n == 0:
        return "无历史"
    nonzero = [x for x in values if x > 0]
    adi = n / float(len(nonzero)) if nonzero else float(n)
    cv2 = (_std(nonzero) / _mean(nonzero)) ** 2 if len(nonzero) > 1 and _mean(nonzero) else 0.0
    if adi < 1.32 and cv2 < 0.49:
        return "平滑"
    if adi < 1.32:
        return "波动"
    if cv2 < 0.49:
        return "间歇"
    return "块状"


def weighted_average(series, window=6):
    values = [float(x) for x in series[-window:]]
    if not values:
        return 0.0
    weights = list(range(1, len(values) + 1))
    total = sum(weights)
    return sum(v * w for v, w in zip(values, weights)) / float(total)


def ses(series, alpha=None):
    values = [float(x) for x in series]
    if not values:
        return 0.0
    if alpha is None:
        best, best_err = 0.2, None
        for candidate in [i / 20.0 for i in range(1, 20)]:
            level = values[0]
            err = 0.0
            for actual in values[1:]:
                err += (actual - level) ** 2
                level = candidate * actual + (1 - candidate) * level
            if best_err is None or err < best_err:
                best, best_err = candidate, err
        alpha = best
    level = values[0]
    for actual in values[1:]:
        level = alpha * actual + (1 - alpha) * level
    return max(0.0, level)


def holt(series, alpha=None, beta=None, phi=0.9):
    values = [float(x) for x in series]
    if len(values) < 2:
        return ses(values, alpha)
    if alpha is None or beta is None:
        best = (0.3, 0.1)
        best_err = None
        for a in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6):
            for b in (0.02, 0.05, 0.1, 0.2):
                level, trend = values[0], values[1] - values[0]
                err = 0.0
                for actual in values[1:]:
                    predicted = level + phi * trend
                    err += (actual - predicted) ** 2
                    new_level = a * actual + (1 - a) * (level + phi * trend)
                    trend = b * (new_level - level) + (1 - b) * phi * trend
                    level = new_level
                if best_err is None or err < best_err:
                    best, best_err = (a, b), err
        alpha, beta = best
    level, trend = values[0], values[1] - values[0]
    for actual in values[1:]:
        new_level = alpha * actual + (1 - alpha) * (level + phi * trend)
        trend = beta * (new_level - level) + (1 - beta) * phi * trend
        level = new_level
    return max(0.0, level + phi * trend)


def _seasonal_indices(values, season=12):
    overall = _mean(values)
    if not overall:
        return [0.0] * season
    indices = []
    for i in range(season):
        bucket = values[i::season]
        indices.append(_mean(bucket) - overall)
    return indices


def winters(series, season=12):
    values = [float(x) for x in series]
    if len(values) < season * 2:
        return holt(values)
    level = _mean(values[:season])
    trend = (_mean(values[season:season * 2]) - _mean(values[:season])) / float(season)
    indices = _seasonal_indices(values, season)
    alpha, beta, gamma = 0.3, 0.05, 0.2
    for i, actual in enumerate(values[season:], start=season):
        idx = i % season
        predicted = level + trend + indices[idx]
        err = actual - predicted
        new_level = alpha * (actual - indices[idx]) + (1 - alpha) * (level + trend)
        trend = beta * (new_level - level) + (1 - beta) * trend
        indices[idx] = gamma * (actual - new_level) + (1 - gamma) * indices[idx]
        level = new_level
    # 下一个月的季节位
    idx = len(values) % season
    return max(0.0, level + trend + indices[idx])


def _croston_core(series, alpha=0.1, sba=False):
    values = [float(x) for x in series]
    if not values:
        return 0.0
    size = None
    interval = None
    last_nonzero = None
    for i, actual in enumerate(values):
        if actual <= 0:
            continue
        if size is None:
            size, interval = actual, float(i + 1)
        else:
            gap = float(i - last_nonzero)
            interval = alpha * gap + (1 - alpha) * interval
            size = alpha * actual + (1 - alpha) * size
        last_nonzero = i
    if size is None or not interval:
        return 0.0
    rate = size / interval
    if sba:
        rate *= (1 - alpha / 2.0)
    return max(0.0, rate)


def croston(series, alpha=0.1):
    return _croston_core(series, alpha, sba=False)


def sba(series, alpha=0.1):
    return _croston_core(series, alpha, sba=True)


def tsb(series, alpha=0.2, beta=0.1):
    values = [float(x) for x in series]
    if not values:
        return 0.0
    probability = 0.0
    size = 0.0
    for actual in values:
        if actual > 0:
            size = beta * actual + (1 - beta) * size if size else actual
            probability = alpha * 1.0 + (1 - alpha) * probability
        else:
            probability = (1 - alpha) * probability
    return max(0.0, probability * size)


def forecast(series, method):
    if method == "ses":
        return ses(series)
    if method == "holt":
        return holt(series)
    if method == "winters":
        return winters(series)
    if method == "croston":
        return croston(series)
    if method == "sba":
        return sba(series)
    if method == "tsb":
        return tsb(series)
    return weighted_average(series)


def backtest(series, method, folds=3):
    """滚动 origin 回测：每个 origin 只用之前的数据预测下一个月。"""
    values = [float(x) for x in series]
    if len(values) < 3:
        return {"wape": None, "bias": None, "samples": 0, "mae": None}
    errors = []
    actuals = []
    for origin in range(max(2, len(values) - folds), len(values)):
        train = values[:origin]
        actual = values[origin]
        try:
            prediction = forecast(train, method)
        except Exception:  # noqa: BLE001
            continue
        errors.append(prediction - actual)
        actuals.append(actual)
    if not errors:
        return {"wape": None, "bias": None, "samples": 0, "mae": None}
    total_actual = sum(actuals)
    abs_error = sum(abs(x) for x in errors)
    wape = abs_error / total_actual if total_actual else None
    bias = sum(errors) / float(len(errors))
    mae = abs_error / float(len(errors))
    return {"wape": wape, "bias": bias, "samples": len(errors), "mae": mae}


def choose(series, min_history=6, preferred="auto"):
    """按回测 WAPE 选方法；样本不足回退 6 月加权。"""
    values = [float(x) for x in series]
    cls = classify(values)
    if preferred and preferred != "auto" and preferred in METHODS:
        candidates = [preferred]
    else:
        candidates = ["ses", "holt", "weighted"]
        if len(values) >= 12:
            candidates.append("winters")
        if cls in ("间歇", "块状") or (values and sum(1 for x in values if x > 0) / float(len(values)) < 0.6):
            candidates.extend(["croston", "sba", "tsb"])
    scored = []
    for method in candidates:
        if method == "winters" and len(values) < 12:
            continue
        if method in ("holt", "winters", "croston", "sba", "tsb") and len(values) < min_history:
            continue
        result = backtest(values, method)
        if result["wape"] is not None:
            scored.append((result["wape"], method, result))
    if not scored:
        return {"qty": weighted_average(values), "method": "weighted", "wape": None,
                "demand_class": cls, "backtest": {"samples": 0}}
    scored.sort(key=lambda item: item[0])
    wape, method, result = scored[0]
    return {"qty": forecast(values, method), "method": method, "wape": wape,
            "demand_class": cls, "backtest": result}


def _norm_ppf(p):
    """Acklam 标准正态分位数近似。"""
    if p <= 0:
        return float("-inf")
    if p >= 1:
        return float("inf")
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > phigh:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def safety(series, forecast_qty, service_level=0.95, lead_time_days=30, review_period_days=7,
           sigma_lt=0.0, min_safety_days=7):
    values = [float(x) for x in series]
    sigma_month = _std(values)
    daily = max(0.0, float(forecast_qty)) / 30.0
    sigma_daily = sigma_month / math.sqrt(30.0) if sigma_month else 0.0
    lead_days = max(0.0, float(lead_time_days) + float(review_period_days))
    z = _norm_ppf(max(0.5, min(0.999, float(service_level))))
    # 统一用“天”做方差：lead_days * sigma_daily²，不能再把 lead 换成月。
    ss = z * math.sqrt(lead_days * sigma_daily ** 2 + daily ** 2 * float(sigma_lt) ** 2)
    floor = daily * max(0.0, float(min_safety_days))
    ss = max(ss, floor)
    target = daily * lead_days + ss
    return {"z": z, "ss": max(0.0, ss), "target": max(0.0, target),
            "sigma_month": sigma_month, "daily": daily}


def _month_list(start, end):
    """含 start、不含 end 的 YYYY-MM 列表。"""
    result = []
    year, month = [int(x) for x in start.split("-")]
    ey, em = [int(x) for x in end.split("-")]
    while (year, month) < (ey, em):
        result.append("%04d-%02d" % (year, month))
        month += 1
        if month == 13:
            month = 1
            year += 1
    return result


def series_for(conn, warehouse, period, max_months=36):
    rows = conn.execute(
        "SELECT month, part_code, qty FROM plan_sales_month WHERE warehouse=? AND month<?",
        (warehouse, period),
    ).fetchall()
    by_part = {}
    months = set()
    for row in rows:
        month = row["month"]
        months.add(month)
        by_part.setdefault(row["part_code"], {})[month] = float(row["qty"] or 0)
    if not by_part:
        return [], {}
    ordered = sorted(months)[-max_months:]
    if not ordered:
        return [], {}
    # 补齐中间没有销量的月份为 0，保持等间隔；预测期本身不进入训练。
    grid = _month_list(ordered[0], period)[-max_months:]
    result = {}
    for code, values in by_part.items():
        result[code] = [values.get(month, 0.0) for month in grid]
    return grid, result


def generate(conn, period, warehouse, progress=None, source="stat"):
    """生成某仓某计划期的统计预测，写 plan_forecast / plan_backtest。"""
    wh = conn.execute("SELECT kind FROM plan_warehouse WHERE code=?", (warehouse,)).fetchone()
    if not wh or wh["kind"] != "branch":
        raise ValueError("总仓不参与需求预测：%s" % warehouse)
    params = schema.effective_params(conn, warehouse)
    try:
        min_history = max(3, int(params.get("min_history_months") or 6))
    except (TypeError, ValueError):
        min_history = 6
    try:
        service_level = float(params.get("service_level") or 0.95)
        lead_time = float(params.get("lead_time_days") or 30)
        review = float(params.get("review_period_days") or 7)
        min_safety = float(params.get("min_safety_days") or 7)
        winsor = float(params.get("outlier_winsor_pct") or 0.99)
    except (TypeError, ValueError):
        service_level, lead_time, review, min_safety, winsor = 0.95, 30, 7, 7, 0.99
    preferred = (params.get("forecast_method") or "auto").strip()
    grid, series_map = series_for(conn, warehouse, period)
    if not series_map:
        return {"parts": 0, "months": 0, "through": ""}
    stamp = db.now_str()
    names = {
        row["part_code"]: row["part_name"] or ""
        for row in conn.execute("SELECT part_code, part_name FROM plan_part")
    }
    for row in conn.execute("SELECT part_code, part_name FROM plan_line WHERE part_name<>''"):
        names.setdefault(row["part_code"], row["part_name"])
    leads = {
        row["part_code"]: float(row["lead_time_days"] or lead_time)
        for row in conn.execute("SELECT part_code, lead_time_days FROM plan_part")
    }
    rows = []
    backtests = []
    for index, (code, raw) in enumerate(series_map.items()):
        values = winsorize(raw, winsor)
        result = choose(values, min_history=min_history, preferred=preferred)
        safe = safety(values, result["qty"], service_level, leads.get(code, lead_time), review,
                      min_safety_days=min_safety)
        rows.append((warehouse, period, code, names.get(code, ""), result["qty"],
                     safe["ss"], safe["target"], result["method"],
                     result["wape"], result["demand_class"], source, None, stamp))
        if result["wape"] is not None:
            backtests.append((None, warehouse, period, result["method"], result["wape"],
                              result["backtest"].get("bias"), None,
                              result["backtest"].get("samples", 0), None, stamp))
        if progress and index % 500 == 0:
            progress(10 + int(80 * index / max(1, len(series_map))), "预测 %d/%d" % (index, len(series_map)))
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_forecast WHERE warehouse=? AND period=? AND source=?",
                     (warehouse, period, source))
        conn.executemany(
            "INSERT OR REPLACE INTO plan_forecast"
            "(warehouse, period, part_code, part_name, qty, safety_stock, target_stock, "
            "method, wape, demand_class, source, model_id, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute("DELETE FROM plan_backtest WHERE warehouse=? AND period=? AND model_id IS NULL",
                     (warehouse, period))
        conn.executemany(
            "INSERT INTO plan_backtest(model_id, warehouse, period, method, wape, bias, mase, samples, detail_json, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", backtests)
    return {"parts": len(rows), "months": len(grid), "through": grid[-1] if grid else ""}


def forecast_map(conn, period, warehouse, source=None):
    where = "period=? AND warehouse=?"
    args = [period, warehouse]
    if source:
        where += " AND source=?"
        args.append(source)
    rows = conn.execute("SELECT * FROM plan_forecast WHERE " + where, args).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        # 同一仓同一零件优先 ml，其次 stat。
        current = result.get(item["part_code"])
        if current is None or (item["source"] == "ml" and current["source"] != "ml"):
            result[item["part_code"]] = item
    return result
