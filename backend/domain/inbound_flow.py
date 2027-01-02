# -*- coding: utf-8 -*-
"""入库总览 · 状态快照版块（在途 / 已装箱未发运 / 未收结余 / 到期预警）。

只读快照库 `dm_snapshots.db`（每数据集每仓只保留最新一次整仓快照），金额按
`part_master.price` 现算（与主库其它入库金额口径一致）。预警阈值按仓管理：
草稿保存在 `dm_alert_config`；只有管理员确认后才写入 `dm_alert_active` 与
`dm_alert_confirmations` 并按确认值生效。未确认的仓不显示、不计算任何超期预警，
也不回退到设计图稿默认草案。这些阈值属于展示预警口径，不改动任何正式业务指标。

数据尚未接入（无快照库或表）时返回 available=False 和全 0 结构，页面展示
“待接入”，不把缺失数据当成 0 业务事实。
"""
import datetime
import os
import sqlite3
import threading
import time

from backend.core import db
from backend.core import snapshots


ALERT_DEFAULTS = (
    ("transit_unconfirmed_overdue", "在途超期未确认", 10.0, "天", "车"),
    ("box_unshipped_overdue", "超期未装载", 4.0, "天", "箱"),
    ("arrived_not_received_overdue", "已确认未收货超期", 48.0, "小时", "箱"),
    ("unreceived_overdue", "未收超期", 15.0, "天", "单"),
    ("pending_putaway_overdue", "已收未上架超期", 2.0, "天", "行"),
)
_DEFAULTS = {key: {"value": value, "unit": unit, "unit_label": label}
             for key, _title, value, unit, label in ALERT_DEFAULTS}
_TITLES = {key: title for key, title, _v, _u, _l in ALERT_DEFAULTS}

# 装载号前两位 → 中心仓（见 03_数据依据与统计口径.md §5）
CENTER_BY_PREFIX = {
    "00": "南昌中心仓",
    "01": "南京中心仓",
    "02": "河北中心仓",
    "03": "重庆中心仓",
    "05": "合肥中心仓",
}
UNKNOWN_CENTER = "其他 / 未知"
_SOURCE_BY_PREFIX = {
    "W3": "重庆中心仓",
    "17": "南京中心仓",
    "27": "河北中心仓",
    "57": "合肥中心仓",
    "67": "南昌中心仓",
}
_DEFAULT_DAYS = 14


def _round(value, digits=2):
    return round(float(value or 0.0), digits)


def _closed_asn(status):
    """ASN 已完成（9）/已关闭（11）不再算未收/已确认未收货超期。"""
    text = str(status or "").strip()
    if not text:
        return False
    try:
        return float(text) in (9.0, 11.0)
    except (TypeError, ValueError):
        return False


def _parse_dt(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    # 快路径：快照里的时间基本都是 ISO 文本（YYYY-MM-DD[ HH:MM[:SS]]）。
    # 214k 行箱状态 × 2 个时间列，用 strptime 会占构建耗时的大部分。
    text = raw.replace("T", " ")
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        try:
            year, month, day = int(text[0:4]), int(text[5:7]), int(text[8:10])
            if len(text) >= 16 and text[10] == " " and text[13] == ":":
                hour, minute = int(text[11:13]), int(text[14:16])
                second = int(text[17:19]) if len(text) >= 19 and text[16] == ":" else 0
                return datetime.datetime(year, month, day, hour, minute, second)
            if len(text) == 10:
                return datetime.datetime(year, month, day)
        except (ValueError, TypeError):
            pass
    # 回退：兼容非标准格式（与旧实现一致）。
    if not text:
        return None
    for fmt, width in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.datetime.strptime(text[:width], fmt)
        except ValueError:
            continue
    return None


def _date_of(value):
    dt = _parse_dt(value)
    return dt.date() if dt else None


def _in_clause(values):
    return ",".join(["?"] * len(values))


def _load_prices(conn):
    try:
        from backend.domain.inbound_data import load_part_maps
        return load_part_maps(conn)[0]
    except Exception:  # noqa: BLE001 - 极简测试库缺表时按空映射处理
        return {}


def _warehouse_names(conn):
    names = {}
    try:
        rows = conn.execute("SELECT code, name FROM warehouses").fetchall()
    except sqlite3.Error:
        return names
    for row in rows:
        names[str(row[0] or "")] = str(row[1] or row[0] or "")
    return names


def _source_of_unreceived(asn_type, ext_prefix):
    kind = str(asn_type or "").strip()
    prefix = str(ext_prefix or "").strip().upper()
    if kind == "04":
        return "重庆长安（SR订单入库）"
    if kind == "01" and prefix.startswith("20"):
        return "重庆长安（订单入库）"
    for code, name in _SOURCE_BY_PREFIX.items():
        if prefix.startswith(code):
            return name
    if prefix:
        return "其他（%s）" % prefix
    return "未知"


def _source_of_unshipped(external_no):
    raw = str(external_no or "").strip().upper()
    if not raw:
        return "未知"
    for code, name in _SOURCE_BY_PREFIX.items():
        if raw.startswith(code):
            return name
    # 形如 "W30****5594"：W3 即重庆中心仓
    compact = raw.replace("*", "")
    for code, name in _SOURCE_BY_PREFIX.items():
        if compact.startswith(code):
            return name
    return "其他（%s）" % raw[:3] if len(raw) >= 3 else "其他"


def _center_of(load_id):
    text = str(load_id or "").strip()
    return CENTER_BY_PREFIX.get(text[:2], UNKNOWN_CENTER) if text else UNKNOWN_CENTER


def _empty_flow(codes):
    pending = [str(code) for code in (codes or [])]
    return {
        "available": False,
        "snapshot_at": None,
        "coverage": {name: {"warehouses": 0, "total": len(codes), "snapshot_at": None}
                     for name in ("unreceived_balance", "box_status", "box_unshipped")},
        "kpi": {
            "transit": {"loads": 0, "load_groups": 0, "boxes": 0, "qty": 0.0, "amount": 0.0},
            "arrived_today": {"loads": 0, "load_groups": 0, "boxes": 0, "qty": 0.0, "amount": 0.0},
            "unshipped": {"boxes": 0, "lines": 0, "qty": 0.0, "amount": 0.0, "earliest_biz_date": ""},
            "unreceived": {"orders": 0, "lines": 0, "qty": 0.0, "amount": 0.0, "overdue_orders": 0},
        },
        "alerts": [
            {"key": key, "title": title, "count": 0, "unit": unit_label,
             "qty": 0.0, "amount": 0.0, "threshold": value, "threshold_unit": unit}
            for key, title, value, unit, unit_label in ALERT_DEFAULTS
        ],
        "transit": {"by_load": [], "by_center": []},
        "arrived_today": {"by_load": [], "by_center": []},
        "unshipped": {"by_source": [], "by_date": [], "overdue_boxes": []},
        "unreceived": {"by_source": [], "by_date": [], "oldest_entry_date": ""},
        "thresholds": {key: {"value": item["value"], "unit": item["unit"]}
                       for key, item in _DEFAULTS.items()},
        "thresholds_confirmed": False,
        "thresholds_note": "预警阈值待逐仓确认后显示。",
        "thresholds_state": {
            "confirmed_warehouses": [],
            "pending_warehouses": pending,
            "confirmed_count": 0,
            "pending_count": len(pending),
            "any_confirmed": False,
            "all_confirmed": False,
        },
    }


def _confirmed_warehouses(sconn, codes):
    """已确认生效的仓库编码集合；旧快照库没有确认表时视为都未确认。"""
    if not codes:
        return set()
    try:
        cur = sconn.execute(
            "SELECT warehouse_code FROM dm_alert_confirmations WHERE warehouse_code IN (%s)"
            % _in_clause(codes), list(codes))
        return {str(row[0] or "") for row in cur}
    except sqlite3.Error:
        return set()


def _settings(sconn, codes):
    """返回已确认生效的按仓阈值 {(wh,key): (value, enabled)}。

    只读 `dm_alert_active` 且必须存在确认记录；草稿 `dm_alert_config` 不参与计算。
    未确认（或已确认但缺项）的类型在 `_threshold` 中按未启用处理。
    """
    rows = {}
    if not codes:
        return rows
    try:
        cur = sconn.execute(
            "SELECT a.warehouse_code, a.alert_key, a.threshold_value, a.enabled "
            "FROM dm_alert_active a JOIN dm_alert_confirmations c "
            "ON c.warehouse_code = a.warehouse_code "
            "WHERE a.warehouse_code IN (%s)" % _in_clause(codes), list(codes))
        for row in cur:
            key = str(row[1] or "")
            if key not in _DEFAULTS:
                continue
            try:
                value = float(row[2])
            except (TypeError, ValueError):
                continue
            rows[(str(row[0] or ""), key)] = (max(0.0, value), int(row[3] or 0) != 0)
    except sqlite3.Error:
        return {}
    return rows


def _threshold(overrides, wh, key):
    if (wh, key) in overrides:
        return overrides[(wh, key)]
    # 未确认仓库、或已确认但该项缺配置：一律视为未启用，不回退到设计稿默认值。
    return _DEFAULTS[key]["value"], False


def _load_snapshot_versions(sconn, codes):
    out = {}
    if not codes:
        return out
    for row in sconn.execute(
            "SELECT dataset, warehouse_code, snapshot_at FROM dm_snapshot_versions "
            "WHERE warehouse_code IN (%s)" % _in_clause(codes), list(codes)):
        dataset = str(row[0] or "")
        item = out.setdefault(dataset, {"code_set": set(), "latest": None})
        item["code_set"].add(str(row[1] or ""))
        stamp = str(row[2] or "") or None
        if stamp and (item["latest"] is None or stamp > item["latest"]):
            item["latest"] = stamp
    return out


def _flow_box_status(sconn, codes, anchor, now, prices, overrides):
    """一次流式扫描 dm_box_status，汇总在途 / 今日已到 / 两条箱状态预警。"""
    anchor_day = _parse_dt(anchor).date()
    result = {
        "transit_groups": {}, "arrived_groups": {}, "skus": {},
        "transit_loads": set(), "arrived_loads": set(),
        "transit": {"boxes": set(), "qty": 0.0},
        "arrived": {"boxes": set(), "qty": 0.0},
        "unconfirmed": {"loads": set(), "groups": {}, "boxes": set(), "qty": 0.0},
        "arrived_overdue": {"boxes": set(), "lines": 0, "qty": 0.0, "amount": 0.0, "max_hours": 0.0},
        "overdue_boxes": [],
    }
    if not codes:
        return result
    box_cols = set(str(r[1]) for r in sconn.execute("PRAGMA table_info(dm_box_status)"))
    asn_expr = "asn_status" if "asn_status" in box_cols else "NULL AS asn_status"
    open_expr = "asn_open_qty" if "asn_open_qty" in box_cols else "NULL AS asn_open_qty"
    open_skus = set()
    try:
        unrec_cols = set(str(r[1]) for r in sconn.execute("PRAGMA table_info(dm_unreceived_balance)"))
        if "asn_status" in unrec_cols:
            for r in sconn.execute(
                    "SELECT warehouse_code, sku, qty_open, asn_status FROM dm_unreceived_balance "
                    "WHERE warehouse_code IN (%s) AND qty_open > 0" % _in_clause(codes), list(codes)):
                if not _closed_asn(str(r[3] or "").strip()):
                    open_skus.add((str(r[0] or ""), str(r[1] or "").strip()))
    except sqlite3.Error:
        pass
    sql = (
        "SELECT warehouse_code, load_id, box_no, load_time, plate_no, confirm_status, "
        "arrival_time, sku, qty, qty_received, " + asn_expr + ", " + open_expr + " FROM dm_box_status "
        "WHERE warehouse_code IN (%s)" % _in_clause(codes)
    )
    groups_with_arrival = set()
    for row in sconn.execute(sql, list(codes)):
        wh = str(row[0] or "")
        load_id = str(row[1] or "").strip()
        box_no = str(row[2] or "").strip()
        load_time = str(row[3] or "").strip()
        plate = str(row[4] or "").strip()
        confirm = str(row[5] or "").strip()
        arrival = str(row[6] or "").strip()
        sku = str(row[7] or "").strip()
        qty = float(row[8] or 0.0)
        recv = float(row[9] or 0.0)
        asn_status = str(row[10] or "").strip() if len(row) > 10 else ""
        asn_open_qty = None
        if len(row) > 11 and row[11] is not None:
            try:
                asn_open_qty = float(row[11])
            except (TypeError, ValueError):
                asn_open_qty = None
        price = prices.get(sku, 0.0)
        load_dt = _parse_dt(load_time)
        arr_dt = _parse_dt(arrival)
        group_key = ("L", load_id) if load_id else ("S", box_no)
        is_transit = bool(load_time) and not arrival
        is_arrived_today = bool(arr_dt) and arr_dt.date() == anchor_day
        if arrival:
            groups_with_arrival.add(group_key)

        if is_transit:
            result["transit"]["boxes"].add((wh, box_no))
            result["transit"]["qty"] += qty
            result["transit_groups"].setdefault(group_key, {"single": not load_id})[ "rows"] = result["transit_groups"].get(group_key, {}).get("rows", []) + [row]
            if load_id:
                result["transit_loads"].add(load_id)
        if is_arrived_today:
            result["arrived"]["boxes"].add((wh, box_no))
            result["arrived"]["qty"] += qty
            result["arrived_groups"].setdefault(group_key, {"single": not load_id})[ "rows"] = result["arrived_groups"].get(group_key, {}).get("rows", []) + [row]
            if load_id:
                result["arrived_loads"].add(load_id)

        # 已确认未收货超期：已到货、超过小时阈值仍未收完
        status_valid = bool(asn_status) and asn_status.upper() != "NONE" and not _closed_asn(asn_status)
        has_open = (asn_open_qty > 0) if asn_open_qty is not None else ((wh, sku) in open_skus)
        if arr_dt is not None and qty - recv > 1e-9 and status_valid and has_open:
            th_hours, enabled = _threshold(overrides, wh, "arrived_not_received_overdue")
            if enabled:
                waited = (now - arr_dt).total_seconds() / 3600.0
                if waited > th_hours:
                    open_qty = qty - recv
                    od = result["arrived_overdue"]
                    od["boxes"].add((wh, box_no))
                    od["lines"] += 1
                    od["qty"] += open_qty
                    od["amount"] += open_qty * price
                    if waited > od["max_hours"]:
                        od["max_hours"] = waited
                    if len(result["overdue_boxes"]) < 500:
                        result["overdue_boxes"].append({
                            "warehouse_code": wh, "load_id": load_id, "box_no": box_no,
                            "arrival_time": arrival, "sku": sku, "qty_open": _round(open_qty, 4),
                            "amount": _round(open_qty * price), "waited_hours": _round(waited, 1),
                        })
    # 在途超期未确认按装载单（车次）判断：整车只要已有箱到货确认，剩余未确认箱不计；
    # 仅 1-2 箱未确认的小载也不按车次计超期。
    for group_key, item in result["transit_groups"].items():
        rows = item.get("rows") or []
        if not rows or group_key in groups_with_arrival:
            continue
        box_set = set((str(r[0] or ""), str(r[2] or "")) for r in rows)
        if len(box_set) <= 2:
            continue
        load_times = [_parse_dt(str(r[3] or "").strip()) for r in rows]
        load_times = [t for t in load_times if t is not None]
        if not load_times:
            continue
        load_dt = min(load_times)
        wh = str(rows[0][0] or "")
        load_id = str(rows[0][1] or "").strip()
        th_days, enabled = _threshold(overrides, wh, "transit_unconfirmed_overdue")
        if not (enabled and now - load_dt > datetime.timedelta(days=th_days)):
            continue
        bucket = result["unconfirmed"]
        if load_id:
            bucket["loads"].add((wh, load_id))
        bucket["groups"][group_key] = {"rows": list(rows)}
        for r in rows:
            bucket["boxes"].add((str(r[0] or ""), str(r[2] or "")))
            bucket["qty"] += float(r[8] or 0.0)
    return result


def _finish_groups(groups, prices, overrides=None):
    """把按 load 收集的原始行折叠成展示用装载单列表。"""
    out = []
    for _key, item in groups.items():
        rows = item.get("rows") or []
        if not rows:
            continue
        whs = set()
        boxes = set()
        skus = set()
        qty = 0.0
        amount = 0.0
        min_load = None
        max_arrival = None
        load_id = ""
        single_box = ""
        plates = set()
        for row in rows:
            wh = str(row[0] or "")
            whs.add(wh)
            boxes.add((wh, str(row[2] or "")))
            sku = str(row[7] or "").strip()
            skus.add(sku)
            q = float(row[8] or 0.0)
            qty += q
            amount += q * prices.get(sku, 0.0)
            lid = str(row[1] or "").strip()
            if lid:
                load_id = lid
            if not single_box:
                single_box = str(row[2] or "").strip()
            load_time = str(row[3] or "").strip()
            if load_time and (min_load is None or load_time < min_load):
                min_load = load_time
            arrival = str(row[6] or "").strip()
            if arrival and (max_arrival is None or arrival > max_arrival):
                max_arrival = arrival
            plate = str(row[4] or "").strip()
            if plate:
                plates.add(plate)
        out.append({
            "load_id": load_id,
            "box_no": "" if load_id else single_box,
            "single": not bool(load_id),
            "warehouse_codes": sorted(whs),
            "center_name": _center_of(load_id),
            "plate_no": list(plates)[0] if plates else "",
            "load_time": min_load or "",
            "arrival_time": max_arrival or "",
            "boxes": len(boxes),
            "skus": len(skus),
            "lines": len(rows),
            "qty": _round(qty, 4),
            "amount": _round(amount),
        })
    return out


def _by_center(groups, prices):
    acc = {}
    for item in groups:
        center = item["center_name"]
        bucket = acc.setdefault(center, {
            "center_name": center, "loads": set(), "load_groups": 0,
            "boxes": 0, "qty": 0.0, "amount": 0.0,
        })
        if item["load_id"]:
            bucket["loads"].add(item["load_id"])
        bucket["load_groups"] += 1
        bucket["boxes"] += int(item["boxes"])
        bucket["qty"] += float(item["qty"])
        bucket["amount"] += float(item["amount"])
    out = []
    for bucket in acc.values():
        bucket["loads"] = len(bucket["loads"])
        bucket["qty"] = _round(bucket["qty"], 4)
        bucket["amount"] = _round(bucket["amount"])
        out.append(bucket)
    out.sort(key=lambda x: (-x["boxes"], x["center_name"]))
    return out


def _flow_unreceived(conn, sconn, codes, anchor, prices, overrides):
    result = {
        "orders": set(), "lines": 0, "qty": 0.0, "amount": 0.0,
        "overdue_orders": set(), "overdue_qty": 0.0, "overdue_amount": 0.0, "overdue_lines": 0,
        "by_source": {}, "by_date": {}, "oldest": "",
    }
    if not codes:
        return result
    anchor_dt = _parse_dt(anchor)
    unrec_cols = set(str(r[1]) for r in sconn.execute("PRAGMA table_info(dm_unreceived_balance)"))
    asn_expr = "asn_status" if "asn_status" in unrec_cols else "NULL AS asn_status"
    sql = (
        "SELECT warehouse_code, asn_no, sku, asn_type, ext_prefix, entry_dt, "
        "qty_expected, qty_received, qty_open, " + asn_expr + " FROM dm_unreceived_balance "
        "WHERE warehouse_code IN (%s) AND qty_open > 0" % _in_clause(codes)
    )
    for row in sconn.execute(sql, list(codes)):
        wh = str(row[0] or "")
        asn = str(row[1] or "").strip()
        sku = str(row[2] or "").strip()
        asn_type = str(row[3] or "").strip()
        ext = str(row[4] or "").strip()
        entry_dt = str(row[5] or "").strip()
        qty = float(row[8] or 0.0)
        asn_status = str(row[9] or "").strip() if len(row) > 9 else ""
        if _closed_asn(asn_status):
            continue
        if qty <= 0:
            continue
        price = prices.get(sku, 0.0)
        amount = qty * price
        source = _source_of_unreceived(asn_type, ext)
        result["orders"].add((wh, asn))
        result["lines"] += 1
        result["qty"] += qty
        result["amount"] += amount
        entry_day = entry_dt[:10]
        if entry_day and (not result["oldest"] or entry_day < result["oldest"]):
            result["oldest"] = entry_day

        b = result["by_source"].setdefault(source, {
            "source_name": source, "orders": set(), "lines": 0, "qty": 0.0, "amount": 0.0,
        })
        b["orders"].add((wh, asn))
        b["lines"] += 1
        b["qty"] += qty
        b["amount"] += amount

        dkey = entry_day or ""
        d = result["by_date"].setdefault(dkey, {
            "entry_date": dkey, "orders": set(), "lines": 0, "qty": 0.0, "amount": 0.0,
            "overdue_orders": set(),
        })
        d["orders"].add((wh, asn))
        d["lines"] += 1
        d["qty"] += qty
        d["amount"] += amount

        entry_dt_parsed = _parse_dt(entry_day)
        th_days, enabled = _threshold(overrides, wh, "unreceived_overdue")
        if enabled and entry_dt_parsed is not None and anchor_dt is not None and (anchor_dt - entry_dt_parsed) > datetime.timedelta(days=th_days):
            result["overdue_orders"].add((wh, asn))
            result["overdue_qty"] += qty
            result["overdue_amount"] += amount
            result["overdue_lines"] += 1
            d["overdue_orders"].add((wh, asn))
    return result


def _flow_unshipped(sconn, codes, anchor, prices, overrides):
    result = {
        "boxes": set(), "lines": 0, "qty": 0.0, "amount": 0.0, "earliest": "",
        "overdue_boxes": set(), "overdue_lines": 0, "overdue_qty": 0.0, "overdue_amount": 0.0,
        "by_source": {}, "by_date": {},
    }
    if not codes:
        return result
    anchor_day = _parse_dt(anchor).date()
    sql = (
        "SELECT warehouse_code, biz_date, box_no, load_no, sku, qty, external_no, load_time "
        "FROM dm_box_unshipped WHERE warehouse_code IN (%s)" % _in_clause(codes)
    )
    for row in sconn.execute(sql, list(codes)):
        wh = str(row[0] or "")
        biz_date = str(row[1] or "").strip()
        box_no = str(row[2] or "").strip()
        sku = str(row[4] or "").strip()
        qty = float(row[5] or 0.0)
        if qty <= 0:
            continue
        ext = str(row[6] or "").strip()
        price = prices.get(sku, 0.0)
        amount = qty * price
        source = _source_of_unshipped(ext)
        result["boxes"].add((wh, box_no))
        result["lines"] += 1
        result["qty"] += qty
        result["amount"] += amount
        if biz_date and (not result["earliest"] or biz_date < result["earliest"]):
            result["earliest"] = biz_date

        b = result["by_source"].setdefault(source, {
            "source_name": source, "boxes": set(), "lines": 0, "qty": 0.0, "amount": 0.0,
            "earliest_biz_date": "",
        })
        b["boxes"].add((wh, box_no))
        b["lines"] += 1
        b["qty"] += qty
        b["amount"] += amount
        if biz_date and (not b["earliest_biz_date"] or biz_date < b["earliest_biz_date"]):
            b["earliest_biz_date"] = biz_date

        d = result["by_date"].setdefault(biz_date or "", {
            "biz_date": biz_date or "", "boxes": set(), "lines": 0, "qty": 0.0, "amount": 0.0,
        })
        d["boxes"].add((wh, box_no))
        d["lines"] += 1
        d["qty"] += qty
        d["amount"] += amount

        th_days, enabled = _threshold(overrides, wh, "box_unshipped_overdue")
        biz_day = _parse_dt(biz_date)
        if enabled and biz_day is not None and (anchor_day - biz_day.date()).days > th_days:
            result["overdue_boxes"].add((wh, box_no))
            result["overdue_lines"] += 1
            result["overdue_qty"] += qty
            result["overdue_amount"] += amount
    return result


def _flow_pending_overdue(conn, codes, anchor, prices, overrides):
    """已收货未上架超期：沿用总览 pending 口径（DataDrive 行、qty_put<qty_recv、截至 anchor）。"""
    total = {"lines": 0, "qty": 0.0, "amount": 0.0}
    if not codes:
        return total
    anchor_dt = _parse_dt(anchor)
    sql = (
        "SELECT l.warehouse_code AS wh, l.recv_date AS recv_date, COUNT(*) AS lines, "
        "COALESCE(SUM(COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)), 0) AS qty, "
        "COALESCE(SUM((COALESCE(l.qty_recv, 0) - COALESCE(l.qty_put, 0)) * COALESCE(p.price, 0)), 0) AS amount "
        "FROM inbound_lines l LEFT JOIN part_master p ON p.sku = TRIM(l.part_code) "
        "WHERE l.warehouse_code IN (%s) AND l.authority = 'dm' "
        "AND COALESCE(l.qty_put, 0) < COALESCE(l.qty_recv, 0) AND l.recv_date <= ? "
        "AND l.recv_date IS NOT NULL AND l.recv_date <> '' "
        "GROUP BY l.warehouse_code, l.recv_date" % _in_clause(codes)
    )
    for row in conn.execute(sql, list(codes) + [anchor]):
        wh = str(row[0] or "")
        recv_dt = _parse_dt(str(row[1] or ""))
        if recv_dt is None or anchor_dt is None:
            continue
        th_days, enabled = _threshold(overrides, wh, "pending_putaway_overdue")
        if not enabled:
            continue
        if (anchor_dt - recv_dt) > datetime.timedelta(days=th_days):
            total["lines"] += int(row[2] or 0)
            total["qty"] += float(row[3] or 0.0)
            total["amount"] += float(row[4] or 0.0)
    return total


def build_flow(conn, codes, anchor, snapshot_path=None, warehouse_names=None, now=None):
    """构建状态快照版块；读快照库失败/不存在时优雅降级为空。"""
    codes = list(codes or [])
    names = warehouse_names if warehouse_names is not None else _warehouse_names(conn)
    empty = _empty_flow(codes)
    path = snapshot_path or snapshots.snapshot_db_path()
    if not codes or not path or not os.path.isfile(path):
        return empty
    try:
        sconn = snapshots.connect(readonly=True, path=path)
    except sqlite3.Error:
        return empty
    try:
        anchor_day = _parse_dt(anchor).date()
        now_dt = _parse_dt(now) if now else _parse_dt(db.now_str())
        if now_dt is None:
            now_dt = datetime.datetime.combine(anchor_day, datetime.time(23, 59, 59))
        if anchor_day is None:
            anchor_day = now_dt.date()
            anchor = anchor_day.isoformat()

        versions = {}
        try:
            versions = _load_snapshot_versions(sconn, codes)
        except sqlite3.Error:
            return empty
        if not versions:
            return empty

        prices = _load_prices(conn)
        overrides = _settings(sconn, codes)
        confirmed_set = _confirmed_warehouses(sconn, codes)
        coverage = {}
        stamps = []
        for dataset in ("unreceived_balance", "box_status", "box_unshipped"):
            info = versions.get(dataset) or {}
            stamp = info.get("latest")
            if stamp:
                stamps.append(stamp)
            coverage[dataset] = {
                "warehouses": len(info.get("code_set") or ()),
                "total": len(codes),
                "snapshot_at": stamp,
            }

        flow = _empty_flow(codes)
        flow["available"] = bool(versions)
        flow["snapshot_at"] = max(stamps) if stamps else None
        flow["coverage"] = coverage

        # ---- 未收结余 ----
        un = _flow_unreceived(conn, sconn, codes, anchor, prices, overrides)
        by_source = []
        for bucket in un["by_source"].values():
            bucket["orders"] = len(bucket["orders"])
            bucket["qty"] = _round(bucket["qty"], 4)
            bucket["amount"] = _round(bucket["amount"])
            by_source.append(bucket)
        by_source.sort(key=lambda x: (-x["amount"], x["source_name"]))
        by_date = []
        for bucket in un["by_date"].values():
            bucket["orders"] = len(bucket["orders"])
            bucket["overdue_orders"] = len(bucket["overdue_orders"])
            bucket["qty"] = _round(bucket["qty"], 4)
            bucket["amount"] = _round(bucket["amount"])
            by_date.append(bucket)
        by_date.sort(key=lambda x: x["entry_date"], reverse=True)
        flow["unreceived"] = {
            "by_source": by_source,
            "by_date": by_date,
            "oldest_entry_date": un["oldest"],
        }
        flow["kpi"]["unreceived"] = {
            "orders": len(un["orders"]), "lines": un["lines"],
            "qty": _round(un["qty"], 4), "amount": _round(un["amount"]),
            "overdue_orders": len(un["overdue_orders"]),
        }

        # ---- 已装箱未发运 ----
        us = _flow_unshipped(sconn, codes, anchor, prices, overrides)
        us_source = []
        for bucket in us["by_source"].values():
            bucket["boxes"] = len(bucket["boxes"])
            bucket["qty"] = _round(bucket["qty"], 4)
            bucket["amount"] = _round(bucket["amount"])
            us_source.append(bucket)
        us_source.sort(key=lambda x: (-x["amount"], x["source_name"]))
        us_date = []
        for bucket in us["by_date"].values():
            bucket["boxes"] = len(bucket["boxes"])
            bucket["qty"] = _round(bucket["qty"], 4)
            bucket["amount"] = _round(bucket["amount"])
            us_date.append(bucket)
        us_date.sort(key=lambda x: x["biz_date"], reverse=True)
        flow["unshipped"] = {
            "by_source": us_source,
            "by_date": us_date,
            "overdue_boxes": len(us["overdue_boxes"]),
        }
        flow["kpi"]["unshipped"] = {
            "boxes": len(us["boxes"]), "lines": us["lines"],
            "qty": _round(us["qty"], 4), "amount": _round(us["amount"]),
            "earliest_biz_date": us["earliest"],
        }

        # ---- 箱状态：在途 / 今日已到 ----
        bs = _flow_box_status(sconn, codes, anchor, now_dt, prices, overrides)
        transit_groups = _finish_groups(bs["transit_groups"], prices)
        arrived_groups = _finish_groups(bs["arrived_groups"], prices)
        transit_groups.sort(key=lambda x: (x["load_time"], x["load_id"]), reverse=True)
        arrived_groups.sort(key=lambda x: (x["arrival_time"], x["load_id"]), reverse=True)
        transit_by_center = _by_center(transit_groups, prices)
        arrived_by_center = _by_center(arrived_groups, prices)
        flow["transit"] = {"by_load": transit_groups, "by_center": transit_by_center}
        flow["arrived_today"] = {"by_load": arrived_groups, "by_center": arrived_by_center}

        # 汇总在途/已到的金额（按 SKU 量 × 价格）
        transit_amount = sum(x["amount"] for x in transit_groups)
        arrived_amount = sum(x["amount"] for x in arrived_groups)
        flow["kpi"]["transit"] = {
            "loads": len(bs["transit_loads"]), "load_groups": len(transit_groups),
            "boxes": len(bs["transit"]["boxes"]), "qty": _round(bs["transit"]["qty"], 4),
            "amount": _round(transit_amount),
        }
        flow["kpi"]["arrived_today"] = {
            "loads": len(bs["arrived_loads"]), "load_groups": len(arrived_groups),
            "boxes": len(bs["arrived"]["boxes"]), "qty": _round(bs["arrived"]["qty"], 4),
            "amount": _round(arrived_amount),
        }

        # 在途超期未确认金额：从原始行按 qty × price 汇总
        unconfirmed_groups = bs["unconfirmed"]["groups"]
        unconfirmed = _finish_groups(unconfirmed_groups, prices)
        unconfirmed_amount = sum(x["amount"] for x in unconfirmed)
        overdue_boxes = bs["overdue_boxes"]
        overdue_boxes.sort(key=lambda x: (-x["waited_hours"], x["warehouse_code"], x["box_no"]))

        # ---- 已收未上架超期 ----
        po = _flow_pending_overdue(conn, codes, anchor, prices, overrides)

        # ---- 5 类预警 ----
        alert_rows = {
            "transit_unconfirmed_overdue": {
                "count": len(bs["unconfirmed"]["loads"]), "qty": _round(bs["unconfirmed"]["qty"], 4),
                "amount": _round(unconfirmed_amount), "boxes": len(bs["unconfirmed"]["boxes"]),
                "load_groups": len(unconfirmed),
            },
            "box_unshipped_overdue": {
                "count": len(us["overdue_boxes"]), "qty": _round(us["overdue_qty"], 4),
                "amount": _round(us["overdue_amount"]), "boxes": len(us["overdue_boxes"]),
                "lines": us["overdue_lines"],
            },
            "arrived_not_received_overdue": {
                "count": len(bs["arrived_overdue"]["boxes"]),
                "qty": _round(bs["arrived_overdue"]["qty"], 4),
                "amount": _round(bs["arrived_overdue"]["amount"]),
                "boxes": len(bs["arrived_overdue"]["boxes"]),
                "lines": bs["arrived_overdue"]["lines"],
                "max_hours": _round(bs["arrived_overdue"]["max_hours"], 1),
            },
            "unreceived_overdue": {
                "count": len(un["overdue_orders"]), "qty": _round(un["overdue_qty"], 4),
                "amount": _round(un["overdue_amount"]), "lines": un["overdue_lines"],
                "orders": len(un["overdue_orders"]),
            },
            "pending_putaway_overdue": {
                "count": po["lines"], "qty": _round(po["qty"], 4),
                "amount": _round(po["amount"]), "lines": po["lines"],
            },
        }
        confirmed_codes = [str(code) for code in codes if str(code) in confirmed_set]
        pending_codes = [str(code) for code in codes if str(code) not in confirmed_set]
        alerts = []
        thresholds = {}
        for key, title, value, unit, unit_label in ALERT_DEFAULTS:
            extra = alert_rows.get(key) or {}
            distinct = sorted({
                round(float(overrides[(wh, key)][0]), 4)
                for wh in confirmed_codes
                if (wh, key) in overrides and overrides[(wh, key)][1]
            })
            shown = distinct[0] if len(distinct) == 1 else None
            thresholds[key] = {
                "value": shown, "unit": unit, "unit_label": unit_label, "values": distinct,
            }
            alerts.append({
                "key": key, "title": title, "count": int(extra.get("count") or 0),
                "unit": unit_label, "qty": _round(extra.get("qty") or 0.0, 4),
                "amount": _round(extra.get("amount") or 0.0),
                "threshold": shown, "threshold_unit": unit, "threshold_values": distinct,
                "details": {k: v for k, v in extra.items() if k not in ("count", "qty", "amount")},
            })
        flow["alerts"] = alerts
        flow["thresholds"] = thresholds
        flow["thresholds_state"] = {
            "confirmed_warehouses": confirmed_codes,
            "pending_warehouses": pending_codes,
            "confirmed_count": len(confirmed_codes),
            "pending_count": len(pending_codes),
            "any_confirmed": bool(confirmed_codes),
            "all_confirmed": bool(codes) and len(confirmed_codes) == len(codes),
        }
        flow["thresholds_confirmed"] = flow["thresholds_state"]["all_confirmed"]
        if not confirmed_codes:
            flow["thresholds_note"] = "预警阈值待逐仓确认后显示。"
        elif pending_codes:
            flow["thresholds_note"] = "仅统计已确认阈值的 %d 个仓；另有 %d 个仓待确认。" % (
                len(confirmed_codes), len(pending_codes))
        else:
            flow["thresholds_note"] = ""
        return flow
    except sqlite3.Error:
        return empty
    finally:
        try:
            sconn.close()
        except Exception:  # noqa: BLE001
            pass


_FLOW_CACHE = {}
_FLOW_INFLIGHT = {}
_FLOW_CACHE_LOCK = threading.Lock()
_FLOW_CACHE_TTL = 180.0
_FLOW_CACHE_MAX = 32
_FLOW_BUILD_WAIT = 180.0
_FLOW_EPOCH = 0


def clear_flow_cache():
    """测试/运维/阈值确认后清空进程内快照汇总缓存。

    同时推进 epoch 并把它放进缓存键：清空瞬间仍在后台跑的旧配置刷新只会写回
    旧 key，不会被新请求读到。确认/保存阈值接口在同一服务进程内调用本函数。
    """
    global _FLOW_EPOCH
    with _FLOW_CACHE_LOCK:
        _FLOW_EPOCH += 1
        _FLOW_CACHE.clear()
        _FLOW_INFLIGHT.clear()


def _open_ro_main():
    """后台刷新线程用自己的只读连接，不复用请求线程的 SQLite 连接。"""
    raw = os.path.abspath(db.DB_PATH).replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    return sqlite3.connect("file:%s?mode=ro" % raw, uri=True)


def _store_flow(key, value):
    with _FLOW_CACHE_LOCK:
        if len(_FLOW_CACHE) >= _FLOW_CACHE_MAX and key not in _FLOW_CACHE:
            oldest = min(_FLOW_CACHE, key=lambda k: _FLOW_CACHE[k][0])
            _FLOW_CACHE.pop(oldest, None)
        _FLOW_CACHE[key] = (time.monotonic(), value)


def _refresh_flow_worker(key, event, codes, anchor, snapshot_path, warehouse_names):
    """后台重算快照汇总；失败时保留旧缓存并释放单飞槽。"""
    try:
        conn = _open_ro_main()
        try:
            value = build_flow(
                conn, codes, anchor, snapshot_path=snapshot_path,
                warehouse_names=warehouse_names, now=None,
            )
        finally:
            conn.close()
        _store_flow(key, value)
    except Exception:  # noqa: BLE001 -- 后台刷新失败不能影响请求，保留旧缓存
        pass
    finally:
        with _FLOW_CACHE_LOCK:
            if _FLOW_INFLIGHT.get(key) is event:
                _FLOW_INFLIGHT.pop(key, None)
            event.set()


def build_flow_cached(conn, codes, anchor, snapshot_path=None, warehouse_names=None, now=None, ttl=None):
    """带进程内缓存的 build_flow（stale-while-revalidate + 单飞）。

    快照库 16 仓全量聚合在 Python 里是秒级 CPU 工作；生产上单核与业务查询竞争时
    会放大到十几秒。这里按（权限仓集合、业务日、快照库路径）缓存 180 秒：
    - 命中且未过期：直接返回；
    - 命中但已过期：立即返回旧值，同时在后台线程重算（同一 key 只跑一个）；
    - 冷启动首次：同步算一次并缓存，之后所有请求都不再阻塞在聚合上。
    结果只含所传 codes 的数据，不会跨权限复用。
    """
    ttl = _FLOW_CACHE_TTL if ttl is None else float(ttl)
    path = snapshot_path if snapshot_path is not None else snapshots.snapshot_db_path()
    with _FLOW_CACHE_LOCK:
        epoch = _FLOW_EPOCH
    key = (tuple(codes or ()), str(anchor), str(path or ""), epoch)
    if ttl <= 0:
        return build_flow(
            conn, codes, anchor, snapshot_path=snapshot_path,
            warehouse_names=warehouse_names, now=now,
        )
    now_mono = time.monotonic()
    entry = None
    start_refresh = False
    event = None
    owner = False
    with _FLOW_CACHE_LOCK:
        entry = _FLOW_CACHE.get(key)
        if entry is not None:
            if (now_mono - entry[0]) >= ttl and key not in _FLOW_INFLIGHT:
                event = threading.Event()
                _FLOW_INFLIGHT[key] = event
                start_refresh = True
        else:
            event = _FLOW_INFLIGHT.get(key)
            if event is None:
                event = threading.Event()
                _FLOW_INFLIGHT[key] = event
                owner = True
    if entry is not None:
        stale_value = entry[1]
        if start_refresh:
            capture = dict(warehouse_names) if isinstance(warehouse_names, dict) else warehouse_names
            th = threading.Thread(
                target=_refresh_flow_worker,
                args=(key, event, tuple(codes or ()), anchor, path, capture),
                name="inbound-flow-refresh", daemon=True,
            )
            th.start()
        return stale_value
    if not owner:
        event.wait(_FLOW_BUILD_WAIT)
        with _FLOW_CACHE_LOCK:
            entry = _FLOW_CACHE.get(key)
            if entry is not None:
                return entry[1]
        # 另一个请求的冷启动构建失败/超时：本次自己算一次兜底（不再占用单飞槽）。
        return build_flow(
            conn, codes, anchor, snapshot_path=snapshot_path,
            warehouse_names=warehouse_names, now=now,
        )
    try:
        value = build_flow(
            conn, codes, anchor, snapshot_path=snapshot_path,
            warehouse_names=warehouse_names, now=now,
        )
        _store_flow(key, value)
        return value
    finally:
        if owner and event is not None:
            with _FLOW_CACHE_LOCK:
                if _FLOW_INFLIGHT.get(key) is event:
                    _FLOW_INFLIGHT.pop(key, None)
                event.set()
