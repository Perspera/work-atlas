"""结算引擎（施工版 §6.2）：串联 settle_run 账本与已实现的 fact builder。

当前实现范围（scope）是三张日结事实表：
  fact_order_day / fact_inbound_day / fact_inbound_person_day

对账项按阶段执行，避免把“以后才具备条件”的检查错当成结算失败：
- settle 阶段：行级/自洽/空覆盖保护（R1、R8 等），不过则本次 revision 补偿删除并 failed；
- finalize 阶段：R2（同仓同日存在 daily_archive 时与 fact 对账；无档案为不适用）、
  R3（同仓同日存在 labor_archive 时与按仓现算人效归档行对账；无档案为不适用）、
  R4（同仓同日存在 battery_daily_archive 时与按仓现算电池已确认行对账；无档案为不适用）、
  R5（同仓同日存在 pms_metric_daily 时按仓对账；无快照为不适用）、
  R6（实时跨仓可加总对账）、FINALIZE_live_reconcile（finalize 当刻现算 vs 当前事实）、
  FINALIZE_source_stability（发运/入库来源在最近 2 个完整自然日内无写入的观察窗）、
  FINALIZE_source_window（业务日已走出仍生效的源取数窗口且来源已静默）；
- cleanup 阶段：R7 由 `tools/cold_archive/cleanup.py` 的 finalized/归档/盘外确认/行级终态门禁执行。

本引擎 finalize 只固化三张 fact 对应的仓日状态，绝不等于允许删除原始行；删除必须另过
cleanup 门禁。checks.complete 表示“本引擎声明的 scope 内没有尚未声明的占位检查”。

事务说明：ledger.begin_settle / finish_settle 各自提交（账本不变量已在 ledger.py 保证）。
builder 若在中途失败，本模块负责把本次 revision 已写入的 fact 行删除（补偿回滚），
再把 run 置 failed；settle_state 仍指向旧 revision，旧数据可用。
"""
import datetime
import json

from backend.core import db
from backend.core import warehouses
from backend.settlement import facts_inbound
from backend.settlement import facts_order
from backend.settlement import ledger, source_watermark
from backend.settlement import stability
from backend.settlement import window_policy


class SettlementEngineError(Exception):
    """结算引擎无法继续（例如 finalize 条件不满足）。"""


SCOPE = ["fact_order_day", "fact_inbound_day", "fact_inbound_person_day"]
# 只有真正可跨仓相加的订单指标才参与 R6；比率不可加，波次数为全局口径（wave_registry 无仓列），不参与。
ADDITIVE_ORDER_FIELDS = ("groups", "lines", "amount", "picked", "checked", "out_lines", "ship_groups", "pending")


def _check(name, ok, detail="", skipped=False, deferred=False, not_applicable=False,
           out_of_scope=False, stage="settle"):
    return {
        "name": name,
        "ok": bool(ok) if not (skipped or deferred or not_applicable or out_of_scope) else None,
        "detail": detail,
        "skipped": bool(skipped),
        "deferred": bool(deferred),
        "not_applicable": bool(not_applicable),
        "out_of_scope": bool(out_of_scope),
        "stage": stage,
    }


def _read_checks(run):
    raw = (run or {}).get("checks")
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _build_order(conn, warehouse_code, biz_date, revision, now):
    row = facts_order.build_order_day(conn, warehouse_code, biz_date, revision, now=now, status="provisional")
    return {k: row[k] for k, _key, _cast in facts_order.FIELDS}


def _build_inbound_day(conn, warehouse_code, biz_date, revision, now):
    metrics = facts_inbound.compute_inbound_day(conn, warehouse_code, biz_date)
    facts_inbound.store_inbound_day(conn, warehouse_code, biz_date, revision, metrics, status="provisional", now=now)
    return metrics


def _build_inbound_person(conn, warehouse_code, biz_date, revision, now):
    rows = facts_inbound.compute_inbound_person_day(conn, warehouse_code, biz_date)
    facts_inbound.store_inbound_person_day(conn, warehouse_code, biz_date, revision, rows, now=now)
    return rows


BUILDERS = [
    ("fact_order_day", _build_order),
    ("fact_inbound_day", _build_inbound_day),
    ("fact_inbound_person_day", _build_inbound_person),
]


def _unattributed_rows(conn, warehouse_code, biz_date, role):
    if role == "receive":
        sql = ("SELECT COUNT(*) FROM inbound_lines WHERE warehouse_code=? AND recv_date=? "
               "AND (recv_person IS NULL OR TRIM(recv_person)='')")
    else:
        sql = ("SELECT COUNT(*) FROM inbound_lines WHERE warehouse_code=? AND put_date=? "
               "AND (put_person IS NULL OR TRIM(put_person)='')")
    return int(conn.execute(sql, (warehouse_code, biz_date)).fetchone()[0] or 0)


def _attributed_yuan(conn, warehouse_code, biz_date, role):
    if role == "receive":
        sql = ("SELECT ROUND(COALESCE(SUM(COALESCE(l.qty_recv,0)*COALESCE(p.price,0)),0),2) "
               "FROM inbound_lines l LEFT JOIN part_master p ON TRIM(l.part_code)=p.sku "
               "WHERE l.warehouse_code=? AND l.recv_date=? AND l.recv_person IS NOT NULL AND TRIM(l.recv_person)<>''")
    else:
        sql = ("SELECT ROUND(COALESCE(SUM(COALESCE(l.qty_put,0)*COALESCE(p.price,0)),0),2) "
               "FROM inbound_lines l LEFT JOIN part_master p ON TRIM(l.part_code)=p.sku "
               "WHERE l.warehouse_code=? AND l.put_date=? AND l.put_person IS NOT NULL AND TRIM(l.put_person)<>''")
    return float(conn.execute(sql, (warehouse_code, biz_date)).fetchone()[0] or 0.0)


def _purge_revision(conn, warehouse_code, biz_date, revision):
    """把本次失败尝试已写入的 fact 行清掉（只删该 revision，不碰旧 revision）。"""
    state = ledger.get_settle_state(conn, warehouse_code, biz_date)
    if state and int(state.get("current_revision") or 0) == int(revision):
        return  # 绝不删当前在用版本
    with db.transaction(conn):
        conn.execute("DELETE FROM fact_order_day WHERE warehouse_code=? AND biz_date=? AND revision=?",
                     (warehouse_code, biz_date, revision))
        conn.execute("DELETE FROM fact_inbound_day WHERE warehouse_code=? AND biz_date=? AND revision=?",
                     (warehouse_code, biz_date, revision))
        conn.execute("DELETE FROM fact_inbound_person_day WHERE warehouse_code=? AND biz_date=? AND revision=?",
                     (warehouse_code, biz_date, revision))


def _check_daily_archive(conn, warehouse_code, biz_date, stored_order):
    """R2：同仓同日存在 daily_archive 时，按 included 口径与 fact_order_day 对账。

    旧归档目前只覆盖单仓历史；对没有该仓档案的日期明确记为 not_applicable，不能把
    “没有档案”伪装成“对账通过”。归档对不上只拦 finalize，不拦 provisional 结算落库。
    """
    row = conn.execute(
        "SELECT COUNT(*) AS total, "
        "COALESCE(SUM(CASE WHEN included=1 THEN 1 ELSE 0 END),0) AS groups, "
        "COALESCE(SUM(CASE WHEN included=1 THEN lines ELSE 0 END),0) AS lines, "
        "COALESCE(SUM(CASE WHEN included=1 THEN amount ELSE 0 END),0) AS amount "
        "FROM daily_archive WHERE biz_date=? AND warehouse_code=?",
        (biz_date, warehouse_code),
    ).fetchone()
    total = int((row or {})["total"] or 0) if row else 0
    if total == 0:
        return _check(
            "R2_daily_archive_vs_fact", True,
            "no daily_archive rows for %s/%s -> not applicable" % (warehouse_code, biz_date),
            not_applicable=True, stage="finalize",
        )
    ag, al, aa = int(row["groups"] or 0), int(row["lines"] or 0), float(row["amount"] or 0.0)
    fg = int((stored_order or {}).get("groups") or 0)
    fl = int((stored_order or {}).get("lines") or 0)
    fa = float((stored_order or {}).get("amount") or 0.0)
    ok = ag == fg and al == fl and abs(aa - fa) <= 0.01
    return _check(
        "R2_daily_archive_vs_fact", ok,
        "archive total=%d included_groups=%d lines=%d amount=%.2f | fact groups=%d lines=%d amount=%.2f"
        % (total, ag, al, aa, fg, fl, fa),
        stage="finalize",
    )


def _check_labor_archive(conn, warehouse_code, biz_date):
    """R3：同仓同日有 labor_archive 时，与按仓现算的人效归档行逐人逐角色对账。

    旧 labor_archive 已带 warehouse_code（历史行迁移为 WMWHSE1），这里只取本仓。
    无档案的仓日不适用（与 R2 一致），detail 里同时记录现算源行数，避免把
    “有源无档”伪装成通过；有档但现算为空则判差异（fail）。
    """
    from backend.domain import rules

    archived = [dict(r) for r in conn.execute(
        "SELECT person, role, rows, groups, hours_auto, hours_used, rate, amount "
        "FROM labor_archive WHERE biz_date=? AND warehouse_code=?",
        (biz_date, warehouse_code),
    ).fetchall()]
    try:
        src_all = rules.labor_archive_rows(conn, biz_date, warehouse_code=warehouse_code)
        src = [r for r in src_all if int(r.get("rows") or 0) > 0]
    except Exception as exc:
        return _check("R3_labor_archive_vs_fact", False,
                      "error recomputing source: %s: %s" % (type(exc).__name__, exc), stage="finalize")
    if not archived:
        return _check(
            "R3_labor_archive_vs_fact", True,
            "no labor_archive rows for %s/%s -> not applicable (source_rows=%d)"
            % (warehouse_code, biz_date, len(src)),
            not_applicable=True, stage="finalize",
        )
    if not src:
        return _check(
            "R3_labor_archive_vs_fact", False,
            "archive_rows=%d source_rows=0: labor_archive present but no current source rows for %s/%s"
            % (len(archived), warehouse_code, biz_date),
            stage="finalize",
        )
    amap = {(str(r.get("person") or ""), str(r.get("role") or "")): r for r in archived}
    smap = {(str(r.get("person") or ""), str(r.get("role") or "")): r for r in src}
    missing_archive = sorted(set(smap) - set(amap))
    missing_source = sorted(set(amap) - set(smap))
    mismatches = []
    for key in sorted(set(amap) & set(smap)):
        a, s = amap[key], smap[key]
        for field in ("rows", "groups"):
            av, sv = int(a.get(field) or 0), int(s.get(field) or 0)
            if av != sv:
                mismatches.append("%s/%s.%s:%s!=%s" % (key[0], key[1], field, av, sv))
        for field in ("hours_auto", "hours_used", "amount"):
            av, sv = float(a.get(field) or 0), float(s.get(field) or 0)
            if abs(av - sv) > 0.01 + 1e-9:
                mismatches.append("%s/%s.%s:%.4f!=%.4f" % (key[0], key[1], field, av, sv))
        ar, sr = a.get("rate"), s.get("rate")
        if (ar is None) != (sr is None):
            mismatches.append("%s/%s.rate:%s!=%s" % (key[0], key[1], ar, sr))
        elif ar is not None and abs(float(ar) - float(sr)) > 1e-6:
            mismatches.append("%s/%s.rate:%.6f!=%.6f" % (key[0], key[1], float(ar), float(sr)))
    ok = not missing_archive and not missing_source and not mismatches
    detail = ("warehouse=%s archive_rows=%d source_rows=%d missing_in_archive=%s missing_in_source=%s mismatches=%s"
              % (warehouse_code, len(archived), len(src),
                 ",".join("%s/%s" % k for k in missing_archive) or "none",
                 ",".join("%s/%s" % k for k in missing_source) or "none",
                 ",".join(mismatches) or "none"))
    return _check("R3_labor_archive_vs_fact", ok, detail, stage="finalize")


def _check_battery_archive(conn, warehouse_code, biz_date):
    """R4：同仓同日有 battery_daily_archive 时，与按仓现算的已确认电池行对账。

    电池归档按登记日期（reg_date=biz_date）落档；来源按 warehouse_code 过滤并以
    (order_date, group_no, part_code) 为键。无档案为不适用（detail 记源行数）；
    有档无源或有差异均判 fail，拦 finalize 不拦 provisional 结算。
    """
    from backend.domain import battery

    archived = [dict(r) for r in conn.execute(
        "SELECT order_date, group_no, part_code, lines, qty, amount, picked, checked, confirmed "
        "FROM battery_daily_archive WHERE biz_date=? AND warehouse_code=?",
        (biz_date, warehouse_code),
    ).fetchall()]
    try:
        data = battery.rows(conn, "", "", "", "confirmed", 1, None, True,
                            reg_from=biz_date, reg_to=biz_date, warehouse_code=warehouse_code)
        src = data.get("rows") or []
    except Exception as exc:
        return _check("R4_battery_archive_vs_fact", False,
                      "error recomputing source: %s: %s" % (type(exc).__name__, exc), stage="finalize")
    if not archived:
        return _check(
            "R4_battery_archive_vs_fact", True,
            "no battery_daily_archive rows for %s/%s -> not applicable (source_rows=%d)"
            % (warehouse_code, biz_date, len(src)),
            not_applicable=True, stage="finalize",
        )
    if not src:
        return _check(
            "R4_battery_archive_vs_fact", False,
            "archive_rows=%d source_rows=0: battery_daily_archive present but no current confirmed rows for %s/%s"
            % (len(archived), warehouse_code, biz_date),
            stage="finalize",
        )
    amap = {(str(r.get("order_date") or ""), str(r.get("group_no") or ""),
             str(r.get("part_code") or "")): r for r in archived}
    smap = {(str(r.get("order_date") or ""), str(r.get("group_no") or ""),
             str(r.get("part_code") or "")): r for r in src}
    missing_archive = sorted(set(smap) - set(amap))
    missing_source = sorted(set(amap) - set(smap))
    mismatches = []
    for key in sorted(set(amap) & set(smap)):
        a, s = amap[key], smap[key]
        for field in ("lines", "picked", "checked", "confirmed"):
            av, sv = int(a.get(field) or 0), int(s.get(field) or 0)
            if av != sv:
                mismatches.append("%s/%s/%s.%s:%s!=%s" % (key + (field, av, sv)))
        for field, tol in (("qty", 0.0001 + 1e-9), ("amount", 0.01 + 1e-9)):
            av, sv = float(a.get(field) or 0), float(s.get(field) or 0)
            if abs(av - sv) > tol:
                mismatches.append("%s/%s/%s.%s:%.4f!=%.4f" % (key + (field, av, sv)))
    ok = not missing_archive and not missing_source and not mismatches
    detail = ("warehouse=%s archive_rows=%d source_rows=%d missing_in_archive=%s missing_in_source=%s mismatches=%s"
              % (warehouse_code, len(archived), len(src),
                 ",".join("%s/%s/%s" % k for k in missing_archive) or "none",
                 ",".join("%s/%s/%s" % k for k in missing_source) or "none",
                 ",".join(mismatches) or "none"))
    return _check("R4_battery_archive_vs_fact", ok, detail, stage="finalize")


def _check_pms_metric_daily(conn, warehouse_code, biz_date):
    """R5：同仓同日存在 pms_metric_daily 快照时按仓对账；无快照为不适用。

    - 若 pms_line 中该仓当前保留的导出日正好等于 biz_date，则按 v_pms_calc 现算四项核心指标
      （regular_hq / regular_kc / newpart / bo）与 pms_metric_daily 逐项核对 (denom, numer)；
    - 若 pms_line 中该仓已滚动到更新日期，则校验快照完整性（四项指标齐全且 0 <= numer <= denom）。
    - 无快照的仓日明确记为 not_applicable（与 R2/R3/R4 一致），不伪造通过。
    """
    from backend.collect import pms_ingest
    from backend.domain import metrics

    has_daily = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pms_metric_daily'"
    ).fetchone()
    if not has_daily:
        return _check(
            "R5_pms_metric_daily", True,
            "no pms_metric_daily table -> not applicable",
            not_applicable=True, stage="finalize",
        )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pms_metric_daily)")}
    if "warehouse_code" not in cols:
        pms_ingest.ensure_schema(conn)
    rows = [dict(r) for r in conn.execute(
        "SELECT metric, denom, numer FROM pms_metric_daily "
        "WHERE warehouse_code=? AND stat_date=?",
        (warehouse_code, biz_date),
    ).fetchall()]
    has_line = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pms_line'"
    ).fetchone()
    src_lines = 0
    if has_line:
        line_cols = {r[1] for r in conn.execute("PRAGMA table_info(pms_line)")}
        if "warehouse_code" in line_cols:
            src_lines = int(conn.execute(
                "SELECT COUNT(*) AS c FROM pms_line WHERE warehouse_code=? AND export_date=?",
                (warehouse_code, biz_date),
            ).fetchone()["c"] or 0)
    if not rows:
        return _check(
            "R5_pms_metric_daily", True,
            "no pms_metric_daily rows for %s/%s -> not applicable (source_lines=%d)"
            % (warehouse_code, biz_date, src_lines),
            not_applicable=True, stage="finalize",
        )
    expected_metrics = ("regular_hq", "regular_kc", "newpart", "bo")
    stored = {
        str(r["metric"]): (int(r["denom"] or 0), int(r["numer"] or 0))
        for r in rows
    }
    missing = [m for m in expected_metrics if m not in stored]
    mismatches = []
    if src_lines > 0:
        try:
            computed = metrics.compute_daily_metrics(conn, biz_date, warehouse_code=warehouse_code)
        except Exception as exc:
            return _check(
                "R5_pms_metric_daily", False,
                "error recomputing source: %s: %s" % (type(exc).__name__, exc),
                stage="finalize",
            )
        for m in expected_metrics:
            if m in stored and stored[m] != computed.get(m):
                mismatches.append("%s:%s!=%s" % (m, stored[m], computed.get(m)))
        mode = "live_reconcile"
    else:
        for m in expected_metrics:
            if m in stored:
                denom, numer = stored[m]
                if denom < 0 or numer < 0 or numer > denom:
                    mismatches.append("%s:invalid(%d/%d)" % (m, numer, denom))
        mode = "snapshot_integrity"
    ok = not missing and not mismatches
    detail = (
        "warehouse=%s mode=%s source_lines=%d snapshot_rows=%d missing=%s mismatches=%s"
        % (
            warehouse_code,
            mode,
            src_lines,
            len(rows),
            ",".join(missing) or "none",
            ",".join(mismatches) or "none",
        )
    )
    return _check("R5_pms_metric_daily", ok, detail, stage="finalize")


def build_checks(conn, warehouse_code, biz_date, revision, day_metrics, person_rows,
                 prev_day_total=0, prev_person_total=0):
    """对当前日结 fact 做可验证的对账（settle 阶段），并登记 finalize/cleanup/范围外项。"""
    checks = []
    # R1：主 KPI 自洽——独立重算 kpi（单仓作用域）与 fact_order_day 落库值逐字段比较。
    stored_order = facts_order.get_order_day(conn, warehouse_code, biz_date, revision)
    recomputed_order = facts_order.compute_order_day(conn, warehouse_code, biz_date)
    mismatches = []
    for col, _key, cast in facts_order.FIELDS:
        stored_val = (stored_order or {}).get(col)
        computed_val = recomputed_order.get(col)
        if stored_order is None:
            mismatches.append("%s:missing" % col)
            continue
        if col == "amount":
            same = abs(float(stored_val or 0) - float(computed_val or 0)) <= 0.01
        elif col in facts_order.RATE_FIELDS:
            same = abs(float(stored_val or 0) - float(computed_val or 0)) <= 1e-9
        else:
            same = int(stored_val or 0) == int(computed_val or 0)
        if not same:
            mismatches.append("%s:%s!=%s" % (col, stored_val, computed_val))
    checks.append(_check("fact_order_day_row", stored_order is not None,
                         "revision=%s row=%s" % (revision, "present" if stored_order else "missing")))
    checks.append(_check("R1_kpi_vs_fact_order_day", stored_order is not None and not mismatches,
                         "fields=%d mismatches=%s" % (len(facts_order.FIELDS), ",".join(mismatches) or "none")))
    checks.append(_check_daily_archive(conn, warehouse_code, biz_date, stored_order))
    checks.append(_check_labor_archive(conn, warehouse_code, biz_date))
    checks.append(_check_battery_archive(conn, warehouse_code, biz_date))
    checks.append(_check_pms_metric_daily(conn, warehouse_code, biz_date))
    # R8 订单侧空数据保护：源数据从有到无时不允许把已有非零订单事实覆盖成全 0。
    prev_order = conn.execute(
        "SELECT lines, groups FROM fact_order_day WHERE warehouse_code=? AND biz_date=? AND revision<>? "
        "ORDER BY revision DESC LIMIT 1", (warehouse_code, biz_date, revision)).fetchone()
    prev_order_lines = int((prev_order or {})["lines"] or 0) if prev_order else 0
    new_order_lines = int((stored_order or {}).get("lines") or 0)
    new_order_groups = int((stored_order or {}).get("groups") or 0)
    checks.append(_check(
        "R8_empty_data_protection_orders",
        not (new_order_lines == 0 and new_order_groups == 0 and prev_order_lines > 0),
        "new_order_lines=%d new_order_groups=%d prev_order_lines=%d" % (new_order_lines, new_order_groups, prev_order_lines),
    ))
    stored_day = facts_inbound.get_inbound_day(conn, warehouse_code, biz_date, revision)
    checks.append(_check("fact_inbound_day_row", stored_day is not None,
                         "revision=%s row=%s" % (revision, "present" if stored_day else "missing")))
    stored_person = facts_inbound.get_inbound_person_day(conn, warehouse_code, biz_date, revision)
    checks.append(_check("fact_inbound_person_rows", len(stored_person) == len(person_rows),
                         "stored=%d computed=%d" % (len(stored_person), len(person_rows))))
    # 行数对账：人日行数（仅归属到人的行）+ 无人行 = 日表行数
    for role, lines_key in (("receive", "receive_lines"), ("putaway", "putaway_lines")):
        p_rows = sum(int(r["rows"] or 0) for r in stored_person if r["role"] == role)
        unattributed = _unattributed_rows(conn, warehouse_code, biz_date, role)
        day_lines = int((stored_day or {}).get(lines_key) or 0)
        checks.append(_check(
            "person_vs_day_rows_%s" % role,
            p_rows + unattributed == day_lines,
            "person=%d unattributed=%d day=%d" % (p_rows, unattributed, day_lines),
        ))
    # 金额对账：人日逐人四舍五入到 0.01 万元，合计按 人数×0.005 万元容差
    for role in ("receive", "putaway"):
        role_rows = [r for r in stored_person if r["role"] == role]
        people = len(role_rows)
        person_sum = sum(float(r["amount"] or 0) for r in role_rows)
        exact = _attributed_yuan(conn, warehouse_code, biz_date, role) / 10000.0
        tol = 0.005 * people + 1e-6
        checks.append(_check(
            "person_vs_day_amount_%s" % role,
            abs(person_sum - exact) <= tol,
            "person_sum_wan=%.4f exact_wan=%.4f diff_wan=%.4f tol_wan=%.4f people=%d"
            % (person_sum, exact, abs(person_sum - exact), tol, people),
        ))
    # R8 空数据保护：某天源数据从有到无时，不允许把已有非空结算覆盖成 0
    new_total = int((stored_day or {}).get("receive_lines") or 0) + int((stored_day or {}).get("putaway_lines") or 0)
    empty_now = new_total == 0 and len(stored_person) == 0
    checks.append(_check(
        "R8_empty_data_protection",
        not (empty_now and (prev_day_total > 0 or prev_person_total > 0)),
        "new_lines=%d new_person=%d prev_lines=%d prev_person=%d"
        % (new_total, len(stored_person), prev_day_total, prev_person_total),
    ))
    checks.append(_check(
        "R6_cross_warehouse_additivity", None,
        "deferred to finalize: 实时汇总已结算各仓 current revision 的 fact_order_day，与全量规则 kpi 的可加字段对账",
        deferred=True, stage="finalize",
    ))
    checks.append(_check(
        "R7_cleanup_gate", None,
        "deferred to cleanup: 仅 finalized、已归档且盘外确认、且行级终态/近期变化门禁通过的行才允许删除",
        deferred=True, stage="cleanup",
    ))
    return checks


def _summarize(checks):
    # 适用项 = 不是 skipped/deferred/N/A/out_of_scope 的检查；这些标志项不是“通过”，
    # 而是明确不参与本阶段/本引擎认证，分别计数，不能混入 skipped 伪装成通过或未知。
    flags = ("skipped", "deferred", "not_applicable", "out_of_scope")
    applicable = [c for c in checks if not any(c.get(f) for f in flags)]
    passed = [c for c in applicable if c.get("ok")]
    skipped = [c for c in checks if c.get("skipped")]
    ok = len(applicable) > 0 and len(passed) == len(applicable)
    settle_items = [c for c in applicable if c.get("stage", "settle") == "settle"]
    settle_ok = len(settle_items) > 0 and all(c.get("ok") for c in settle_items)
    return {
        "ok": ok,
        "complete": len(skipped) == 0,
        "settle_ok": settle_ok,
        "applicable": len(applicable),
        "passed": len(passed),
        "skipped": len(skipped),
        "deferred": len([c for c in checks if c.get("deferred")]),
        "not_applicable": len([c for c in checks if c.get("not_applicable")]),
        "out_of_scope": len([c for c in checks if c.get("out_of_scope")]),
    }


def run_settle(conn, warehouse_code, biz_date, trigger="manual", operator="", note=None, now=None):
    """执行一次结算尝试（当前 scope=发运主指标日结+入库日汇+入库人日）。

    返回 dict：ok / run / state / checks / source_counts / error（可选）。
    同仓同日已有 running 或已 finalized 时由 ledger 抛 SettlementError。
    """
    warehouse_code = (warehouse_code or "").strip()
    biz_date = ledger._valid_date(biz_date)
    ts = now or db.now_str()

    prev_state = ledger.get_settle_state(conn, warehouse_code, biz_date)
    prev_rev = int((prev_state or {}).get("current_revision") or 0)
    prev_day = facts_inbound.get_inbound_day(conn, warehouse_code, biz_date, prev_rev) if prev_rev > 0 else None
    prev_person = facts_inbound.get_inbound_person_day(conn, warehouse_code, biz_date, prev_rev) if prev_rev > 0 else []
    prev_day_total = int((prev_day or {}).get("receive_lines") or 0) + int((prev_day or {}).get("putaway_lines") or 0)

    run = ledger.begin_settle(conn, warehouse_code, biz_date, trigger=trigger, operator=operator, note=note, now=ts)
    run_id = run["run_id"]
    revision = int(run["revision"])
    try:
        watermark = source_watermark.collect(conn, warehouse_code, biz_date)
        watermark_text = source_watermark.to_text(watermark)
    except Exception:
        # 水位只用于发现后续来源变化，不能因轻量指纹失败阻断正式结算；
        # 缺失时按“来源已变化”处理，下一晚仍会重算并补齐水位。
        watermark = None
        watermark_text = None
    results = {}
    checks = []
    try:
        for name, fn in BUILDERS:
            results[name] = fn(conn, warehouse_code, biz_date, revision, ts)
        order_metrics = results.get("fact_order_day") or {}
        day_metrics = results.get("fact_inbound_day") or {}
        person_rows = results.get("fact_inbound_person_day") or []
        if not isinstance(order_metrics, dict) or not isinstance(day_metrics, dict) or not isinstance(person_rows, list):
            raise SettlementEngineError("builder 返回类型不正确")
        checks = build_checks(conn, warehouse_code, biz_date, revision, day_metrics, person_rows,
                              prev_day_total=prev_day_total, prev_person_total=len(prev_person or []))
        summary = _summarize(checks)
        counts = {
            "fact_order_day": 1 if facts_order.get_order_day(conn, warehouse_code, biz_date, revision) else 0,
            "fact_inbound_day": 1 if facts_inbound.get_inbound_day(conn, warehouse_code, biz_date, revision) else 0,
            "fact_inbound_person_day": len(person_rows),
            "order_lines": int(order_metrics.get("lines") or 0),
            "order_groups": int(order_metrics.get("groups") or 0),
            "receive_lines": int(day_metrics.get("receive_lines") or 0),
            "putaway_lines": int(day_metrics.get("putaway_lines") or 0),
        }
        payload = {
            "version": 2,
            "scope": list(SCOPE),
            "complete": summary["complete"],
            "ok": summary["ok"],
            "settle_ok": summary["settle_ok"],
            "finalize_ready": bool(summary["ok"] and summary["complete"]),
            "summary": summary,
            "checks": checks,
        }
        if summary["settle_ok"]:
            fin = ledger.finish_settle(conn, run_id, status="done", checks=payload, source_counts=counts,
                                       source_watermark=watermark_text, now=ts)
            return {"ok": True, "reconciled": summary["ok"], "finalize_ready": payload["finalize_ready"],
                    "run": fin["run"], "state": fin["state"], "checks": payload, "source_counts": counts,
                    "source_watermark": watermark}
        _purge_revision(conn, warehouse_code, biz_date, revision)
        payload["ok"] = False
        payload["settle_ok"] = False
        payload["finalize_ready"] = False
        fin = ledger.finish_settle(conn, run_id, status="failed", checks=payload, source_counts=counts,
                                   note="对账未通过", now=ts)
        return {"ok": False, "run": fin["run"], "state": fin["state"], "checks": payload,
                "source_counts": counts, "error": "对账未通过"}
    except Exception as exc:  # 含 builder 失败；补偿删除本次已写 fact，再标 failed
        try:
            _purge_revision(conn, warehouse_code, biz_date, revision)
        except Exception:
            pass
        err = "%s: %s" % (type(exc).__name__, exc)
        payload = {
            "version": 2,
            "scope": list(SCOPE),
            "complete": False,
            "ok": False,
            "settle_ok": False,
            "finalize_ready": False,
            "summary": {"ok": False, "complete": False, "settle_ok": False, "applicable": 0, "passed": 0,
                        "skipped": 0, "deferred": 0, "not_applicable": 0, "out_of_scope": 0},
            "checks": list(checks or []),
            "error": err,
        }
        try:
            fin = ledger.finish_settle(conn, run_id, status="failed", checks=payload, note=err[:500], now=ts)
            return {"ok": False, "run": fin["run"], "state": fin["state"], "checks": payload, "error": err}
        except Exception as exc2:
            raise SettlementEngineError("结算失败且回写 failed 状态也失败：%s" % (exc2,))


def cross_warehouse_check(conn, biz_date):
    """R6：把各仓已结算 current revision 的订单事实按可加字段求和，与全量口径 kpi 对账。

    比率不可加；波次数来自无仓列的全局 wave_registry，不能按仓求和，均不参与。
    任何存在原始发运行却还没有 current fact 的仓都算未覆盖，避免用部分仓的事实冒充全部。
    """
    from backend.domain import rules  # 延迟导入，理由同 facts_order

    warehouses.clear_session_scope(conn)
    try:
        # 不带仓库过滤的全局读：不能沿用上一个请求/上一步留下的单仓 TEMP VIEW。
        conn.execute("CREATE TEMP VIEW ship_lines AS SELECT * FROM main.ship_lines")
        raw = rules.kpi(conn, biz_date, None, True)
    finally:
        warehouses.clear_session_scope(conn)
    rows = conn.execute(
        "SELECT f.* FROM fact_order_day f JOIN settle_state s "
        "ON s.warehouse_code=f.warehouse_code AND s.biz_date=f.biz_date "
        "AND s.current_revision=f.revision WHERE f.biz_date=? ORDER BY f.warehouse_code",
        (biz_date,),
    ).fetchall()
    sums = {}
    for field in ADDITIVE_ORDER_FIELDS:
        if field == "amount":
            sums[field] = round(sum(float(r[field] or 0) for r in rows), 4)
        else:
            sums[field] = sum(int(r[field] or 0) for r in rows)
    mismatches = []
    for field in ADDITIVE_ORDER_FIELDS:
        fact_total = sums[field]
        # rules.kpi 的输出键是 "out"；事实列名是 out_lines，二者必须显式映射，
        # 否则会拿不到键静默当 0（曾让 R6 误报）。
        raw_key = "out" if field == "out_lines" else field
        raw_total = raw.get(raw_key, 0) or 0
        if field == "amount":
            if abs(float(fact_total) - float(raw_total)) > 0.01:
                mismatches.append("%s:fact=%.2f!=global=%.2f" % (field, float(fact_total), float(raw_total)))
        elif int(fact_total) != int(raw_total):
            mismatches.append("%s:fact=%s!=global=%s" % (field, fact_total, int(raw_total)))
    fact_warehouses = set(str(r["warehouse_code"]) for r in rows)
    raw_rows = conn.execute(
        "SELECT DISTINCT warehouse_code FROM main.ship_lines WHERE biz_date=? ORDER BY warehouse_code",
        (biz_date,),
    ).fetchall()
    missing = [str(r["warehouse_code"]) for r in raw_rows if str(r["warehouse_code"]) not in fact_warehouses]
    ok = not mismatches and not missing
    detail = ("fact_warehouses=%d raw_warehouses=%d missing_fact_warehouses=%s mismatches=%s "
              "excluded_non_additive=rates,waves,pending_waves,tms_waves,tms_rate") % (
        len(fact_warehouses), len(raw_rows), ",".join(missing) or "none",
        ",".join(mismatches) or "none")
    return _check("R6_cross_warehouse_additivity", ok, detail, stage="finalize")


def _finalize_now(today, now):
    """把 finalize 参考时刻归一到 today 当天（now 只取时分秒），便于测试与夜间假时钟复现。"""
    value = window_policy._as_datetime(now)
    return datetime.datetime.combine(today, value.time())


def evaluate_finalize_checks(conn, warehouse_code, biz_date, today=None, now=None):
    """finalize 当刻动态检查：R6 + 本仓只读对账 + 来源稳定观察窗 + 源窗口/静默门。"""
    checks = [cross_warehouse_check(conn, biz_date)]
    try:
        from backend.settlement import reconcile
        report = reconcile.reconcile_day(conn, warehouse_code, biz_date)
        sections = report.get("sections") or {}
        statuses = ",".join("%s=%s" % (name, (sec or {}).get("status")) for name, sec in sorted(sections.items()))
        ok = bool(report.get("ok")) and bool(sections) and all(
            (sec or {}).get("status") == "match" for sec in sections.values())
        detail = "ok=%s diff_count=%s %s" % (report.get("ok"), report.get("diff_count"), statuses)
    except Exception as exc:  # 对账跑不起来必须是阻塞项，不能当成通过
        ok = False
        detail = "error: %s: %s" % (type(exc).__name__, exc)
    checks.append(_check("FINALIZE_live_reconcile", ok, detail, stage="finalize"))
    try:
        checks.append(stability.evaluate(conn, warehouse_code, biz_date, today=today)["check"])
    except Exception as exc:
        checks.append(_check(stability.CHECK_NAME, False,
                             "error: %s: %s" % (type(exc).__name__, exc), stage="finalize"))
    try:
        ref_today = today or datetime.date.today()
        if isinstance(ref_today, str):
            ref_today = datetime.datetime.strptime(ref_today, "%Y-%m-%d").date()
        elif isinstance(ref_today, datetime.datetime):
            ref_today = ref_today.date()
        gate = window_policy.finalize_status(conn, warehouse_code, biz_date, _finalize_now(ref_today, now))
        checks.append(_check("FINALIZE_source_window", bool(gate.get("ok")), gate.get("detail", ""),
                             stage="finalize"))
    except Exception as exc:
        checks.append(_check("FINALIZE_source_window", False,
                             "error: %s: %s" % (type(exc).__name__, exc), stage="finalize"))
    return checks


def _finalize_evaluation(conn, warehouse_code, biz_date, today=None, now=None):
    """返回 (blockers, dynamic_checks)；dynamic_checks 仅在当前 run 可读时计算。"""
    blockers = []
    state = ledger.get_settle_state(conn, warehouse_code, biz_date)
    if not state:
        return ["尚无结算记录"], []
    if state.get("status") != "settled":
        blockers.append("状态不是 settled（当前 %s）" % state.get("status"))
    run = ledger.latest_settle_run(conn, warehouse_code, biz_date)
    cur_rev = int(state.get("current_revision") or 0)
    if not run or int(run.get("revision") or 0) != cur_rev or run.get("status") != "done":
        blockers.append("当前 revision 没有 done 的 run")
    checks = _read_checks(run)
    if not checks:
        blockers.append("缺少对账 checks")
    else:
        if not checks.get("complete"):
            skipped = [c.get("name") for c in checks.get("checks", []) if c.get("skipped")]
            blockers.append("结算 scope 尚有未声明占位检查（complete=false：%s）" % (",".join(skipped) or "unknown"))
        if not checks.get("ok") or not checks.get("settle_ok", True):
            failed = [c.get("name") for c in checks.get("checks", [])
                      if not c.get("ok") and not any(c.get(f) for f in ("skipped", "deferred", "not_applicable", "out_of_scope"))]
            blockers.append("对账未全部通过（%s）" % (",".join(failed) or "unknown"))
    today = today or datetime.date.today()
    if isinstance(today, str):
        try:
            today = datetime.datetime.strptime(today, "%Y-%m-%d").date()
        except ValueError:
            return blockers + ["非法 today"], []
    elif isinstance(today, datetime.datetime):
        today = today.date()
    try:
        d = datetime.datetime.strptime(str(biz_date), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return blockers + ["非法业务日"], []
    dynamic_checks = []
    if run and int(run.get("revision") or 0) == cur_rev and run.get("status") == "done":
        try:
            dynamic_checks = evaluate_finalize_checks(conn, warehouse_code, biz_date, today=today, now=now)
        except Exception as exc:
            dynamic_checks = [_check("FINALIZE_dynamic_checks", False,
                                     "error: %s: %s" % (type(exc).__name__, exc), stage="finalize")]
        for c in dynamic_checks:
            if not c.get("ok"):
                blockers.append("%s 未通过（%s）" % (c.get("name"), c.get("detail")))
    if (today - d).days < 5:
        blockers.append("业务日未满入库尾期 5 天（today-%s）" % (today - d).days)
    return blockers, dynamic_checks


def finalize_blockers(conn, warehouse_code, biz_date, today=None, now=None):
    """返回不能 finalize 的原因列表；空列表表示三张 fact 的 scope 内全部门禁通过。

    门：settled 且当前 revision run=done；settle 对账无失败且无未声明占位；finalize 当刻
    R6 跨仓可加总、现算只读对账、来源稳定观察窗（连续 2 个完整自然日无写入）、
    已走出仍生效的源窗口且来源静默全部通过；业务日至少落后入库尾期 5 天。
    R3/R4（有档案的仓日）在 settle run 的 checks 中按仓对账，差异会并入 checks.ok 并
    在此拦 finalize；无档案为不适用。R5（有 PMS 分仓快照的仓日）在 settle run 的 checks 中按仓对账，差异会并入 checks.ok 并在此拦 finalize；无快照为不适用。
    R7 在 cleanup 单独执行——本函数放行不等于允许删除任何原始行。
    """
    return _finalize_evaluation(conn, warehouse_code, biz_date, today=today, now=now)[0]


def finalize_checked(conn, warehouse_code, biz_date, operator="", today=None, now=None):
    """满足 finalize_blockers 才允许 finalize；否则抛 SettlementEngineError。"""
    if isinstance(now, datetime.datetime):
        now = now.strftime("%Y-%m-%d %H:%M:%S")
    blockers, dynamic_checks = _finalize_evaluation(
        conn, warehouse_code, biz_date, today=today, now=now)
    if blockers:
        raise SettlementEngineError("不能 finalize：%s" % "；".join(blockers))
    # 把 finalize 当刻的动态证据固化到当前 run 的 checks（保留 settle 阶段内容），
    # 让事后可以审计“凭哪些通过对账放行”；状态仍只由 ledger.finalize_settle 改。
    run = ledger.latest_settle_run(conn, warehouse_code, biz_date)
    existing = _read_checks(run) or {}
    payload = dict(existing)
    payload["finalize"] = {
        "checked_at": now or db.now_str(),
        "operator": operator or "",
        "ok": all(c.get("ok") for c in dynamic_checks),
        "checks": dynamic_checks,
    }
    conn.execute("UPDATE settle_run SET checks=? WHERE run_id=?",
                 (json.dumps(payload, ensure_ascii=False), run["run_id"]))
    conn.commit()
    return ledger.finalize_settle(conn, warehouse_code, biz_date, operator=operator, now=now)
