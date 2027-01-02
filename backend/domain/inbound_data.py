# -*- coding: utf-8 -*-
"""入库总览共享数据口径：规范入库行 + 订单类型白名单 + 来源库房映射。

- 订单类型：设计口径只统计常规订单入库 / SR订单入库（ASN.TYPE 01/04），
  其他类型（零售、调拨、托管、紧急补库、退货等）不进入入库总览统计。
- 规范入库行：WMWHSE1 等仓同时存在 legacy（旧 WMS 文件）与 dm 行时，同一业务行
  （收货单号 + 批次号 + 备件编码 + LPN + 收货时间）优先取 dm，legacy 仅作历史兜底，
  避免重复计数；其他仓仅 dm 行不受影响。
- 性能：全表 ROW_NUMBER 去重在 20 万行规模下单次约 1.5s，而入库总览一次加载会
  调用 7+ 次。因此把去重+白名单结果物化到 main.inbound_canonical，由
  agg_counters.inbound_seq（inbound_lines 写入触发器推进）驱动按需重建一次；
  物化表不可用（旧测试库/只读连接/异常）时回退窗口函数 SQL，口径不变。
- 只用于入库总览读取层，不改 DM 落账与结算事实表。
"""
from __future__ import annotations

import threading

from backend.core import db
from backend.domain.inbound_flow import _source_of_unshipped

INBOUND_ORDER_TYPES = ("常规订单入库", "SR订单入库")

# 备件价格/名称映射进程内缓存：part_master 28 万行全表读入约 0.4s，而入库看板
# 快照聚合每分钟都会重算一次；按 part_master 签名（行数/价格和/名称长度和/
# 更新时间）失效，签名本身只扫一次索引/表约几十毫秒。
_PART_CACHE = {}
_PART_CACHE_LOCK = threading.Lock()
_PART_CACHE_MAX = 8


def _conn_main_path(conn):
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if str(row[1]) == "main":
                return str(row[2] or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _part_cache_key(conn):
    path = _conn_main_path(conn)
    if not path:
        return None
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(price), 0) AS s, "
            "COALESCE(SUM(COALESCE(LENGTH(part_name), 0)), 0) AS n, "
            "COALESCE(MAX(updated_at), '') AS u FROM main.part_master"
        ).fetchone()
    except Exception:  # noqa: BLE001 - 极简测试库缺表/缺列
        return None
    return (
        path, int(row[0] or 0), round(float(row[1] or 0.0), 4),
        int(row[2] or 0), str(row[3] or ""),
    )


def load_part_maps(conn):
    """返回 (prices, names) 只读映射；调用方不得修改返回的 dict。"""
    key = _part_cache_key(conn)
    if key is not None:
        with _PART_CACHE_LOCK:
            hit = _PART_CACHE.get(key)
            if hit is not None:
                return hit
    prices = {}
    names = {}
    try:
        rows = conn.execute(
            "SELECT sku, COALESCE(price, 0), part_name FROM main.part_master"
        ).fetchall()
    except Exception:  # noqa: BLE001 - 旧库/极简库可能没有 part_name
        try:
            rows = conn.execute(
                "SELECT sku, COALESCE(price, 0) FROM main.part_master"
            ).fetchall()
        except Exception:  # noqa: BLE001
            rows = []
    for row in rows:
        sku = str(row[0] or "").strip()
        if not sku:
            continue
        try:
            prices[sku] = float(row[1] or 0.0)
        except (TypeError, ValueError):
            prices[sku] = 0.0
        names[sku] = str(row[2] or "") if len(row) > 2 else ""
    if key is not None:
        with _PART_CACHE_LOCK:
            if len(_PART_CACHE) >= _PART_CACHE_MAX:
                _PART_CACHE.clear()
            _PART_CACHE[key] = (prices, names)
    return prices, names

_CANONICAL_COLUMNS = (
    "id", "warehouse_code", "recv_no", "batch_no", "part_code", "part_name", "lpn",
    "order_type", "authority", "qty_recv", "qty_put", "recv_time", "recv_date", "put_time", "put_date",
    "suggest_loc", "supplier", "ext_no", "zone_code", "zone_name", "recv_person", "put_person",
)


def _marks(values):
    return ",".join(["?"] * len(values))


def _inbound_seq(conn):
    try:
        row = conn.execute(
            "SELECT value FROM main.agg_counters WHERE name='inbound_seq'"
        ).fetchone()
    except Exception:  # noqa: BLE001 - 极简测试库缺写入序号表
        return None
    if row is None:
        return None
    return int(row[0] or 0)


def _rebuild_canonical(conn, seq):
    conn.execute("DELETE FROM main.inbound_canonical")
    conn.execute(
        "INSERT INTO main.inbound_canonical(%s) "
        "SELECT %s FROM ("
        "SELECT l.*, ROW_NUMBER() OVER ("
        "PARTITION BY l.warehouse_code, TRIM(COALESCE(l.recv_no, '')), "
        "TRIM(COALESCE(l.batch_no, '')), TRIM(COALESCE(l.part_code, '')), "
        "TRIM(COALESCE(l.lpn, '')), COALESCE(l.recv_time, '') "
        "ORDER BY CASE WHEN l.authority = 'dm' THEN 0 ELSE 1 END, l.id DESC"
        ") AS _in_row_num FROM main.inbound_lines l "
        "WHERE l.authority IN ('dm', 'legacy')"
        ") p WHERE p._in_row_num = 1 "
        "AND TRIM(COALESCE(p.order_type, '')) IN (%s)"
        % (
            ", ".join(_CANONICAL_COLUMNS),
            ", ".join("p." + col for col in _CANONICAL_COLUMNS),
            _marks(INBOUND_ORDER_TYPES),
        ),
        list(INBOUND_ORDER_TYPES),
    )
    conn.execute(
        "INSERT INTO main.inbound_canonical_state(id, inbound_seq, built_at) VALUES(1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET inbound_seq=excluded.inbound_seq, built_at=excluded.built_at",
        (int(seq), db.now_str()),
    )
    return True


def ensure_canonical(conn):
    """确保 main.inbound_canonical 与 inbound_lines 当前写入序号一致；可用返回 True。

    已在事务中（如 rollup.refresh_inbound）时就地重建，不另开事务；失败/只读/缺表
    返回 False，调用方回退到窗口函数去重 SQL。
    """
    if conn is None:
        return False
    try:
        seq = _inbound_seq(conn)
        if seq is None:
            return False
        state = conn.execute(
            "SELECT inbound_seq FROM main.inbound_canonical_state WHERE id=1"
        ).fetchone()
        if state is not None and int(state[0] or 0) == seq:
            return True
        if getattr(conn, "in_transaction", False):
            return _rebuild_canonical(conn, seq)
        with db.transaction(conn):
            seq = _inbound_seq(conn)
            if seq is None:
                return False
            state = conn.execute(
                "SELECT inbound_seq FROM main.inbound_canonical_state WHERE id=1"
            ).fetchone()
            if state is not None and int(state[0] or 0) == seq:
                return True
            return _rebuild_canonical(conn, seq)
    except Exception:  # noqa: BLE001 - 物化不可用不阻断读取，回退窗口 SQL
        return False


def canonical_from(codes, inner_filter="", inner_params=(), table="inbound_lines", conn=None, authority=None):
    """返回 (FROM 子查询, 前置参数)。

    子查询别名为 l，包含 inbound_lines 的全部列，并已做：
    1) 仓库范围限定 + authority IN ('dm','legacy')；
    2) 按业务键去重（dm 优先）；可选按 authority 精确过滤（如已收未上架只看 dm）；
    3) 订单类型白名单过滤。

    传入 ``conn`` 且物化表 ``main.inbound_canonical`` 可用时直接读物化表（按
    ``inbound_seq`` 按需重建一次），无需再对全表做窗口去重；否则回退窗口函数 SQL。

    ``inner_filter`` 是可选的过滤条件（只接受内部拼好的 SQL 片段，值走
    ``inner_params`` 参数化），物化路径下命中 (warehouse_code, recv_date) 索引；
    回退路径下条件下推到窗口函数之前，同样避免全表去重。业务键包含 recv_time，
    同一键的重复行 recv_date 一致，因此下推不会改变去重结果。
    ``table`` 可传 ``main.inbound_lines`` 绕过请求连接上的 TEMP VIEW 做全仓汇总
    （仅回退路径使用；物化表本身就是全仓）。
    """
    codes = list(codes or [])
    if not codes:
        return "(SELECT * FROM %s WHERE 1=0) l" % table, []
    authority = str(authority or "").strip().lower() or None
    if conn is not None and ensure_canonical(conn):
        parts = [
            "l.warehouse_code IN (%s)" % _marks(codes),
            "TRIM(COALESCE(l.order_type, '')) IN (%s)" % _marks(INBOUND_ORDER_TYPES),
        ]
        params = list(codes) + list(INBOUND_ORDER_TYPES)
        if authority:
            parts.append("l.authority = ?")
            params.append(authority)
        if inner_filter:
            parts.append(inner_filter)
            params.extend(inner_params)
        sql = (
            "(SELECT * FROM main.inbound_canonical l "
            "WHERE %s) l" % " AND ".join(parts)
        )
        return sql, params
    extra = (" AND " + inner_filter) if inner_filter else ""
    auth_sql = "l.authority = ?" if authority else "l.authority IN ('dm', 'legacy')"
    auth_params = [authority] if authority else []
    sql = (
        "(SELECT p.* FROM ("
        "SELECT l.*, ROW_NUMBER() OVER ("
        "PARTITION BY l.warehouse_code, TRIM(COALESCE(l.recv_no, '')), "
        "TRIM(COALESCE(l.batch_no, '')), TRIM(COALESCE(l.part_code, '')), "
        "TRIM(COALESCE(l.lpn, '')), COALESCE(l.recv_time, '') "
        "ORDER BY CASE WHEN l.authority = 'dm' THEN 0 ELSE 1 END, l.id DESC"
        ") AS _in_row_num FROM %s l "
        "WHERE l.warehouse_code IN (%s) AND %s%s"
        ") p WHERE p._in_row_num = 1 "
        "AND TRIM(COALESCE(p.order_type, '')) IN (%s)) l"
        % (table, _marks(codes), auth_sql, extra, _marks(INBOUND_ORDER_TYPES))
    )
    return sql, codes + auth_params + list(inner_params) + list(INBOUND_ORDER_TYPES)


def source_of_receipt(order_type, ext_no):
    """入库总览来源库房：收货/上架来源按订单类型 + 外部单号前缀统一映射。"""
    kind = str(order_type or "").strip()
    if "SR" in kind.upper():
        return "重庆长安（SR订单入库）"
    raw_ext = str(ext_no or "").strip()
    prefix = raw_ext.upper()[:2]
    if kind.startswith("常规") and prefix == "20":
        return "重庆长安（订单入库）"
    return _source_of_unshipped(raw_ext)
