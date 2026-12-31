# -*- coding: utf-8 -*-
"""并行对账（只读）：旧实现现算 vs 日结事实（settle_state.current_revision）。

用途（施工版 §5.8 / 09 §7 的对账证据）：
- order   : rules.kpi(现算) 对比 fact_order_day 当前版本
- inbound : 入库日汇现算对比 fact_inbound_day 当前版本
- people  : 入库人日现算按角色汇总对比 fact_inbound_person_day 当前版本

本模块只执行 SELECT 与只读计算（rules / facts 的 compute_* 不写库、不改版本），
不修改任何事实、账本、状态或 meta。调用方负责使用只读连接或只读快照。
差异不代表事实错：结算之后源表新增/更正行会出现合法 diff，需要业务判断是否重开重算。
"""
import datetime
import json

from backend.settlement import facts_inbound, facts_order, ledger

AMOUNT_EPS = 0.011      # 金额：0.01 元的舍入差
RATE_EPS = 0.011        # 百分比（百分数点）保留一位小数
QTY_EPS = 0.001
HOURS_EPS = 0.011       # 人效小时保留两位小数

ORDER_FIELDS = tuple(item[0] for item in facts_order.FIELDS)  # FIELDS 是 (库列, kpi键, cast) 三元组
ORDER_INT_FIELDS = tuple(f for f in ORDER_FIELDS
                         if f not in facts_order.RATE_FIELDS and f != "amount")
INBOUND_INT_FIELDS = ("receive_lines", "putaway_lines", "receive_orders",
                      "putaway_orders", "suppliers", "parts")
INBOUND_QTY_FIELDS = ("receive_qty", "putaway_qty")
INBOUND_AMOUNT_FIELDS = ("receive_amount", "putaway_amount")
PERSON_FIELDS = ("count", "rows", "hours_auto", "hours_used", "amount")


def _valid_date(text):
    datetime.datetime.strptime(str(text), "%Y-%m-%d")
    return str(text)


def _pick(data, fields):
    if not data:
        return None
    return {f: data.get(f) for f in fields}


def _diff_metric(field, a, b, eps=0.0):
    if a is None or b is None:
        if a is None and b is None:
            return None
        return {"metric": field, "live": a, "fact": b, "diff": None}
    if isinstance(a, float) or isinstance(b, float) or eps > 0:
        fa, fb = float(a or 0), float(b or 0)
        if abs(fa - fb) <= eps + 1e-9:
            return None
        return {"metric": field, "live": fa, "fact": fb, "diff": round(fa - fb, 6)}
    ia, ib = int(a or 0), int(b or 0)
    if ia == ib:
        return None
    return {"metric": field, "live": ia, "fact": ib, "diff": ia - ib}


def _section(live, fact, fields, eps_by_field):
    diffs = []
    if live is None or fact is None:
        return {"status": "missing_fact" if fact is None else "missing_live",
                "live": live, "fact": fact, "diffs": diffs}
    for field in fields:
        d = _diff_metric(field, live.get(field), fact.get(field), eps_by_field.get(field, 0.0))
        if d is not None:
            diffs.append(d)
    return {"status": "diff" if diffs else "match", "live": live, "fact": fact, "diffs": diffs}


def _person_agg(rows):
    out = {"count": len(rows), "rows": 0, "hours_auto": 0.0, "hours_used": 0.0, "amount": 0.0}
    for r in rows or []:
        out["rows"] += int(r.get("rows") or 0)
        out["hours_auto"] += float(r.get("hours_auto") or 0.0)
        out["hours_used"] += float(r.get("hours_used") or 0.0)
        out["amount"] += float(r.get("amount") or 0.0)
    for f in ("hours_auto", "hours_used", "amount"):
        out[f] = round(out[f], 4)
    return out


def reconcile_day(conn, warehouse_code, biz_date):
    """只读对账一个 (仓, 业务日)。返回可直接入库/导出的差异清单字典。"""
    warehouse_code = str(warehouse_code)
    biz_date = _valid_date(biz_date)
    state = ledger.get_settle_state(conn, warehouse_code, biz_date)
    rev = int((state or {}).get("current_revision") or 0)
    sections = {}

    live_order = facts_order.compute_order_day(conn, warehouse_code, biz_date)
    fact_order = facts_order.get_order_day(conn, warehouse_code, biz_date, rev) if rev > 0 else None
    eps_order = dict((f, RATE_EPS) for f in facts_order.RATE_FIELDS)
    eps_order["amount"] = AMOUNT_EPS
    sections["order"] = _section(
        _pick(live_order, ORDER_FIELDS), _pick(fact_order, ORDER_FIELDS),
        ORDER_FIELDS, eps_order,
    )

    inbound_fields = (INBOUND_INT_FIELDS + INBOUND_QTY_FIELDS + INBOUND_AMOUNT_FIELDS)
    live_in = facts_inbound.compute_inbound_day(conn, warehouse_code, biz_date)
    fact_in = facts_inbound.get_inbound_day(conn, warehouse_code, biz_date, rev) if rev > 0 else None
    eps_in = dict((f, QTY_EPS) for f in INBOUND_QTY_FIELDS)
    eps_in.update((f, AMOUNT_EPS) for f in INBOUND_AMOUNT_FIELDS)
    sections["inbound"] = _section(
        _pick(live_in, inbound_fields), _pick(fact_in, inbound_fields), inbound_fields, eps_in,
    )

    live_people = facts_inbound.compute_inbound_person_day(conn, warehouse_code, biz_date)
    fact_people = (facts_inbound.get_inbound_person_day(conn, warehouse_code, biz_date, rev)
                   if rev > 0 else None)
    live_person_agg = _person_agg(live_people)
    fact_person_agg = _person_agg(fact_people) if fact_people is not None else None
    eps_person = {"hours_auto": HOURS_EPS, "hours_used": HOURS_EPS, "amount": AMOUNT_EPS}
    sec_people = _section(live_person_agg, fact_person_agg, PERSON_FIELDS, eps_person)
    sections["people"] = sec_people

    diff_count = sum(len(s["diffs"]) for s in sections.values())
    missing = [name for name, s in sections.items() if s["status"].startswith("missing")]
    return {
        "warehouse_code": warehouse_code,
        "biz_date": biz_date,
        "settle_status": (state or {}).get("status"),
        "revision": rev or None,
        "ok": diff_count == 0 and not missing,
        "status": "missing_fact" if missing else ("diff" if diff_count else "match"),
        "missing": missing,
        "diff_count": diff_count,
        "sections": sections,
    }


def list_pairs(conn, warehouses=None, biz_date=None, states_only=True, limit=2000):
    """从 settle_state 选取待对账 (仓, 业务日)；参数均为只读查询条件。"""
    sql = "SELECT warehouse_code, biz_date FROM settle_state WHERE 1=1"
    params = []
    if states_only:
        sql += " AND status IN ('settled','finalized')"
    if warehouses:
        marks = ",".join("?" for _ in warehouses)
        sql += " AND warehouse_code IN (%s)" % marks
        params.extend(warehouses)
    if biz_date:
        sql += " AND biz_date=?"
        params.append(_valid_date(biz_date))
    sql += " ORDER BY biz_date, warehouse_code LIMIT ?"
    params.append(int(limit))
    return [(r["warehouse_code"], r["biz_date"]) for r in conn.execute(sql, params).fetchall()]


def reconcile(conn, warehouses=None, biz_date=None, states_only=True, limit=2000):
    pairs = list_pairs(conn, warehouses=warehouses, biz_date=biz_date,
                       states_only=states_only, limit=limit)
    rows = [reconcile_day(conn, wh, d) for wh, d in pairs]
    summary = {
        "pairs": len(rows),
        "match": sum(1 for r in rows if r["status"] == "match"),
        "diff": sum(1 for r in rows if r["status"] == "diff"),
        "missing_fact": sum(1 for r in rows if r["status"] == "missing_fact"),
    }
    return {"summary": summary, "rows": rows}


def to_csv_text(result):
    """把 reconcile() 结果展开成差异清单 CSV（每个指标一行；无差异的仓日也保留一行）。"""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["warehouse_code", "biz_date", "settle_status", "revision", "section",
                "status", "metric", "live", "fact", "diff"])
    for row in result.get("rows") or []:
        sections = row.get("sections") or {}
        wrote = False
        for name in ("order", "inbound", "people"):
            sec = sections.get(name) or {}
            for d in sec.get("diffs") or []:
                wrote = True
                w.writerow([row["warehouse_code"], row["biz_date"], row.get("settle_status"),
                            row.get("revision"), name, sec.get("status"), d.get("metric"),
                            d.get("live"), d.get("fact"), d.get("diff")])
            if not sec.get("diffs"):
                w.writerow([row["warehouse_code"], row["biz_date"], row.get("settle_status"),
                            row.get("revision"), name, sec.get("status"), "", "", "", ""])
        if not wrote:
            w.writerow([row["warehouse_code"], row["biz_date"], row.get("settle_status"),
                        row.get("revision"), "", row.get("status"), "", "", "", ""])
    return buf.getvalue()


def dumps(result):
    return json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, default=str)
