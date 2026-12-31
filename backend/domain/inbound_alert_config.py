# -*- coding: utf-8 -*-
"""入库总览 · 每仓预警阈值配置。

- `dm_alert_config` 保存“草稿”：管理员可以反复调整、保存，但草稿不参与预警计算；
- 只有执行“确认”后，才把草稿完整复制到 `dm_alert_active` 并写入
  `dm_alert_confirmations`，从这一刻起该仓的 5 类预警才按已确认阈值生效；
- 未确认的仓在 `inbound_flow.build_flow` 中五类预警全部视为未启用，不显示、
  不参与任何超期计数。再次修改草稿并重新确认后，生效值才会更新。
"""
import math
import sqlite3
from collections.abc import Mapping

from backend.core import db
from backend.core import snapshots
from backend.core import warehouses
from backend.domain import inbound_flow

ALERT_DEFAULTS = inbound_flow.ALERT_DEFAULTS
MAX_THRESHOLD = 100000.0


class AlertConfigError(ValueError):
    pass


def _in_clause(codes):
    return ",".join("?" for _ in codes)


def _defaults_by_key():
    return {item[0]: item for item in ALERT_DEFAULTS}


def _default_items():
    return [
        {
            "key": key, "title": title, "threshold_value": float(value),
            "unit": unit, "unit_label": label, "enabled": True,
        }
        for key, title, value, unit, label in ALERT_DEFAULTS
    ]


def normalize_items(items):
    """校验请求里的 5 项草稿：必须恰好覆盖五类，数值为正的有限数。"""
    if not isinstance(items, list):
        raise AlertConfigError("items 必须是数组")
    specs = _defaults_by_key()
    found = {}
    for raw in items:
        if not isinstance(raw, dict):
            raise AlertConfigError("阈值项格式不正确")
        key = str(raw.get("key") or "").strip()
        if key not in specs:
            raise AlertConfigError("未知的预警类型：%s" % (key or "（空）"))
        if key in found:
            raise AlertConfigError("预警类型重复：%s" % specs[key][1])
        title, unit, _label = specs[key][1], specs[key][3], specs[key][4]
        value = raw.get("threshold_value")
        if isinstance(value, bool) or value is None or value == "":
            raise AlertConfigError("%s：请填写大于 0 的阈值" % title)
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise AlertConfigError("%s：阈值必须是数值" % title)
        if not math.isfinite(number) or number <= 0 or number > MAX_THRESHOLD:
            raise AlertConfigError("%s：阈值需大于 0 且不超过 %d %s" % (title, int(MAX_THRESHOLD), unit))
        enabled = raw.get("enabled", True)
        if isinstance(enabled, bool):
            pass
        elif enabled in (0, 1):
            enabled = bool(enabled)
        else:
            raise AlertConfigError("%s：启用标记必须是布尔值" % title)
        found[key] = {
            "key": key, "title": title, "threshold_value": round(number, 4),
            "unit": unit, "unit_label": _label, "enabled": enabled,
        }
    missing = [specs[key][1] for key, *_ in ALERT_DEFAULTS if key not in found]
    if missing:
        raise AlertConfigError("请填写全部 5 项阈值，缺少：%s" % "、".join(missing))
    return [found[key] for key, *_ in ALERT_DEFAULTS]


def _read_rows(sconn, table, codes):
    """读某张阈值表的 (wh,key) -> (value, enabled, updated_at)；缺表时容错为空。"""
    if not codes:
        return {}
    out = {}
    try:
        cur = sconn.execute(
            "SELECT warehouse_code, alert_key, threshold_value, enabled, updated_at FROM %s "
            "WHERE warehouse_code IN (%s)" % (table, _in_clause(codes)), list(codes))
        for row in cur:
            key = str(row[1] or "")
            if key not in _defaults_by_key():
                continue
            try:
                value = float(row[2])
            except (TypeError, ValueError):
                continue
            out[(str(row[0] or ""), key)] = (
                max(0.0, value), int(row[3] or 0) != 0, str(row[4] or ""),
            )
    except sqlite3.Error:
        return {}
    return out


def _read_confirmations(sconn, codes):
    if not codes:
        return {}
    out = {}
    try:
        cur = sconn.execute(
            "SELECT warehouse_code, confirmed_at, confirmed_by, confirmed_by_name, revision "
            "FROM dm_alert_confirmations WHERE warehouse_code IN (%s)" % _in_clause(codes),
            list(codes))
        for row in cur:
            out[str(row[0] or "")] = {
                "warehouse_code": str(row[0] or ""),
                "confirmed_at": str(row[1] or ""),
                "confirmed_by": str(row[2] or ""),
                "confirmed_by_name": str(row[3] or ""),
                "revision": int(row[4] or 0),
            }
    except sqlite3.Error:
        return {}
    return out


def _materialize(rows, warehouse_code):
    items = []
    for spec in _default_items():
        key = spec["key"]
        row = rows.get((warehouse_code, key))
        if row is not None:
            spec["threshold_value"] = round(float(row[0]), 4)
            spec["enabled"] = bool(row[1])
        items.append(spec)
    return items


def _items_from_rows(rows, warehouse_code):
    return _materialize(rows, warehouse_code)


def get_warehouse_settings(sconn, warehouse_code):
    """单仓状态（供 API 列表与测试使用）：草稿、生效值、确认元数据、是否有未确认改动。"""
    code = str(warehouse_code or "").strip()
    confirmed = _read_confirmations(sconn, [code]).get(code)
    draft_rows = _read_rows(sconn, "dm_alert_config", [code])
    active_rows = _read_rows(sconn, "dm_alert_active", [code]) if confirmed else {}
    draft_items = _materialize(draft_rows, code)
    active_items = _materialize(active_rows, code) if confirmed else []
    dirty = False
    if confirmed:
        for item in draft_items:
            row = active_rows.get((code, item["key"]))
            if row is None or abs(row[0] - item["threshold_value"]) > 1e-9 or row[1] != item["enabled"]:
                dirty = True
                break
    out_items = []
    for index, item in enumerate(draft_items):
        active = active_items[index] if confirmed else None
        out_items.append(dict(
            item,
            default_value=float(ALERT_DEFAULTS[index][2]),
            effective_value=(active["threshold_value"] if active is not None else None),
            effective_enabled=(active["enabled"] if active is not None else None),
            updated_at=(draft_rows.get((code, item["key"])) or ("", "", ""))[2],
        ))
    return {
        "warehouse_code": code,
        "confirmed": bool(confirmed),
        "confirmed_at": (confirmed or {}).get("confirmed_at", ""),
        "confirmed_by": (confirmed or {}).get("confirmed_by", ""),
        "confirmed_by_name": (confirmed or {}).get("confirmed_by_name", ""),
        "revision": (confirmed or {}).get("revision", 0),
        "dirty": dirty,
        "items": out_items,
    }


def list_alert_settings(conn, sconn, codes=None):
    """返回启用仓库的阈值设置；传入 codes 时只返回该账号可见仓。"""
    warehouses_out = []
    allowed = None if codes is None else {str(c).strip() for c in codes if str(c or "").strip()}
    for warehouse in warehouses.list_warehouses(conn, enabled_only=True):
        code = str(warehouse.get("code") or "")
        if not code or (allowed is not None and code not in allowed):
            continue
        state = get_warehouse_settings(sconn, code)
        state["warehouse_name"] = warehouse.get("name") or code
        warehouses_out.append(state)
    return {
        "alerts": [
            {
                "key": key, "title": title, "unit": unit, "unit_label": label,
                "default_value": float(value),
            }
            for key, title, value, unit, label in ALERT_DEFAULTS
        ],
        "warehouses": warehouses_out,
    }


def save_draft(sconn, warehouse_code, items, now=None):
    """保存草稿到 dm_alert_config；不改变已生效的 dm_alert_active。"""
    code = str(warehouse_code or "").strip()
    if not code:
        raise AlertConfigError("warehouse_code 不能为空")
    normalized = normalize_items(items)
    stamp = now or db.now_str()
    try:
        sconn.execute("BEGIN IMMEDIATE")
        for item in normalized:
            sconn.execute(
                "INSERT INTO dm_alert_config "
                "(warehouse_code, alert_key, threshold_value, threshold_unit, enabled, updated_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(warehouse_code, alert_key) DO UPDATE SET "
                "threshold_value=excluded.threshold_value, threshold_unit=excluded.threshold_unit, "
                "enabled=excluded.enabled, updated_at=excluded.updated_at",
                (code, item["key"], item["threshold_value"], item["unit"],
                 1 if item["enabled"] else 0, stamp),
            )
        sconn.execute("COMMIT")
    except Exception:
        try:
            sconn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return {"warehouse_code": code, "items": normalized, "updated_at": stamp}


def _actor_of(user):
    """把确认人统一成可按 key 读取的映射，兼容 dict、sqlite3.Row 等行对象。"""
    if isinstance(user, Mapping):
        return user
    keys = getattr(user, "keys", None)
    if callable(keys):
        try:
            return {key: user[key] for key in keys()}
        except (IndexError, KeyError, TypeError):
            return {}
    return {}


def confirm(sconn, warehouse_code, user, now=None):
    """把当前草稿完整复制为生效值并记录确认人；未保存过草稿时按默认值确认。"""
    code = str(warehouse_code or "").strip()
    if not code:
        raise AlertConfigError("warehouse_code 不能为空")
    actor = _actor_of(user)
    username = str(actor.get("username") or "").strip()
    if not username:
        raise AlertConfigError("确认人不能为空")
    display_name = str(actor.get("display_name") or username).strip() or username
    stamp = now or db.now_str()
    try:
        sconn.execute("BEGIN IMMEDIATE")
        draft_rows = _read_rows(sconn, "dm_alert_config", [code])
        items = _materialize(draft_rows, code)
        row = sconn.execute(
            "SELECT revision FROM dm_alert_confirmations WHERE warehouse_code=?", (code,)
        ).fetchone()
        revision = int(row[0] or 0) + 1 if row is not None else 1
        for item in items:
            sconn.execute(
                "INSERT INTO dm_alert_active "
                "(warehouse_code, alert_key, threshold_value, threshold_unit, enabled, updated_at) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(warehouse_code, alert_key) DO UPDATE SET "
                "threshold_value=excluded.threshold_value, threshold_unit=excluded.threshold_unit, "
                "enabled=excluded.enabled, updated_at=excluded.updated_at",
                (code, item["key"], item["threshold_value"], item["unit"],
                 1 if item["enabled"] else 0, stamp),
            )
        sconn.execute(
            "INSERT INTO dm_alert_confirmations "
            "(warehouse_code, confirmed_at, confirmed_by, confirmed_by_name, revision) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(warehouse_code) DO UPDATE SET "
            "confirmed_at=excluded.confirmed_at, confirmed_by=excluded.confirmed_by, "
            "confirmed_by_name=excluded.confirmed_by_name, revision=excluded.revision",
            (code, stamp, username, display_name, revision),
        )
        sconn.execute("COMMIT")
    except Exception:
        try:
            sconn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return {
        "warehouse_code": code,
        "items": items,
        "revision": revision,
        "confirmed_at": stamp,
        "confirmed_by": username,
        "confirmed_by_name": display_name,
    }


def snapshot_write_conn(path=None):
    """打开/初始化快照写连接；调用方负责关闭。"""
    return snapshots.connect(readonly=False, path=path)
