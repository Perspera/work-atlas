# -*- coding: utf-8 -*-
"""finalize 前的来源稳定观察窗门禁（07 §4.2 / 11 §6.2）。

规则（确定性口径）：
- 以本地日期 today 为基准，要求 biz_date 对应的来源在 today 之前最近
  ``STABILITY_IDLE_DAYS``（2）个完整自然日内没有任何写入。
- 即最后变更时间（updated_at）必须早于 ``today - 2 天`` 的 00:00:00；
  等价于最后变更日期 <= today - 3。
- 来源范围：
  * 发运：``ship_lines WHERE warehouse_code=? AND biz_date=?``；
  * 入库：``inbound_lines WHERE warehouse_code=? AND (recv_date=? OR put_date=?)``，
    收货/上架任一侧变化都会影响该日入库日汇或人日事实，因此都纳入。
- 没有任何来源行的空日视为稳定（空日合法；R8 在结算阶段拦截“从有到空”，
  清理又必须先 finalized，所以不会出现删行导致的假稳定）。
- updated_at 是 DM 落账实际写入时间（仅变化行刷新，见 db.SCHEMA 注释）。它为空表示
  该行从未被跟踪写入：旧 wms_file 行来自已停用的旧 WMS 导入、保持冻结；DM 接管后未被
  修改过的行也不会写 updated_at。故空值不视为“最近变更”，但会累计为 untracked_rows
  写入证据并明示。若之后任何写入触及该行，updated_at 会被刷新并进入观察窗。
- 非空 updated_at 必须可解析且早于 cutoff；不可解析时保守拦截。
- 本门禁只认证日结事实；清理 R7 对 unknown_last_change 的行仍整天跳过，finalize
  放行不等于允许删除这些行。
"""
import datetime

from backend.settlement import ledger

STABILITY_IDLE_DAYS = 2
CHECK_NAME = "FINALIZE_source_stability"


def _coerce_today(today=None):
    if today is None:
        return datetime.date.today()
    if isinstance(today, datetime.datetime):
        return today.date()
    if isinstance(today, datetime.date):
        return today
    return datetime.datetime.strptime(str(today), "%Y-%m-%d").date()


def _parse_day(text):
    try:
        return datetime.datetime.strptime(str(text).strip()[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _read_ship(conn, warehouse_code, biz_date):
    row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(updated_at) AS last_change, "
        "SUM(CASE WHEN updated_at IS NULL OR TRIM(updated_at)='' THEN 1 ELSE 0 END) AS missing "
        "FROM ship_lines WHERE warehouse_code=? AND biz_date=?",
        (warehouse_code, biz_date),
    ).fetchone()
    return row


def _read_inbound(conn, warehouse_code, biz_date):
    row = conn.execute(
        "SELECT COUNT(*) AS n, MAX(updated_at) AS last_change, "
        "SUM(CASE WHEN updated_at IS NULL OR TRIM(updated_at)='' THEN 1 ELSE 0 END) AS missing "
        "FROM inbound_lines WHERE warehouse_code=? AND (recv_date=? OR put_date=?)",
        (warehouse_code, biz_date, biz_date),
    ).fetchone()
    return row


def evaluate(conn, warehouse_code, biz_date, today=None):
    """评估一个 (仓, 业务日) 的来源稳定观察窗。

    返回 dict：ok / check（可直接并入 settle_run checks）/ today / cutoff_date /
    idle_days / sources / untracked_rows / blockers。
    """
    today = _coerce_today(today)
    cutoff = today - datetime.timedelta(days=STABILITY_IDLE_DAYS)
    blockers = []
    sources = {}
    untracked_total = 0
    for name, fn, label in (
        ("ship_lines", _read_ship, "发运来源 ship_lines"),
        ("inbound_lines", _read_inbound, "入库来源 inbound_lines"),
    ):
        row = fn(conn, warehouse_code, biz_date)
        n = int(row["n"] or 0)
        missing = int(row["missing"] or 0)
        last_change = row["last_change"]
        info = {"rows": n, "untracked_rows": missing, "last_change": last_change}
        untracked_total += missing
        if n == 0:
            info["status"] = "empty"
        elif last_change is None or not str(last_change).strip():
            # 从未被跟踪写入：不是“最近变更”，在证据中明示 untracked_rows。
            info["status"] = "untracked"
        else:
            last_day = _parse_day(last_change)
            if last_day is None:
                info["status"] = "invalid_timestamp"
                blockers.append("%s 的 updated_at=%r 无法解析，无法证明近 %d 个自然日无变更"
                                % (label, last_change, STABILITY_IDLE_DAYS))
            else:
                info["last_change_day"] = last_day.isoformat()
                info["status"] = "changed_in_window" if last_day >= cutoff else "stable"
                if last_day >= cutoff:
                    blockers.append("%s 近 %d 个自然日仍有变更（最后变更 %s，要求早于 %s）"
                                    % (label, STABILITY_IDLE_DAYS, last_change, cutoff.isoformat()))
        sources[name] = info
    ok = not blockers
    detail = ("idle_days=%d today=%s cutoff=%s ship_rows=%d ship_last=%s inbound_rows=%d inbound_last=%s "
              "untracked_rows=%d") % (
        STABILITY_IDLE_DAYS, today.isoformat(), cutoff.isoformat(),
        sources["ship_lines"]["rows"], sources["ship_lines"]["last_change"],
        sources["inbound_lines"]["rows"], sources["inbound_lines"]["last_change"],
        untracked_total,
    )
    check = {
        "name": CHECK_NAME,
        "ok": bool(ok),
        "detail": detail,
        "skipped": False,
        "deferred": False,
        "not_applicable": False,
        "out_of_scope": False,
        "stage": "finalize",
    }
    return {
        "ok": bool(ok),
        "check": check,
        "today": today.isoformat(),
        "cutoff_date": cutoff.isoformat(),
        "idle_days": STABILITY_IDLE_DAYS,
        "sources": sources,
        "untracked_rows": untracked_total,
        "blockers": blockers,
    }


def audit_finalized(conn, today=None):
    """只读复核所有 finalized 仓日是否满足当前稳定观察窗门禁。"""
    today = _coerce_today(today)
    rows = conn.execute(
        "SELECT warehouse_code, biz_date, current_revision, finalized_at, finalized_by "
        "FROM settle_state WHERE status='finalized' ORDER BY biz_date, warehouse_code"
    ).fetchall()
    items = []
    for row in rows:
        ev = evaluate(conn, row["warehouse_code"], row["biz_date"], today=today)
        items.append({
            "warehouse_code": row["warehouse_code"],
            "biz_date": row["biz_date"],
            "current_revision": row["current_revision"],
            "finalized_at": row["finalized_at"],
            "finalized_by": row["finalized_by"],
            "ok": ev["ok"],
            "blockers": ev["blockers"],
            "sources": ev["sources"],
        })
    stable = sum(1 for item in items if item["ok"])
    return {
        "today": today.isoformat(),
        "idle_days": STABILITY_IDLE_DAYS,
        "cutoff_date": (today - datetime.timedelta(days=STABILITY_IDLE_DAYS)).isoformat(),
        "total": len(items),
        "stable": stable,
        "unstable": len(items) - stable,
        "items": items,
    }


def reopen_unstable_finalized(conn, operator, reason, today=None):
    """把不满足稳定观察窗的 finalized 仓日重开（reopened），保留审计原因。"""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("重开不稳定 finalized 仓日必须填写原因")
    report = audit_finalized(conn, today=today)
    reopened = []
    for item in report["items"]:
        if item["ok"]:
            continue
        st = ledger.reopen_settle(
            conn, item["warehouse_code"], item["biz_date"], reason,
            operator=operator, now=None,
        )
        reopened.append({
            "warehouse_code": item["warehouse_code"],
            "biz_date": item["biz_date"],
            "from_revision": item["current_revision"],
            "status": st["status"],
            "blockers": item["blockers"],
        })
    return {
        "today": report["today"],
        "cutoff_date": report["cutoff_date"],
        "audited": report["total"],
        "stable": report["stable"],
        "unstable": report["unstable"],
        "reopened": len(reopened),
        "items": reopened,
    }
