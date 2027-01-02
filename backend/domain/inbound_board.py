# -*- coding: utf-8 -*-
"""入库总览 · 设计图稿 v11 版块聚合（只读）。

给前端「入库总览（图稿版）」提供以下版块（/api/inbound/board）：
- 状态快照：在途 / 今日已到（按中心仓 + 车次明细，含 单箱补录 / 同车整车单 / 人工预计到货时间）、
  已装箱未发运（按来源库房）、未收结余（按来源库房 / 按订单日期）。
- 5 类预警卡及明细（在途超期未确认 / 超期未装载 / 已确认未收货超期 / 未收超期 / 已收未上架超期）。
- 每日收货/上架（行数、金额）趋势（本月 1 日 ~ 业务日，来自 inbound_lines 实时）。

口径与设计图稿一致（详见 docs/入库总览_设计图稿交接_2026-12-30/03_数据口径与来源.md）：
- 阈值按仓可配：只对已确认生效的仓（dm_alert_active + dm_alert_confirmations）计算和展示预警；
  未确认的仓不参与超期计算、不展示预警（2A 口径），确认后逐仓生效。
- 时间比较用「数据时点 now vs 事件时间」的差值（小时精度），展示的「已等天数/已到小时」取整。
- 车次 = 装载单 − 单箱补录；单箱补录 = 箱数 ≤2 且 同车牌同中心仓 ±24h 内存在箱数 ≥20 的整车装载单。
- 在途超期未确认按装载单（一个装载号代表一个车次）判断，仅剩 1-2 箱未确认的小载不计预警；
  已确认未收货超期与未收超期按 ASN 状态剔除已完成（9）/已关闭（11）的订单。
- 人工「预计到货时间」存主库 inbound_load_eta（warehouse_code, load_id, eta_date, eta_half）。
"""
import datetime
import os
import sqlite3
import threading
import time

from backend.core import db
from backend.core import snapshots
from backend.domain import inbound_data
from backend.domain.inbound_flow import (
    ALERT_DEFAULTS, _DEFAULTS, _parse_dt, _source_of_unreceived,
    _source_of_unshipped, _center_of, UNKNOWN_CENTER,
)

_ALERT_KEYS = [item[0] for item in ALERT_DEFAULTS]
_TITLES = {item[0]: item[1] for item in ALERT_DEFAULTS}
_UNIT_NAMES = {item[0]: item[3] for item in ALERT_DEFAULTS}       # 天 / 小时
_UNIT_LABELS = {item[0]: item[4] for item in ALERT_DEFAULTS}     # 车 / 箱 / 单 / 行
_DEFAULT_VALUES = {item[0]: float(item[2]) for item in ALERT_DEFAULTS}

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 120.0
_CACHE_MAX = 32


def clear_board_cache():
    with _CACHE_LOCK:
        _CACHE.clear()


def _in_clause(codes):
    return ",".join(["?"] * len(codes))


def _r(value, digits=4):
    return round(float(value or 0.0), digits)


def _iso(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def _day(value):
    dt = _parse_dt(value)
    return dt.date() if dt else None


# ---------------------------------------------------------------------------
# 读取辅助
# ---------------------------------------------------------------------------
def _load_parts(conn):
    return inbound_data.load_part_maps(conn)


def _load_eta(conn, codes):
    out = {}
    if not codes:
        return out
    try:
        rows = conn.execute(
            "SELECT warehouse_code, load_id, eta_date, eta_half FROM inbound_load_eta "
            "WHERE warehouse_code IN (%s)" % _in_clause(codes), list(codes)).fetchall()
        for row in rows:
            key = (str(row[0] or ""), str(row[1] or ""))
            out[key] = (str(row[2] or ""), str(row[3] or ""))
    except sqlite3.Error:
        pass
    return out


def _threshold_map(sconn, codes):
    """每仓每类阈值的生效值：只对已确认仓启用；未确认仓禁用（不参与预警）。"""
    confirmed = set()
    try:
        for row in sconn.execute(
                "SELECT warehouse_code FROM dm_alert_confirmations WHERE warehouse_code IN (%s)"
                % _in_clause(codes), list(codes)):
            confirmed.add(str(row[0] or ""))
    except sqlite3.Error:
        pass
    active = {}
    try:
        for row in sconn.execute(
                "SELECT a.warehouse_code, a.alert_key, a.threshold_value, a.enabled FROM dm_alert_active a "
                "JOIN dm_alert_confirmations c ON c.warehouse_code = a.warehouse_code "
                "WHERE a.warehouse_code IN (%s)" % _in_clause(codes), list(codes)):
            try:
                active[(str(row[0] or ""), str(row[1] or ""))] = (float(row[2] or 0.0), bool(row[3]))
            except (TypeError, ValueError):
                continue
    except sqlite3.Error:
        pass
    out = {}
    for wh in codes:
        for key in _ALERT_KEYS:
            default = _DEFAULT_VALUES[key]
            if wh in confirmed and (wh, key) in active:
                out[(wh, key)] = (active[(wh, key)][0], active[(wh, key)][1], True)
            elif wh in confirmed:
                out[(wh, key)] = (default, True, True)
            else:
                out[(wh, key)] = (default, False, False)
    return out, confirmed


def _resolve_anchor_now(anchor, now):
    """与 build_board 一致：缺省取当前业务日/当前时间；anchor 与 now 不同日按 anchor 23:59:59。"""
    try:
        anchor_day = datetime.datetime.strptime(str(anchor)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        anchor_day = datetime.date.today()
    now_dt = _parse_dt(now) if now else _parse_dt(db.now_str())
    if now_dt is None:
        now_dt = datetime.datetime.combine(anchor_day, datetime.time(23, 59, 59))
    if anchor_day != now_dt.date():
        now_dt = datetime.datetime.combine(anchor_day, datetime.time(23, 59, 59))
    return anchor_day, now_dt


def is_eta_load_visible(conn, code, load_id, anchor=None, now=None, snapshot_path=None):
    """（仓, 装载单）当前是否在入库看板可设 ETA 的位置：近 3 日在途或在途超期未确认。

    轻量只读校验：只查该仓该 load_id 的 dm_box_status 行与生效阈值，不构建整个看板。
    无快照/读取失败、单箱（无 load_id）、已到货、未启用/未确认超期阈值的车次返回 False。
    """
    code = str(code or "").strip()
    load_id = str(load_id or "").strip()
    if not code or not load_id:
        return False
    anchor_day, now_dt = _resolve_anchor_now(
        anchor if anchor else db.today_str(), now)
    path = snapshot_path or snapshots.snapshot_db_path()
    if not path or not os.path.isfile(path):
        return False
    sconn = None
    try:
        sconn = snapshots.connect(readonly=True, path=path)
        if sconn.execute(
                "SELECT 1 FROM dm_snapshot_versions WHERE warehouse_code=? LIMIT 1",
                (code,)).fetchone() is None:
            return False
        rows = sconn.execute(
            "SELECT load_id, load_time, arrival_time FROM dm_box_status "
            "WHERE warehouse_code=? AND TRIM(load_id)=?",
            (code, load_id)).fetchall()
        load_min = None
        arr_min = None
        for row in rows:
            if not str(row[0] or "").strip():
                continue
            lt = _parse_dt(row[1])
            if lt is not None and (load_min is None or lt < load_min):
                load_min = lt
            at = _parse_dt(row[2])
            if at is not None and (arr_min is None or at < arr_min):
                arr_min = at
        if load_min is None or arr_min is not None:
            return False
        transit_start = anchor_day - datetime.timedelta(days=2)
        if transit_start <= load_min.date() <= anchor_day:
            return True
        thr, _confirmed = _threshold_map(sconn, [code])
        value, enabled, _c = thr.get(
            (code, "transit_unconfirmed_overdue"),
            (_DEFAULT_VALUES["transit_unconfirmed_overdue"], False, False))
        if not enabled:
            return False
        return (now_dt - load_min) > datetime.timedelta(days=value)
    except (sqlite3.Error, OSError, ValueError):
        return False
    finally:
        if sconn is not None:
            try:
                sconn.close()
            except Exception:  # noqa: BLE001
                pass


def _fmt_distribution(counter, limit=3):
    """把 {名称: 计数} 变成 [{'name','count'}]，超过 limit 的合并为「其他」。"""
    items = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    items = [(k, v) for k, v in items if v > 0]
    if len(items) <= limit:
        return [{"name": k, "count": v} for k, v in items]
    head = items[:limit - 1]
    rest = sum(v for _, v in items[limit - 1:])
    return [{"name": k, "count": v} for k, v in head] + [{"name": "其他", "count": rest}]


def _center_short(center_name):
    text = str(center_name or "").strip()
    if not text or text == UNKNOWN_CENTER:
        return "其他"
    return text.replace("中心仓", "")


# ---------------------------------------------------------------------------
# 箱状态（在途 / 今日已到 / 超期未确认 / 已确认未收货超期）
# ---------------------------------------------------------------------------
def _build_loads(box_rows, prices):
    """把 dm_box_status 行折叠为装载单（含无装载号的单箱）。"""
    raw = {}
    arrived_candidates = []
    for row in box_rows:
        wh = str(row[0] or "")
        load_id = str(row[1] or "").strip()
        box_no = str(row[2] or "").strip()
        load_time = str(row[3] or "").strip()
        plate = str(row[4] or "").strip()
        arrival = str(row[6] or "").strip()
        sku = str(row[7] or "").strip()
        asn_status = str(row[10] or "").strip() if len(row) > 10 else ""
        asn_open_qty = None
        if len(row) > 11 and row[11] is not None:
            try:
                asn_open_qty = float(row[11])
            except (TypeError, ValueError):
                asn_open_qty = None
        try:
            qty = float(row[8] or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            recv = float(row[9] or 0.0)
        except (TypeError, ValueError):
            recv = 0.0
        price = prices.get(sku, 0.0)
        key = (wh, load_id) if load_id else (wh, "\0" + box_no)
        item = raw.get(key)
        if item is None:
            item = {
                "wh": wh, "load_id": load_id, "box_only": "" if load_id else box_no,
                "boxes": set(), "skus": set(), "qty": 0.0, "amount": 0.0, "lines": 0,
                "load_min": None, "load_max": None, "arr_min": None, "arr_max": None,
                "plates": set(),
            }
            raw[key] = item
        item["boxes"].add(box_no)
        item["skus"].add(sku)
        item["qty"] += qty
        item["amount"] += qty * price
        item["lines"] += 1
        if plate:
            item["plates"].add(plate)
        lt = _parse_dt(load_time)
        if lt is not None:
            if item["load_min"] is None or lt < item["load_min"]:
                item["load_min"] = lt
            if item["load_max"] is None or lt > item["load_max"]:
                item["load_max"] = lt
        at = _parse_dt(arrival)
        if at is not None:
            if item["arr_min"] is None or at < item["arr_min"]:
                item["arr_min"] = at
            if item["arr_max"] is None or at > item["arr_max"]:
                item["arr_max"] = at
            if qty - recv > 1e-9:
                arrived_candidates.append({
                    "wh": wh, "load_id": load_id, "box_no": box_no, "arr_dt": at,
                    "arrival_time": arrival, "sku": sku, "qty": qty, "qty_received": recv,
                        "qty_open": qty - recv, "amount": (qty - recv) * price,
                        "plate": plate, "center_name": _center_of(load_id) if load_id else UNKNOWN_CENTER,
                        "asn_status": asn_status, "asn_open_qty": asn_open_qty,
                    })

    loads = []
    for item in raw.values():
        box_count = len(item["boxes"])
        loads.append({
            "wh": item["wh"],
            "load_id": item["load_id"],
            "box_no": item["box_only"],
            "single": not item["load_id"],
            "center_name": _center_of(item["load_id"]) if item["load_id"] else UNKNOWN_CENTER,
            "plate_no": sorted(item["plates"])[0] if item["plates"] else "",
            "load_dt": item["load_min"],
            "load_dt_end": item["load_max"],
            "arr_dt": item["arr_min"],
            "arr_dt_end": item["arr_max"],
            "boxes": box_count,
            "skus": len(item["skus"]),
            "lines": item["lines"],
            "qty": _r(item["qty"], 4),
            "amount": _r(item["amount"]),
            "type": "",
            "same_whole": "",
        })

    by_wh = {}
    for load in loads:
        by_wh.setdefault(load["wh"], []).append(load)
    for items in by_wh.values():
        whole = [x for x in items if x["boxes"] > 2 and x["load_id"]]
        for load in items:
            if load["boxes"] > 2:
                load["type"] = "整车"
                continue
            matched = []
            if load["plate_no"] and load["load_dt"] is not None:
                for cand in whole:
                    if cand["boxes"] < 20 or not cand["load_dt"]:
                        continue
                    if cand["plate_no"] != load["plate_no"] or cand["center_name"] != load["center_name"]:
                        continue
                    gap = abs((cand["load_dt"] - load["load_dt"]).total_seconds())
                    if gap <= 86400:
                        matched.append(cand["load_id"])
            if matched:
                load["type"] = "单箱补录"
                load["same_whole"] = "、".join(sorted(matched))
            else:
                load["type"] = "单箱独立"
    return loads, arrived_candidates


def _agg_center(loads):
    acc = {}
    for load in loads:
        center = load["center_name"]
        bucket = acc.setdefault(center, {
            "center_name": center, "loads": 0, "supplement": 0, "load_groups": 0,
            "boxes": 0, "skus": 0, "qty": 0.0, "amount": 0.0,
        })
        bucket["load_groups"] += 1
        if load["type"] == "单箱补录":
            bucket["supplement"] += 1
        else:
            bucket["loads"] += 1
        bucket["boxes"] += int(load["boxes"])
        bucket["skus"] += int(load["skus"])
        bucket["qty"] += float(load["qty"])
        bucket["amount"] += float(load["amount"])
    out = []
    for bucket in acc.values():
        bucket["qty"] = _r(bucket["qty"], 4)
        bucket["amount"] = _r(bucket["amount"])
        out.append(bucket)
    out.sort(key=lambda x: (-x["loads"], -x["boxes"], x["center_name"]))
    return out


def _load_row(load, eta_map):
    wh = load["wh"]
    eta = eta_map.get((wh, load["load_id"]), ("", "")) if load["load_id"] else ("", "")
    return {
        "warehouse_code": wh,
        "load_id": load["load_id"],
        "box_no": load["box_no"],
        "single": load["single"],
        "center_name": load["center_name"],
        "plate_no": load["plate_no"],
        "load_time": _iso(load["load_dt"]),
        "load_time_end": _iso(load["load_dt_end"]) if load["load_dt_end"] != load["load_dt"] else "",
        "arrival_time": _iso(load["arr_dt"]),
        "arrival_time_end": _iso(load["arr_dt_end"]) if load["arr_dt_end"] != load["arr_dt"] else "",
        "boxes": load["boxes"],
        "skus": load["skus"],
        "lines": load["lines"],
        "qty": load["qty"],
        "amount": load["amount"],
        "type": load["type"],
        "same_whole": load["same_whole"],
        "eta_date": eta[0],
        "eta_half": eta[1],
    }


def _kpi_of(loads):
    return {
        "loads": sum(1 for x in loads if x["type"] != "单箱补录"),
        "load_groups": len(loads),
        "boxes": sum(int(x["boxes"]) for x in loads),
        "qty": _r(sum(float(x["qty"]) for x in loads), 4),
        "amount": _r(sum(float(x["amount"]) for x in loads)),
    }


# ---------------------------------------------------------------------------
# 未收结余
# ---------------------------------------------------------------------------
def _opt_num(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _asn_closed(status):
    """ASN 已完成（9）/已关闭（11）不再是待收业务，不进入未收与已确认未收货超期预警。"""
    text = str(status or "").strip()
    if not text:
        return False
    try:
        return float(text) in (9.0, 11.0)
    except (TypeError, ValueError):
        return False


def _build_unreceived(rows, prices, names, anchor_day, ref_now, thr, codes):
    by_source = {}
    asn_counts = {}
    asn_source = {}
    by_date = {}
    overdue_rows = []
    total = {"lines": 0, "qty": 0.0, "amount": 0.0}
    orders_all = set()
    oldest = ""
    for row in rows:
        wh = str(row[0] or "")
        asn = str(row[1] or "").strip()
        sku = str(row[2] or "").strip()
        asn_type = str(row[3] or "").strip()
        ext = str(row[4] or "").strip()
        entry_dt = str(row[5] or "").strip()
        asn_status = str(row[9] or "").strip() if len(row) > 9 else ""
        if _asn_closed(asn_status):
            continue
        ext_no = (str(row[10] or "").strip() if len(row) > 10 else "") or ext
        box_count = _opt_num(row[11]) if len(row) > 11 else None
        load_count = _opt_num(row[12]) if len(row) > 12 else None
        try:
            qty_open = float(row[8] or 0.0)
        except (TypeError, ValueError):
            qty_open = 0.0
        if qty_open <= 0:
            continue
        price = prices.get(sku, 0.0)
        amount = qty_open * price
        source = _source_of_unreceived(asn_type, (ext_no or ext)[:2])
        entry_day = entry_dt[:10]
        total["lines"] += 1
        total["qty"] += qty_open
        total["amount"] += amount
        orders_all.add((wh, asn))
        if (wh, asn) not in asn_counts:
            asn_counts[(wh, asn)] = (box_count, load_count)
            asn_source[(wh, asn)] = source
        if entry_day and (not oldest or entry_day < oldest):
            oldest = entry_day

        src = by_source.setdefault(source, {
            "source_name": source, "orders": set(), "lines": 0, "skus": set(),
            "qty": 0.0, "amount": 0.0,
        })
        src["orders"].add((wh, asn))
        src["lines"] += 1
        src["skus"].add(sku)
        src["qty"] += qty_open
        src["amount"] += amount

        day = by_date.setdefault(entry_day or "", {
            "entry_date": entry_day or "", "orders": set(), "lines": 0, "qty": 0.0,
            "amount": 0.0, "asn_nos": set(),
        })
        day["orders"].add((wh, asn))
        day["lines"] += 1
        day["qty"] += qty_open
        day["amount"] += amount
        day["asn_nos"].add(asn)

        entry_parsed = _parse_dt(entry_dt)
        value, enabled, _confirmed = thr.get((wh, "unreceived_overdue"), (_DEFAULT_VALUES["unreceived_overdue"], False, False))
        if enabled and entry_parsed is not None and (ref_now - entry_parsed) > datetime.timedelta(days=value):
            overdue_rows.append({
                "warehouse_code": wh,
                "entry_date": entry_day,
                "waited_days": max(0, int((ref_now - entry_parsed).total_seconds() // 86400)),
                "asn_no": asn,
                "ext_prefix": ext,
                "ext_no": ext_no,
                "asn_status": asn_status,
                "box_count": box_count,
                "load_count": load_count,
                "asn_type": asn_type,
                "source_name": source,
                "sku": sku,
                "sku_name": names.get(sku, ""),
                "qty_open": _r(qty_open, 4),
                "amount": _r(amount),
            })

    # 未收箱/未收装载单是 ASN 级计数（V_BOX_DETAIL 按外部单号匹配）；同一 ASN 多 SKU 只计一次。
    total_boxes = 0.0
    total_loads = 0.0
    any_boxes = False
    any_loads = False
    for (wh, asn), (bc, lc) in asn_counts.items():
        src = by_source.get(asn_source.get((wh, asn), "未知"))
        if bc is not None:
            any_boxes = True
            total_boxes += bc
            if src is not None:
                src["boxes"] = src.get("boxes", 0.0) + bc
        if lc is not None:
            any_loads = True
            total_loads += lc
            if src is not None:
                src["loads"] = src.get("loads", 0.0) + lc
    out_source = []
    for item in by_source.values():
        out_source.append({
            "source_name": item["source_name"],
            "orders": len(item["orders"]),
            "lines": item["lines"],
            "skus": len(item["skus"]),
            "qty": _r(item["qty"], 4),
            "amount": _r(item["amount"]),
            "boxes": _r(item.get("boxes"), 4) if "boxes" in item else None,
            "loads": _r(item.get("loads"), 4) if "loads" in item else None,
        })
    out_source.sort(key=lambda x: (-x["amount"], x["source_name"]))

    out_date = []
    overdue_dates = {}
    for item in by_date.values():
        out_date.append({
            "entry_date": item["entry_date"],
            "orders": len(item["orders"]),
            "lines": item["lines"],
            "qty": _r(item["qty"], 4),
            "amount": _r(item["amount"]),
            "asn_nos": sorted(item["asn_nos"]),
        })
    out_date.sort(key=lambda x: x["entry_date"])
    for row in overdue_rows:
        overdue_dates[row["entry_date"]] = True
    for row in out_date:
        row["overdue"] = bool(overdue_dates.get(row["entry_date"]))
    overdue_rows.sort(key=lambda x: (x["entry_date"], x["asn_no"], x["sku"]))
    return {
        "total": {"lines": total["lines"], "orders": len(orders_all), "qty": _r(total["qty"], 4),
                  "amount": _r(total["amount"]),
                  "boxes": _r(total_boxes, 4) if any_boxes else None,
                  "loads": _r(total_loads, 4) if any_loads else None},
        "oldest": oldest,
        "by_source": out_source,
        "by_date": out_date,
        "overdue_rows": overdue_rows,
    }


# ---------------------------------------------------------------------------
# 已装箱未发运
# ---------------------------------------------------------------------------
def _build_unshipped(rows, prices, names, ref_now, thr):
    by_source = {}
    overdue_rows = []
    total = {"boxes": set(), "lines": 0, "qty": 0.0, "amount": 0.0, "orders": set()}
    earliest = ""
    for row in rows:
        wh = str(row[0] or "")
        biz_date = str(row[1] or "").strip()
        box_no = str(row[2] or "").strip()
        sku = str(row[4] or "").strip()
        try:
            qty = float(row[5] or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue
        ext = str(row[6] or "").strip()
        price = prices.get(sku, 0.0)
        amount = qty * price
        source = _source_of_unshipped(ext)
        total["boxes"].add((wh, box_no))
        total["lines"] += 1
        total["qty"] += qty
        total["amount"] += amount
        if ext:
            total["orders"].add(ext)
        if biz_date and (not earliest or biz_date < earliest):
            earliest = biz_date

        src = by_source.setdefault(source, {
            "source_name": source, "boxes": set(), "lines": 0, "skus": set(),
            "qty": 0.0, "amount": 0.0, "earliest": "",
        })
        src["boxes"].add((wh, box_no))
        src["lines"] += 1
        src["skus"].add(sku)
        src["qty"] += qty
        src["amount"] += amount
        if biz_date and (not src["earliest"] or biz_date < src["earliest"]):
            src["earliest"] = biz_date

        value, enabled, _confirmed = thr.get((wh, "box_unshipped_overdue"), (_DEFAULT_VALUES["box_unshipped_overdue"], False, False))
        biz_dt = _parse_dt(biz_date)
        if enabled and biz_dt is not None and (ref_now - biz_dt) > datetime.timedelta(days=value):
            overdue_rows.append({
                "warehouse_code": wh,
                "box_no": box_no,
                "source_name": source,
                "external_no": ext,
                "sku": sku,
                "sku_name": names.get(sku, ""),
                "qty": _r(qty, 4),
                "amount": _r(amount),
                "biz_date": biz_date,
                "waited_days": max(0, int((ref_now - biz_dt).total_seconds() // 86400)),
            })

    out_source = []
    for item in by_source.values():
        out_source.append({
            "source_name": item["source_name"],
            "boxes": len(item["boxes"]),
            "lines": item["lines"],
            "skus": len(item["skus"]),
            "qty": _r(item["qty"], 4),
            "amount": _r(item["amount"]),
            "earliest_biz_date": item["earliest"],
        })
    out_source.sort(key=lambda x: (-x["amount"], x["source_name"]))
    overdue_rows.sort(key=lambda x: (x["biz_date"], x["source_name"], x["box_no"]))
    return {
        "total": {
            "boxes": len(total["boxes"]), "lines": total["lines"], "qty": _r(total["qty"], 4),
            "amount": _r(total["amount"]), "orders": len(total["orders"]), "earliest": earliest,
        },
        "by_source": out_source,
        "overdue_rows": overdue_rows,
    }


# ---------------------------------------------------------------------------
# 已收未上架超期（主库 inbound_lines）
# ---------------------------------------------------------------------------
def _pending_overdue_rows(conn, codes, anchor, ref_now, thr):
    out = []
    if not codes:
        return out
    from_sql, base_params = inbound_data.canonical_from(
        codes, "l.recv_date <= ?", [anchor], conn=conn, authority="dm"
    )
    sql = (
        "SELECT l.warehouse_code, l.recv_date, l.recv_no, l.part_code, l.part_name, l.suggest_loc, "
        "l.qty_recv, l.qty_put, COALESCE(p.price, 0) AS price, l.ext_no, l.zone_code, l.zone_name "
        "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ?" % from_sql
    )
    try:
        rows = conn.execute(sql, base_params + [anchor]).fetchall()
    except sqlite3.Error:
        # 极简测试库可能缺新列（ext_no / zone_code / zone_name）
        sql = (
            "SELECT l.warehouse_code, l.recv_date, l.recv_no, l.part_code, '' AS part_name, '' AS suggest_loc, "
            "l.qty_recv, l.qty_put, COALESCE(p.price, 0) AS price, '' AS ext_no, '' AS zone_code, '' AS zone_name "
            "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ?" % from_sql
        )
        try:
            rows = conn.execute(sql, base_params + [anchor]).fetchall()
        except sqlite3.Error:
            return out
    for row in rows:
        wh = str(row[0] or "")
        recv_date = str(row[1] or "")
        recv_dt = _parse_dt(recv_date)
        value, enabled, _confirmed = thr.get((wh, "pending_putaway_overdue"), (_DEFAULT_VALUES["pending_putaway_overdue"], False, False))
        if not enabled or recv_dt is None:
            continue
        if (ref_now - recv_dt) <= datetime.timedelta(days=value):
            continue
        qty_recv = float(row[6] or 0.0)
        qty_put = float(row[7] or 0.0)
        pending_qty = max(0.0, qty_recv - qty_put)
        suggest = str(row[5] or "").strip()
        code = str(row[10] or "").strip()
        zname = str(row[11] or "").strip()
        if (not code or zname.upper() in ("OTHER", "UNKONWNZONE")
                or suggest.upper() == "UNKNOWN"):
            code, zname = "", "未知"
        elif not zname:
            zname = code
        out.append({
            "warehouse_code": wh,
            "recv_date": recv_date,
            "waited_days": max(0, int((ref_now - recv_dt).total_seconds() // 86400)),
            "recv_no": str(row[2] or ""),
            "part_code": str(row[3] or ""),
            "part_name": str(row[4] or ""),
            "suggest_loc": suggest,
            "ext_no": str(row[9] or "").strip(),
            "zone_code": code,
            "zone_name": zname,
            "pending_qty": _r(pending_qty, 4),
            "amount": _r(pending_qty * float(row[8] or 0.0)),
        })
    out.sort(key=lambda x: (x["recv_date"], x["recv_no"], x["part_code"]))
    return out


# ---------------------------------------------------------------------------
# 每日趋势（inbound_lines 实时，本月 1 日 ~ anchor）
# ---------------------------------------------------------------------------
def _daily_series(conn, codes, anchor):
    month_from = anchor[:8] + "01"
    recv = {}
    put = {}
    if codes:
        recv_from, recv_params = inbound_data.canonical_from(
            codes, "l.recv_date BETWEEN ? AND ?", [month_from, anchor], conn=conn
        )
        put_from, put_params = inbound_data.canonical_from(
            codes,
            "l.recv_date IN (SELECT DISTINCT recv_date FROM inbound_lines WHERE put_date BETWEEN ? AND ?)",
            [month_from, anchor],
            conn=conn,
        )
        try:
            for row in conn.execute(
                    "SELECT l.recv_date AS d, COUNT(*) AS lines, "
                    "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS qty, "
                    "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS amount "
                    "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
                    "WHERE l.recv_date BETWEEN ? AND ? GROUP BY l.recv_date" % recv_from,
                    recv_params + [month_from, anchor]):
                recv[str(row[0] or "")] = (int(row[1] or 0), float(row[2] or 0.0), float(row[3] or 0.0))
            for row in conn.execute(
                    "SELECT l.put_date AS d, COUNT(*) AS lines, "
                    "COALESCE(SUM(COALESCE(l.qty_put, 0)), 0) AS qty, "
                    "COALESCE(SUM(COALESCE(l.qty_put, 0) * COALESCE(p.price, 0)), 0) AS amount "
                    "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
                    "WHERE l.put_date BETWEEN ? AND ? GROUP BY l.put_date" % put_from,
                    put_params + [month_from, anchor]):
                put[str(row[0] or "")] = (int(row[1] or 0), float(row[2] or 0.0), float(row[3] or 0.0))
        except sqlite3.Error:
            pass
    out = []
    try:
        cursor = datetime.datetime.strptime(month_from, "%Y-%m-%d").date()
        end = datetime.datetime.strptime(anchor, "%Y-%m-%d").date()
    except ValueError:
        return out
    while cursor <= end:
        key = cursor.isoformat()
        r = recv.get(key) or (0, 0.0, 0.0)
        p = put.get(key) or (0, 0.0, 0.0)
        out.append({
            "biz_date": key,
            "receive_lines": r[0], "receive_qty": _r(r[1], 4), "receive_amount": _r(r[2]),
            "putaway_lines": p[0], "putaway_qty": _r(p[1], 4), "putaway_amount": _r(p[2]),
        })
        cursor += datetime.timedelta(days=1)
    return out


def _received_by_source(conn, codes, anchor):
    """本月至今已收 vs 已上架（同一批 recv_date 当月收货行；按订单类型+外部单号映射来源）。"""
    month_from = anchor[:8] + "01"
    if not codes:
        return []
    from_sql, base_params = inbound_data.canonical_from(
        codes, "l.recv_date BETWEEN ? AND ?", [month_from, anchor], conn=conn
    )
    try:
        rows = conn.execute(
            "SELECT l.order_type, COALESCE(l.ext_no, '') AS ext_no, "
            "COALESCE(SUM(COALESCE(l.qty_recv, 0)), 0) AS recv_qty, "
            "COALESCE(SUM(CASE WHEN COALESCE(l.qty_put, 0) > COALESCE(l.qty_recv, 0) "
            "THEN COALESCE(l.qty_recv, 0) ELSE COALESCE(l.qty_put, 0) END), 0) AS put_qty, "
            "COALESCE(SUM(COALESCE(l.qty_recv, 0) * COALESCE(p.price, 0)), 0) AS recv_amount, "
            "COALESCE(SUM(CASE WHEN COALESCE(l.qty_put, 0) > COALESCE(l.qty_recv, 0) "
            "THEN COALESCE(l.qty_recv, 0) ELSE COALESCE(l.qty_put, 0) END * COALESCE(p.price, 0)), 0) "
            "AS put_amount "
            "FROM %s LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
            "WHERE l.recv_date BETWEEN ? AND ? "
            "GROUP BY l.order_type, COALESCE(l.ext_no, '')" % from_sql,
            base_params + [month_from, anchor],
        ).fetchall()
    except sqlite3.Error:
        return []
    acc = {}
    for row in rows:
        source = inbound_data.source_of_receipt(row[0], row[1])
        item = acc.setdefault(source, {"recv_qty": 0.0, "put_qty": 0.0, "recv_amount": 0.0, "put_amount": 0.0})
        item["recv_qty"] += float(row[2] or 0.0)
        item["put_qty"] += float(row[3] or 0.0)
        item["recv_amount"] += float(row[4] or 0.0)
        item["put_amount"] += float(row[5] or 0.0)
    out = []
    for source, item in acc.items():
        recv_qty = item["recv_qty"]
        put_qty = min(item["put_qty"], recv_qty)
        pending = max(0.0, recv_qty - put_qty)
        out.append({
            "source_name": source,
            "recv_qty": _r(recv_qty, 4),
            "put_qty": _r(put_qty, 4),
            "pending_qty": _r(pending, 4),
            "put_rate": _r(put_qty / recv_qty * 100.0, 2) if recv_qty > 0 else 0.0,
            "recv_amount": _r(item["recv_amount"]),
            "put_amount": _r(item["put_amount"]),
        })
    out.sort(key=lambda x: (-x["recv_qty"], x["source_name"]))
    return out


# ---------------------------------------------------------------------------
# 汇总入口
# ---------------------------------------------------------------------------
def _empty_board(anchor):
    try:
        eta = (datetime.datetime.strptime(str(anchor)[:10], "%Y-%m-%d").date()
               + datetime.timedelta(days=1)).isoformat()
    except (TypeError, ValueError):
        eta = ""
    return {
        "available": False,
        "snapshot_at": None,
        "coverage": {},
        "anchor_date": anchor,
        "thresholds_confirmed": False,
        "confirmed_warehouses": [],
        "kpi": {
            "transit": {"loads": 0, "load_groups": 0, "boxes": 0, "qty": 0.0, "amount": 0.0},
            "arrived_today": {"loads": 0, "load_groups": 0, "boxes": 0, "qty": 0.0, "amount": 0.0},
            "unshipped": {"boxes": 0, "lines": 0, "qty": 0.0, "amount": 0.0, "orders": 0, "earliest": ""},
            "unreceived": {"lines": 0, "orders": 0, "qty": 0.0, "amount": 0.0},
            "tomorrow": {"loads": 0, "boxes": 0, "qty": 0.0, "amount": 0.0, "eta_date": eta},
        },
        "transit": {"by_center": [], "by_load": []},
        "arrived_today": {"by_center": [], "by_load": []},
        "unshipped": {"by_source": []},
            "unreceived": {"by_source": [], "by_date": [], "oldest_entry_date": ""},
            "alerts": [],
            "alert_details": {},
            "daily": [],
            "received_by_source": [],
    }


def build_board(conn, codes, anchor, now=None, snapshot_path=None):
    """构建图稿版块（不带缓存）。`codes` 为可见仓列表；`anchor` 为业务日 YYYY-MM-DD。"""
    codes = [str(c) for c in (codes or [])]
    empty = _empty_board(anchor)
    try:
        anchor_day = datetime.datetime.strptime(str(anchor)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        anchor_day = datetime.date.today()
        anchor = anchor_day.isoformat()
    now_dt = _parse_dt(now) if now else _parse_dt(db.now_str())
    if now_dt is None:
        now_dt = datetime.datetime.combine(anchor_day, datetime.time(23, 59, 59))
    if anchor_day != now_dt.date():
        # 查看历史业务日：按当日 23:59:59 作为比较时点，避免用今天的时间误判
        now_dt = datetime.datetime.combine(anchor_day, datetime.time(23, 59, 59))

    if not codes:
        return empty
    path = snapshot_path or snapshots.snapshot_db_path()
    if not path or not os.path.isfile(path):
        return empty
    try:
        sconn = snapshots.connect(readonly=True, path=path)
    except sqlite3.Error:
        return empty

    prices, names = _load_parts(conn)
    eta_map = _load_eta(conn, codes)
    try:
        try:
            versions = {}
            for row in sconn.execute(
                    "SELECT dataset, warehouse_code, snapshot_at FROM dm_snapshot_versions "
                    "WHERE warehouse_code IN (%s)" % _in_clause(codes), list(codes)):
                dataset = str(row[0] or "")
                item = versions.setdefault(dataset, {"codes": set(), "latest": None})
                item["codes"].add(str(row[1] or ""))
                stamp = str(row[2] or "")
                if stamp and (item["latest"] is None or stamp > item["latest"]):
                    item["latest"] = stamp
            if not versions:
                return empty
            coverage = {}
            stamps = []
            for dataset in ("unreceived_balance", "box_status", "box_unshipped"):
                info = versions.get(dataset) or {}
                if info.get("latest"):
                    stamps.append(info["latest"])
                coverage[dataset] = {
                    "warehouses": len(info.get("codes") or ()),
                    "total": len(codes),
                    "snapshot_at": info.get("latest"),
                }
            box_columns = set(str(r[1]) for r in sconn.execute("PRAGMA table_info(dm_box_status)"))
            asn_expr = "asn_status" if "asn_status" in box_columns else "NULL AS asn_status"
            open_expr = "asn_open_qty" if "asn_open_qty" in box_columns else "NULL AS asn_open_qty"
            box_rows = sconn.execute(
                "SELECT warehouse_code, load_id, box_no, load_time, plate_no, confirm_status, arrival_time, "
                "sku, qty, qty_received, %s, %s FROM dm_box_status WHERE warehouse_code IN (%s)"
                % (asn_expr, open_expr, _in_clause(codes)),
                list(codes)).fetchall()
            unrec_rows = sconn.execute(
                "SELECT warehouse_code, asn_no, sku, asn_type, ext_prefix, entry_dt, qty_expected, qty_received, "
                "qty_open, asn_status, ext_no, box_count, load_count "
                "FROM dm_unreceived_balance WHERE warehouse_code IN (%s) AND qty_open > 0" % _in_clause(codes),
                list(codes)).fetchall()
            unshipped_rows = sconn.execute(
                "SELECT warehouse_code, biz_date, box_no, load_no, sku, qty, external_no, load_time "
                "FROM dm_box_unshipped WHERE warehouse_code IN (%s)" % _in_clause(codes),
                list(codes)).fetchall()
            thr, confirmed = _threshold_map(sconn, codes)
        except sqlite3.Error:
            return empty
    finally:
        try:
            sconn.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- 箱状态 ----
    loads, arrived_candidates = _build_loads(box_rows, prices)
    # 旧快照没有 ASN_OPEN_QTY 列时，用未收结余（来自 ASNDETAIL）中同仓同 SKU 的开放行兜底判断。
    open_skus = {
        (str(row[0] or ""), str(row[2] or "").strip())
        for row in unrec_rows
        if not _asn_closed(row[9] if len(row) > 9 else "")
    }
    transit_start = anchor_day - datetime.timedelta(days=2)
    transit_loads = [
        x for x in loads
        if x["load_dt"] is not None and x["arr_dt"] is None
        and transit_start <= x["load_dt"].date() <= anchor_day
    ]
    arrived_loads = [x for x in loads if x["arr_dt"] is not None and x["arr_dt"].date() == anchor_day]
    transit_loads.sort(key=lambda x: (x["load_dt"], x["load_id"] or x["box_no"]), reverse=True)
    arrived_loads.sort(key=lambda x: (x["arr_dt"], x["load_id"] or x["box_no"]), reverse=True)

    tomorrow = (anchor_day + datetime.timedelta(days=1)).isoformat()
    tomorrow_loads = []
    for x in loads:
        if x["arr_dt"] is not None or x["type"] == "单箱补录" or not x["load_id"]:
            continue
        info = eta_map.get((x["wh"], x["load_id"]))
        if info and info[0] == tomorrow:
            tomorrow_loads.append(x)

    # 在途超期未确认
    transit_overdue_rows = []
    for x in loads:
        # 一个装载号代表一个车次；仅剩 1-2 箱未确认的小载不按车次计超期未确认
        if x["arr_dt"] is not None or x["load_dt"] is None or x["boxes"] <= 2:
            continue
        value, enabled, _confirmed = thr.get((x["wh"], "transit_unconfirmed_overdue"), (_DEFAULT_VALUES["transit_unconfirmed_overdue"], False, False))
        if not enabled:
            continue
        if (now_dt - x["load_dt"]) > datetime.timedelta(days=value):
            waited = max(0, int((now_dt - x["load_dt"]).total_seconds() // 86400))
            eta = eta_map.get((x["wh"], x["load_id"]), ("", "")) if x["load_id"] else ("", "")
            transit_overdue_rows.append({
                "warehouse_code": x["wh"],
                "load_id": x["load_id"] or x["box_no"],
                "center_name": x["center_name"],
                "plate_no": x["plate_no"],
                "load_time": _iso(x["load_dt"]),
                "load_time_end": _iso(x["load_dt_end"]) if x["load_dt_end"] != x["load_dt"] else "",
                "waited_days": waited,
                "boxes": x["boxes"],
                "qty": x["qty"],
                "amount": x["amount"],
                "type": x["type"],
                "eta_date": eta[0],
                "eta_half": eta[1],
            })
    transit_overdue_rows.sort(key=lambda x: (x["load_time"], x["load_id"]))

    # 已确认未收货超期（>48h 仍未收完）
    arrived_overdue_rows = []
    for item in arrived_candidates:
        wh = item["wh"]
        asn_status = str(item.get("asn_status") or "").strip()
        # 快照未带回 ASN 状态（升级前的旧 worker 批次/尚未回填）时无法确认单据是否已完成，先不预警；
        # 'NONE' 表示源 ASN 无匹配，且历史无 ASN 箱实际多已完成/无法核实未收，同样不预警。
        if not asn_status or asn_status.upper() == "NONE" or _asn_closed(asn_status):
            continue
        asn_open_qty = item.get("asn_open_qty")
        if asn_open_qty is not None:
            # 新快照已直接核对 ASNDETAIL 该 ASN+SKU 的未收结余。
            if asn_open_qty <= 0:
                continue
        elif (wh, str(item.get("sku") or "").strip()) not in open_skus:
            continue
        value, enabled, _confirmed = thr.get((wh, "arrived_not_received_overdue"), (_DEFAULT_VALUES["arrived_not_received_overdue"], False, False))
        if not enabled:
            continue
        if (now_dt - item["arr_dt"]) > datetime.timedelta(hours=value):
            waited_hours = max(0.0, (now_dt - item["arr_dt"]).total_seconds() / 3600.0)
            arrived_overdue_rows.append({
                "warehouse_code": wh,
                "load_id": item["load_id"],
                "box_no": item["box_no"],
                "center_name": item["center_name"],
                "plate_no": item["plate"],
                "arrival_time": item["arrival_time"],
                "sku": item["sku"],
                "sku_name": names.get(item["sku"], ""),
                "qty": _r(item["qty"], 4),
                "qty_received": _r(item["qty_received"], 4),
                "qty_open": _r(item["qty_open"], 4),
                "amount": _r(item["amount"]),
                "waited_hours": int(round(waited_hours)),
            })
    arrived_overdue_rows.sort(key=lambda x: (x["arrival_time"], x["load_id"], x["box_no"]))

    # ---- 未收结余 ----
    un = _build_unreceived(unrec_rows, prices, names, anchor_day, now_dt, thr, codes)

    # ---- 已装箱未发运 ----
    us = _build_unshipped(unshipped_rows, prices, names, now_dt, thr)

    # ---- 已收未上架超期 ----
    put_overdue_rows = _pending_overdue_rows(conn, codes, anchor, now_dt, thr)

    # ---- 预警卡汇总 ----
    def _count_by(rows, fn):
        acc = {}
        for row in rows:
            key = fn(row)
            acc[key] = acc.get(key, 0) + 1
        return acc

    transit_dist = _count_by([{"c": x["center_name"]} for x in transit_overdue_rows], lambda r: _center_short(r["c"]))
    arrived_dist = _count_by(arrived_overdue_rows, lambda r: _center_short(r["center_name"]))
    # 已确认未收货超期按「车」分布：同装载单多箱只算一次
    arrived_load_keys = {}
    for row in arrived_overdue_rows:
        arrived_load_keys.setdefault((row["warehouse_code"], row["load_id"] or row["box_no"]), row["center_name"])
    arrived_dist = _count_by([{"c": v} for v in arrived_load_keys.values()], lambda r: _center_short(r["c"]))
    load_dist = _count_by(us["overdue_rows"], lambda r: r["source_name"])
    load_boxes = set((r["warehouse_code"], r["box_no"]) for r in us["overdue_rows"])

    un_overdue_orders = set((r["warehouse_code"], r["asn_no"]) for r in un["overdue_rows"])
    put_overdue_orders = set((r["warehouse_code"], r["recv_no"]) for r in put_overdue_rows if r["recv_no"])

    def _eff_threshold(key):
        values = sorted({round(thr[(wh, key)][0], 4) for wh in codes if thr.get((wh, key), (0, True, False))[1]})
        return values, (values[0] if len(values) == 1 else None)

    alert_details = {
        "transit_unconfirmed_overdue": {
            "rows": transit_overdue_rows,
            "total": {
                "loads": len(transit_overdue_rows),
                "boxes": sum(int(r["boxes"]) for r in transit_overdue_rows),
            },
            "distribution": _fmt_distribution(transit_dist),
            "earliest_date": transit_overdue_rows[0]["load_time"][:10] if transit_overdue_rows else "",
        },
        "box_unshipped_overdue": {
            "rows": us["overdue_rows"],
            "total": {
                "boxes": len(load_boxes),
                "lines": len(us["overdue_rows"]),
                "qty": _r(sum(r["qty"] for r in us["overdue_rows"]), 4),
                "amount": _r(sum(r["amount"] for r in us["overdue_rows"])),
                "orders": len(set(r["external_no"] for r in us["overdue_rows"] if r["external_no"])),
            },
            "distribution": _fmt_distribution(load_dist),
            "earliest_date": us["overdue_rows"][0]["biz_date"] if us["overdue_rows"] else "",
            "max_waited_days": max([r["waited_days"] for r in us["overdue_rows"]] or [0]),
        },
        "arrived_not_received_overdue": {
            "rows": arrived_overdue_rows,
            "total": {
                "loads": len(arrived_load_keys),
                "boxes": len(set((r["warehouse_code"], r["box_no"]) for r in arrived_overdue_rows)),
                "qty": _r(sum(r["qty_open"] for r in arrived_overdue_rows), 4),
                "amount": _r(sum(r["amount"] for r in arrived_overdue_rows)),
            },
            "distribution": _fmt_distribution(arrived_dist),
            "earliest_date": arrived_overdue_rows[0]["arrival_time"][:10] if arrived_overdue_rows else "",
            "max_hours": max([r["waited_hours"] for r in arrived_overdue_rows] or [0]),
        },
        "unreceived_overdue": {
            "rows": un["overdue_rows"],
            "total": {
                "orders": len(un_overdue_orders),
                "lines": len(un["overdue_rows"]),
                "qty": _r(sum(r["qty_open"] for r in un["overdue_rows"]), 4),
                "amount": _r(sum(r["amount"] for r in un["overdue_rows"])),
            },
            "earliest_entry_date": un["overdue_rows"][0]["entry_date"] if un["overdue_rows"] else "",
            "shown": 20,
        },
        "pending_putaway_overdue": {
            "rows": put_overdue_rows,
            "total": {
                "lines": len(put_overdue_rows),
                "orders": len(put_overdue_orders),
                "qty": _r(sum(r["pending_qty"] for r in put_overdue_rows), 4),
                "amount": _r(sum(r["amount"] for r in put_overdue_rows)),
            },
            "earliest_recv_date": put_overdue_rows[0]["recv_date"] if put_overdue_rows else "",
        },
    }

    alerts = []
    for key in _ALERT_KEYS:
        values, shown = _eff_threshold(key)
        d = alert_details[key]
        total = d["total"]
        if key == "transit_unconfirmed_overdue":
            count = total["loads"]
        elif key == "box_unshipped_overdue":
            count = total["boxes"]
        elif key == "arrived_not_received_overdue":
            count = total["loads"]
        elif key == "unreceived_overdue":
            count = total["orders"]
        else:
            count = total["lines"]
        alerts.append({
            "key": key,
            "title": _TITLES[key],
            "count": count,
            "unit": "车" if key == "arrived_not_received_overdue" else _UNIT_LABELS[key],
            "threshold": shown,
            "threshold_unit": _UNIT_NAMES[key],
            "threshold_values": values,
            "qty": total.get("qty", 0.0),
            "amount": total.get("amount", 0.0),
            "distribution": d.get("distribution") or [],
            "earliest_date": d.get("earliest_date") or d.get("earliest_entry_date") or d.get("earliest_recv_date") or "",
            "max_waited_days": d.get("max_waited_days"),
            "max_hours": d.get("max_hours"),
            "orders": total.get("orders"),
            "lines": total.get("lines"),
        })

    transit_by_load = [_load_row(x, eta_map) for x in transit_loads]
    arrived_by_load = [_load_row(x, eta_map) for x in arrived_loads]
    board = {
        "available": True,
        "snapshot_at": max(stamps) if stamps else None,
        "coverage": coverage,
        "anchor_date": anchor,
        "thresholds_confirmed": bool(codes) and all(c in confirmed for c in codes),
        "confirmed_warehouses": sorted(c for c in codes if c in confirmed),
        "kpi": {
            "transit": _kpi_of(transit_loads),
            "arrived_today": _kpi_of(arrived_loads),
            "unshipped": dict(us["total"]),
            "unreceived": dict(un["total"]),
            "tomorrow": {
                "loads": sum(1 for x in tomorrow_loads if x["type"] != "单箱补录"),
                "boxes": sum(int(x["boxes"]) for x in tomorrow_loads),
                "qty": _r(sum(float(x["qty"]) for x in tomorrow_loads), 4),
                "amount": _r(sum(float(x["amount"]) for x in tomorrow_loads)),
                "eta_date": tomorrow,
            },
        },
        "transit": {"by_center": _agg_center(transit_loads), "by_load": transit_by_load},
        "arrived_today": {"by_center": _agg_center(arrived_loads), "by_load": arrived_by_load},
        "unshipped": {"by_source": us["by_source"]},
        "unreceived": {
            "by_source": un["by_source"],
            "by_date": un["by_date"],
            "oldest_entry_date": un["oldest"],
        },
        "alerts": alerts,
        "alert_details": alert_details,
        "daily": _daily_series(conn, codes, anchor),
        "received_by_source": _received_by_source(conn, codes, anchor),
    }
    if not any(c in confirmed for c in codes):
        # 2A：没有任何已确认仓时，不返回基于默认草案阈值的预警结果。
        board["alerts"] = []
        board["alert_details"] = {}
    return board


def get_board(conn, codes, anchor, now=None, snapshot_path=None, use_cache=True):
    """带短 TTL 缓存的 build_board（缓存键含快照库 mtime/size 与当前分钟）。"""
    if not use_cache or now is not None:
        return build_board(conn, codes, anchor, now=now, snapshot_path=snapshot_path)
    path = snapshot_path or snapshots.snapshot_db_path()
    try:
        sig = (os.path.getmtime(path), os.path.getsize(path))
    except OSError:
        sig = None
    key = (tuple(codes or []), str(anchor), sig, int(time.time() // 60))
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and (time.monotonic() - item[0]) < _CACHE_TTL:
            return item[1]
    value = build_board(conn, codes, anchor, snapshot_path=snapshot_path)
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX and key not in _CACHE:
            oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
            _CACHE.pop(oldest, None)
        _CACHE[key] = (time.monotonic(), value)
    return value
