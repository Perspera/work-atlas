# -*- coding: utf-8 -*-
"""入库总览共享数据口径：规范入库行 + 订单类型白名单 + 来源库房映射。

- 订单类型：设计口径只统计常规订单入库 / SR订单入库（ASN.TYPE 01/04），
  其他类型（零售、调拨、托管、紧急补库、退货等）不进入入库总览统计。
- 规范入库行：WMWHSE1 等仓同时存在 legacy（旧 WMS 文件）与 dm 行时，同一业务行
  （收货单号 + 批次号 + 备件编码 + LPN + 收货时间）优先取 dm，legacy 仅作历史兜底，
  避免重复计数；其他仓仅 dm 行不受影响。
- 只用于入库总览读取层，不改 DM 落账与结算事实表。
"""
from __future__ import annotations

from backend.domain.inbound_flow import _source_of_unshipped

INBOUND_ORDER_TYPES = ("常规订单入库", "SR订单入库")


def _marks(values):
    return ",".join(["?"] * len(values))


def canonical_from(codes, inner_filter="", inner_params=(), table="inbound_lines"):
    """返回 (FROM 子查询, 前置参数)。

    子查询别名为 l，包含 inbound_lines 的全部列，并已做：
    1) 仓库范围限定 + authority IN ('dm','legacy')；
    2) 按业务键去重（dm 优先）；
    3) 订单类型白名单过滤。

    ``inner_filter`` 是可选的去重前过滤条件（只接受内部拼好的 SQL 片段，
    值走 ``inner_params`` 参数化）。日期查询把 ``recv_date`` 条件下推到窗口
    函数之前，可命中 (warehouse_code, recv_date) 索引，避免每次都对全表做
    ROW_NUMBER 去重（实测单日查询 1.5s → 50ms）。业务键包含 recv_time，
    同一键的重复行 recv_date 一致，因此下推不会改变去重结果。
    ``table`` 可传 ``main.inbound_lines`` 绕过请求连接上的 TEMP VIEW 做全仓汇总。
    """
    codes = list(codes or [])
    if not codes:
        return "(SELECT * FROM %s WHERE 1=0) l" % table, []
    extra = (" AND " + inner_filter) if inner_filter else ""
    sql = (
        "(SELECT p.* FROM ("
        "SELECT l.*, ROW_NUMBER() OVER ("
        "PARTITION BY l.warehouse_code, TRIM(COALESCE(l.recv_no, '')), "
        "TRIM(COALESCE(l.batch_no, '')), TRIM(COALESCE(l.part_code, '')), "
        "TRIM(COALESCE(l.lpn, '')), COALESCE(l.recv_time, '') "
        "ORDER BY CASE WHEN l.authority = 'dm' THEN 0 ELSE 1 END, l.id DESC"
        ") AS _in_row_num FROM %s l "
        "WHERE l.warehouse_code IN (%s) AND l.authority IN ('dm', 'legacy')%s"
        ") p WHERE p._in_row_num = 1 "
        "AND TRIM(COALESCE(p.order_type, '')) IN (%s)) l"
        % (table, _marks(codes), extra, _marks(INBOUND_ORDER_TYPES))
    )
    return sql, codes + list(inner_params) + list(INBOUND_ORDER_TYPES)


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
