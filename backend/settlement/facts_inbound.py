"""M4 收货/上架日结事实 builder：fact_inbound_day（仓 × 业务日）。

口径（与 `backend/domain/rules.py:inbound_day_stats` 对齐，并补 16 仓隔离）：
- 收货侧：`inbound_lines.recv_date = 业务日` 且 `warehouse_code = 仓` 的全部行。
  - receive_lines = 行数（虚拟库拆行也算；不要求业务员非空）。
  - receive_qty = Σ COALESCE(qty_recv,0)。
  - receive_amount = Σ qty_recv × COALESCE(part_master.price,0)（主数据按 sku=TRIM(part_code) 关联；缺失按 0）。
  - receive_orders / suppliers / parts = 该日收货行里 TRIM 后非空的 recv_no / supplier / part_code 去重数。
- 上架侧：`inbound_lines.put_date = 业务日` 且同仓的全部行。
  - putaway_lines / putaway_qty / putaway_amount（数量用 qty_put，价格同上）。
  - putaway_orders = 该日上架行里非空 recv_no 去重数（上架/收货同行同单号）。
- 零值行也算行数；NULL 日期不归任何日；空日期返回全 0 的事实行。
- 每次写入是 provisional revision；finalized 后不再自动重算由结算引擎/账本保证（本模块只负责计算与写入）。
"""
import datetime
import re

from backend.core import db

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class InboundFactError(Exception):
    """参数或状态错误。"""


def _check(warehouse_code, biz_date, revision=None):
    warehouse_code = (warehouse_code or "").strip()
    if not warehouse_code:
        raise InboundFactError("warehouse_code 不能为空")
    if not isinstance(biz_date, str) or not _DATE_RE.match(biz_date):
        raise InboundFactError("biz_date 必须是 YYYY-MM-DD：%r" % (biz_date,))
    try:
        datetime.datetime.strptime(biz_date, "%Y-%m-%d")
    except ValueError:
        raise InboundFactError("biz_date 不是合法日期：%r" % (biz_date,))
    if revision is not None:
        try:
            revision = int(revision)
        except (TypeError, ValueError):
            raise InboundFactError("revision 必须是正整数")
        if revision < 1:
            raise InboundFactError("revision 必须是正整数")
    return warehouse_code, biz_date, revision


def compute_inbound_day(conn, warehouse_code, biz_date):
    """计算某仓某业务日的收货/上架汇总（不写库）。返回 metrics dict。"""
    warehouse_code, biz_date, _ = _check(warehouse_code, biz_date)
    recv = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.supplier, '')) <> '' THEN TRIM(l.supplier) END) AS suppliers, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.part_code, '')) <> '' THEN TRIM(l.part_code) END) AS parts "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.warehouse_code = ? AND l.recv_date = ?",
        (warehouse_code, biz_date),
    ).fetchone()
    put = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount, "
        "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(l.recv_no, '')) <> '' THEN TRIM(l.recv_no) END) AS orders "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.warehouse_code = ? AND l.put_date = ?",
        (warehouse_code, biz_date),
    ).fetchone()
    return {
        "receive_lines": int(recv["lines"] or 0),
        "receive_qty": float(recv["qty"] or 0.0),
        "receive_amount": float(recv["amount"] or 0.0),
        "putaway_lines": int(put["lines"] or 0),
        "putaway_qty": float(put["qty"] or 0.0),
        "putaway_amount": float(put["amount"] or 0.0),
        "receive_orders": int(recv["orders"] or 0),
        "putaway_orders": int(put["orders"] or 0),
        "suppliers": int(recv["suppliers"] or 0),
        "parts": int(recv["parts"] or 0),
    }


def store_inbound_day(conn, warehouse_code, biz_date, revision, metrics, status="provisional", now=None):
    """写入/覆盖某一 revision 的 fact_inbound_day 行（同一 revision 重试幂等）。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if status not in ("provisional", "finalized"):
        raise InboundFactError("status 只能是 provisional 或 finalized")
    ts = now or db.now_str()
    m = metrics or {}
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO fact_inbound_day(warehouse_code, biz_date, revision, receive_lines, receive_qty, "
            "receive_amount, putaway_lines, putaway_qty, putaway_amount, receive_orders, putaway_orders, "
            "suppliers, parts, status, computed_at, settled_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(warehouse_code, biz_date, revision) DO UPDATE SET "
            "receive_lines=excluded.receive_lines, receive_qty=excluded.receive_qty, "
            "receive_amount=excluded.receive_amount, putaway_lines=excluded.putaway_lines, "
            "putaway_qty=excluded.putaway_qty, putaway_amount=excluded.putaway_amount, "
            "receive_orders=excluded.receive_orders, putaway_orders=excluded.putaway_orders, "
            "suppliers=excluded.suppliers, parts=excluded.parts, status=excluded.status, "
            "computed_at=excluded.computed_at",
            (
                warehouse_code, biz_date, revision,
                int(m.get("receive_lines", 0)), float(m.get("receive_qty", 0.0)), float(m.get("receive_amount", 0.0)),
                int(m.get("putaway_lines", 0)), float(m.get("putaway_qty", 0.0)), float(m.get("putaway_amount", 0.0)),
                int(m.get("receive_orders", 0)), int(m.get("putaway_orders", 0)),
                int(m.get("suppliers", 0)), int(m.get("parts", 0)),
                status, ts, None,
            ),
        )
    return get_inbound_day(conn, warehouse_code, biz_date, revision)


def get_inbound_day(conn, warehouse_code, biz_date, revision=None):
    """取某仓某日事实（revision=None 取最大 revision）。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if revision is None:
        row = conn.execute(
            "SELECT * FROM fact_inbound_day WHERE warehouse_code=? AND biz_date=? ORDER BY revision DESC LIMIT 1",
            (warehouse_code, biz_date),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM fact_inbound_day WHERE warehouse_code=? AND biz_date=? AND revision=?",
            (warehouse_code, biz_date, revision),
        ).fetchone()
    return dict(row) if row else None


def rebuild_inbound_day(conn, warehouse_code, biz_date, revision=None, now=None):
    """计算并写入一个 revision：revision=None 时自动取 max(revision)+1；返回写入后的事实行。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if revision is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) FROM fact_inbound_day WHERE warehouse_code=? AND biz_date=?",
            (warehouse_code, biz_date),
        ).fetchone()
        revision = int(row[0] or 0) + 1
    metrics = compute_inbound_day(conn, warehouse_code, biz_date)
    return store_inbound_day(conn, warehouse_code, biz_date, revision, metrics, now=now)


# ===== fact_inbound_person_day（仓 × 业务日 × 人 × role）=====
# 口径对齐 rules.py:_labor_stats_compute 的收货/上架分支：
# - 人：收货按 recv_person、上架按 put_person，TRIM 后非空；日期分别按 recv_date / put_date。
# - 行数：该人当天该角色的报表行数（虚拟库拆行也算）。
# - 工时：同一人同一角色当天的时间点（recv_time / put_time，_parse_dt 可解析的）排序，
#   按 work_minutes(points, labor_gap_minutes, work_break_ranges) 累计有效分钟 ÷ 60，先保留 4 位再四舍五入 2 位
#   （等价 _labor_finish_person 的 hours_auto=round(auto,2)）。
# - 人工校正：labor_adjust(biz_date, person, role) 的 hours（role 只认 receive / putaway，不沿用 'all'）；
#   **已知限制**：labor_adjust 目前没有 warehouse_code 列，同一人同角色在多仓都有作业时会共用同一条校正工时，
#   在 labor_adjust 加仓维度前该值仅作 provisional 参考。
# - amount：金额单位**万元**（与 labor_archive.amount 一致），= 该人该角色当天 qty×调拨价 之和 ÷ 10000，保留 2 位。


def _parse_dt_compat(text):
    """与 rules._parse_dt 同口径（截前 19 位、只认空格分隔的秒级时间），但不使用 3.7+ 的 fromisoformat。

    生产系统自带 python3 是 3.6.8，无法用 fromisoformat；本模块可能被 CLI 以 3.6 调起。
    """
    if not text:
        return None
    value = str(text)[:19]
    try:
        if len(value) == 19 and value[10] == " ":
            return datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
        return datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def compute_inbound_person_day(conn, warehouse_code, biz_date):
    """计算某仓某业务日收货/上架人日明细（不写库）。返回按 (role, person) 排序的 list。"""
    warehouse_code, biz_date, _ = _check(warehouse_code, biz_date)
    from backend.domain import rules  # 延迟导入：复用现有工时/休息时段/校正口径，避免重复实现

    data = rules.inbound_day_stats(conn, biz_date, warehouse_code=warehouse_code)
    gap_cap = rules.labor_gap_minutes(conn, warehouse_code)
    breaks = rules.work_break_ranges(conn, biz_date, warehouse_code)
    adjust = {}
    for row in conn.execute(
        "SELECT person, role, hours FROM labor_adjust WHERE biz_date=? AND warehouse_code=? "
        "AND role IN ('receive','putaway') AND hours IS NOT NULL",
        (biz_date, warehouse_code),
    ):
        adjust[(str(row["person"] or "").strip(), str(row["role"]))] = float(row["hours"] or 0)

    out = []
    for role in ("receive", "putaway"):
        for person, info in (data.get(role) or {}).items():
            person = str(person or "").strip()
            if not person:
                continue
            points = []
            for raw in info.get("times") or []:
                point = _parse_dt_compat(raw)
                if point is not None:
                    points.append(point)
            points.sort()
            hours_auto = round(round(rules.work_minutes(points, gap_cap, breaks) / 60.0, 4), 2)
            adjusted = adjust.get((person, role))
            hours_used = round(adjusted, 2) if adjusted is not None else hours_auto
            out.append(
                {
                    "person": person,
                    "role": role,
                    "rows": int(info.get("rows") or 0),
                    "hours_auto": hours_auto,
                    "hours_used": hours_used,
                    "amount": round(float(info.get("amount") or 0) / 10000.0, 2),
                }
            )
    out.sort(key=lambda x: (x["role"], x["person"]))
    return out


def get_inbound_person_day(conn, warehouse_code, biz_date, revision=None):
    """取某仓某日人日事实（revision=None 取最大 revision），返回 list（无行返回 []）。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if revision is None:
        row = conn.execute(
            "SELECT MAX(revision) FROM fact_inbound_person_day WHERE warehouse_code=? AND biz_date=?",
            (warehouse_code, biz_date),
        ).fetchone()
        if not row or row[0] is None:
            return []
        revision = int(row[0])
    rows = conn.execute(
        "SELECT warehouse_code, biz_date, revision, person, role, rows, hours_auto, hours_used, amount "
        "FROM fact_inbound_person_day WHERE warehouse_code=? AND biz_date=? AND revision=? "
        "ORDER BY role, person",
        (warehouse_code, biz_date, revision),
    ).fetchall()
    return [dict(r) for r in rows]


def store_inbound_person_day(conn, warehouse_code, biz_date, revision, rows, now=None):
    """整版写入某 revision 的人日事实（先删该 revision 旧行再插入；同一 revision 重试幂等）。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM fact_inbound_person_day WHERE warehouse_code=? AND biz_date=? AND revision=?",
            (warehouse_code, biz_date, revision),
        )
        for item in rows or []:
            person = str(item.get("person") or "").strip()
            role = str(item.get("role") or "").strip()
            if not person or role not in ("receive", "putaway"):
                raise InboundFactError("人日事实行需要非空 person 且 role ∈ {receive, putaway}")
            conn.execute(
                "INSERT INTO fact_inbound_person_day(warehouse_code, biz_date, revision, person, role, rows, "
                "hours_auto, hours_used, amount) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    warehouse_code, biz_date, revision, person, role,
                    int(item.get("rows") or 0), float(item.get("hours_auto") or 0.0),
                    float(item.get("hours_used") or 0.0), float(item.get("amount") or 0.0),
                ),
            )
    return get_inbound_person_day(conn, warehouse_code, biz_date, revision)


def rebuild_inbound_person_day(conn, warehouse_code, biz_date, revision=None, now=None):
    """计算并写入一个 revision 的人日事实：revision=None 时取 max(revision)+1。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if revision is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) FROM fact_inbound_person_day WHERE warehouse_code=? AND biz_date=?",
            (warehouse_code, biz_date),
        ).fetchone()
        revision = int(row[0] or 0) + 1
    rows = compute_inbound_person_day(conn, warehouse_code, biz_date)
    return store_inbound_person_day(conn, warehouse_code, biz_date, revision, rows, now=now)
