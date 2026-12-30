# -*- coding: utf-8 -*-
"""结算来源水位（source_watermark）：判断业务日结算后来源是否又发生了变化。

水位是每个 (仓, 业务日) 三类来源的轻量只读指纹：
- ship：biz_date 对应的发运行数、最后 updated_at、数量/金额/拣货/出库聚合；
- recv：recv_date 对应的收货行数、最后 updated_at、收货数量/金额；
- put：put_date 对应的上架行数、最后 updated_at、上架数量/金额。

用途：
1. 暂定（settled）仓日自动重算前先比水位；没变不产生新 revision；
2. finalized 仓日的水位若与定稿时不同，只告警、不自动覆盖；
3. 结算时汇总来源最后时间，配合窗口之外 + 静默门槛（window_policy）。

这不是最终对账：finalize 仍必须通过 live reconcile 全量现算；这里只负责轻量、
便宜地发现 DM 落账/更正造成的来源变化。金额聚合联 part_master 价格，因此价格变化
也能影响对应业务日的水位。
"""
import datetime
import json
import re

SOURCE_KEYS = ("ship", "recv", "put")


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _text(value):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def collect(conn, warehouse_code, biz_date):
    """只读计算 (仓, 业务日) 的来源水位，返回可 JSON 序列化的 dict。"""
    ship = conn.execute(
        "SELECT COUNT(*), MAX(updated_at), COALESCE(SUM(qty),0), COALESCE(SUM(pick_qty),0), "
        "COALESCE(SUM(out_qty),0), COALESCE(SUM(amount),0) "
        "FROM ship_lines WHERE warehouse_code=? AND biz_date=?",
        (warehouse_code, biz_date),
    ).fetchone()
    recv = conn.execute(
        "SELECT COUNT(*), MAX(l.updated_at), COALESCE(SUM(l.qty_recv),0), "
        "COALESCE(SUM(COALESCE(l.qty_recv,0)*COALESCE(p.price,0)),0) "
        "FROM inbound_lines l LEFT JOIN part_master p ON TRIM(l.part_code)=p.sku "
        "WHERE l.warehouse_code=? AND l.recv_date=?",
        (warehouse_code, biz_date),
    ).fetchone()
    put = conn.execute(
        "SELECT COUNT(*), MAX(l.updated_at), COALESCE(SUM(l.qty_put),0), "
        "COALESCE(SUM(COALESCE(l.qty_put,0)*COALESCE(p.price,0)),0) "
        "FROM inbound_lines l LEFT JOIN part_master p ON TRIM(l.part_code)=p.sku "
        "WHERE l.warehouse_code=? AND l.put_date=?",
        (warehouse_code, biz_date),
    ).fetchone()
    return {
        "version": 1,
        "ship": {
            "rows": int(ship[0] or 0), "last": _text(ship[1]),
            "qty": round(float(ship[2] or 0), 4), "pick_qty": round(float(ship[3] or 0), 4),
            "out_qty": round(float(ship[4] or 0), 4), "amount": round(float(ship[5] or 0), 2),
        },
        "recv": {
            "rows": int(recv[0] or 0), "last": _text(recv[1]),
            "qty": round(float(recv[2] or 0), 4), "amount": round(float(recv[3] or 0), 2),
        },
        "put": {
            "rows": int(put[0] or 0), "last": _text(put[1]),
            "qty": round(float(put[2] or 0), 4), "amount": round(float(put[3] or 0), 2),
        },
    }


def to_text(watermark):
    return _canonical(watermark)


def from_text(raw):
    """解析 settle_run.source_watermark；空/非法返回 None（调用方按缺失保守处理）。"""
    if isinstance(raw, dict):
        return raw
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("version") == 1 else None


def same(a, b):
    """两个水位是否等价；任一侧缺失/非法均为不同。"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return _canonical(a) == _canonical(b)


_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$"
)


def _parse_timestamp(text):
    """解析来源时间戳；兼容生产 Python 3.6（没有 fromisoformat）。

    只接受 ISO 风格的「日期 时间」或「日期T时间」，可选小数秒与 Z/±HH:MM 时区。
    返回 naive 本地时间；无法解析抛 ValueError，由调用方按 invalid 保守处理。
    """
    match = _TS_RE.match(text or "")
    if not match:
        raise ValueError("invalid timestamp: %r" % (text,))
    day, clock, fraction, zone = match.groups()
    dt = datetime.datetime.strptime(day + " " + clock, "%Y-%m-%d %H:%M:%S")
    if fraction:
        dt = dt.replace(microsecond=int((fraction + "000000")[:6]))
    if zone:
        if zone == "Z":
            offset = "+0000"
        else:
            offset = zone.replace(":", "")
        aware = datetime.datetime.strptime(
            day + " " + clock + " " + offset, "%Y-%m-%d %H:%M:%S %z"
        )
        if fraction:
            aware = aware.replace(microsecond=dt.microsecond)
        return aware.astimezone().replace(tzinfo=None)
    return dt


def latest_change(watermark, now):
    """取三类来源最后变更时间中最新者。

    返回 (last_datetime_or_None, invalid_raw_values, age_minutes_or_None)。
    now 为 naive 本地时间（或带时区，会转换成本地 naive）。空/untracked 不参与；
    任一非空时间不可解析时 invalid 非空，调用方应保守拦截。
    """
    if now is not None:
        if now.tzinfo is not None:
            now = now.astimezone().replace(tzinfo=None)
    last = None
    invalid = []
    for key in SOURCE_KEYS:
        raw = ((watermark or {}).get(key) or {}).get("last")
        text = _text(raw)
        if text is None:
            continue
        try:
            dt = _parse_timestamp(text)
        except ValueError:
            invalid.append(text)
            continue
        if last is None or dt > last:
            last = dt
    age = None
    if last is not None and now is not None:
        age = (now - last).total_seconds() / 60.0
    return last, invalid, age
