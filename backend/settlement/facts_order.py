"""M4 发运主指标日结事实 builder：fact_order_day（仓 × 业务日）。

口径 = `backend/domain/rules.py:kpi(conn, biz_date, None, True)` 在**单仓作用域**下的返回值：
- 在专用连接上临时建 `temp.ship_lines` 视图，只保留 `warehouse_code = 本仓` 的行，
  再调用 kpi；`rules.kpi` 的“登记口径”（已登记波次内的订单组）保持不变，不复制/不改写其 SQL。
- 计算结束（无论成功失败）都清理本连接的临时视图，不污染后续查询或请求连接。
- 16 个指标字段（groups/lines/amount/picked/checked/out→out_lines/各 rate/ship_groups/
  waves/pending_waves/tms_waves/tms_rate/pending）原样落库；amount 单位元。
- 每次写入是新的 provisional revision；写完由结算引擎 R1 重新执行 kpi 并逐字段核对。
"""
import datetime
import json
import re

from backend.core import db
from backend.core import warehouses

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 库内列 -> rules.kpi 返回键（顺序与建表列一致）
FIELDS = (
    ("groups", "groups", int),
    ("lines", "lines", int),
    ("amount", "amount", float),
    ("picked", "picked", int),
    ("checked", "checked", int),
    ("out_lines", "out", int),
    ("out_rate", "out_rate", float),
    ("picked_rate", "picked_rate", float),
    ("checked_rate", "checked_rate", float),
    ("ship_groups", "ship_groups", int),
    ("ship_rate", "ship_rate", float),
    ("waves", "waves", int),
    ("pending_waves", "pending_waves", int),
    ("tms_waves", "tms_waves", int),
    ("tms_rate", "tms_rate", float),
    ("pending", "pending", int),
)
RATE_FIELDS = ("out_rate", "picked_rate", "checked_rate", "ship_rate", "tms_rate")


class OrderFactError(Exception):
    """参数或状态错误。"""


def _check(warehouse_code, biz_date, revision=None):
    warehouse_code = (warehouse_code or "").strip()
    if not warehouse_code:
        raise OrderFactError("warehouse_code 不能为空")
    if not isinstance(biz_date, str) or not _DATE_RE.match(biz_date):
        raise OrderFactError("biz_date 必须是 YYYY-MM-DD：%r" % (biz_date,))
    try:
        datetime.datetime.strptime(biz_date, "%Y-%m-%d")
    except ValueError:
        raise OrderFactError("biz_date 不是合法日期：%r" % (biz_date,))
    if revision is not None:
        try:
            revision = int(revision)
        except (TypeError, ValueError):
            raise OrderFactError("revision 必须是正整数")
        if revision < 1:
            raise OrderFactError("revision 必须是正整数")
    return warehouse_code, biz_date, revision


def compute_order_day(conn, warehouse_code, biz_date):
    """按单仓作用域计算当日 kpi（不写库）。返回 dict，含 16 个指标字段。"""
    warehouse_code, biz_date, _ = _check(warehouse_code, biz_date)
    from backend.domain import rules  # 延迟导入：domain 依赖链较重，避免模块加载期耦合

    warehouses.clear_session_scope(conn)
    try:
        conn.execute(
            "CREATE TEMP VIEW ship_lines AS SELECT * FROM main.ship_lines "
            "WHERE warehouse_code = '%s'" % warehouse_code.replace("'", "''")
        )
        raw = rules.kpi(conn, biz_date, None, True)
    finally:
        warehouses.clear_session_scope(conn)
    out = {}
    for col, key, cast in FIELDS:
        value = raw.get(key, 0)
        out[col] = cast(value or 0)
    return out


def source_watermark(conn, warehouse_code, biz_date):
    row = conn.execute(
        "SELECT MAX(updated_at) FROM main.ship_lines WHERE warehouse_code=? AND biz_date=?",
        (warehouse_code, biz_date),
    ).fetchone()
    return row[0] if row else None


def store_order_day(conn, warehouse_code, biz_date, revision, metrics, status="provisional",
                    now=None, watermark=None, payload=None):
    """写入/覆盖某一 revision 的 fact_order_day 行（同一 revision 重试幂等）。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if status not in ("provisional", "finalized"):
        raise OrderFactError("status 只能是 provisional 或 finalized")
    ts = now or db.now_str()
    m = metrics or {}
    cols = ["warehouse_code", "biz_date", "revision"] + [f[0] for f in FIELDS] + [
        "status", "source_watermark", "payload", "computed_at", "settled_at"]
    vals = [warehouse_code, biz_date, revision]
    for col, _key, cast in FIELDS:
        v = m.get(col, 0) or 0
        vals.append(float(v) if cast is float else int(v))
    vals.extend([status, watermark, payload, ts, None])
    placeholders = ",".join("?" for _ in cols)
    updates = ", ".join("%s=excluded.%s" % (c, c) for c in cols[3:])
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO fact_order_day(%s) VALUES (%s) ON CONFLICT(warehouse_code, biz_date, revision) "
            "DO UPDATE SET %s" % (",".join(cols), placeholders, updates),
            tuple(vals),
        )
    return get_order_day(conn, warehouse_code, biz_date, revision)


def get_order_day(conn, warehouse_code, biz_date, revision=None):
    """取某仓某日事实（revision=None 取最大 revision）。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if revision is None:
        row = conn.execute(
            "SELECT * FROM fact_order_day WHERE warehouse_code=? AND biz_date=? "
            "ORDER BY revision DESC LIMIT 1", (warehouse_code, biz_date)).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM fact_order_day WHERE warehouse_code=? AND biz_date=? AND revision=?",
            (warehouse_code, biz_date, revision)).fetchone()
    return dict(row) if row else None


def build_order_day(conn, warehouse_code, biz_date, revision, now=None, status="provisional"):
    """计算并写入一个 revision 的 fact_order_day；返回写入后的事实行。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    metrics = compute_order_day(conn, warehouse_code, biz_date)
    watermark = source_watermark(conn, warehouse_code, biz_date)
    payload = json.dumps(metrics, ensure_ascii=False, sort_keys=True)
    return store_order_day(conn, warehouse_code, biz_date, revision, metrics, status=status,
                           now=now, watermark=watermark, payload=payload)


def rebuild_order_day(conn, warehouse_code, biz_date, revision=None, now=None):
    """计算并写入一个 revision：revision=None 时自动取 max(revision)+1。"""
    warehouse_code, biz_date, revision = _check(warehouse_code, biz_date, revision)
    if revision is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) FROM fact_order_day WHERE warehouse_code=? AND biz_date=?",
            (warehouse_code, biz_date)).fetchone()
        revision = int(row[0] or 0) + 1
    return build_order_day(conn, warehouse_code, biz_date, revision, now=now)
