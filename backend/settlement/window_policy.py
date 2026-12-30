# -*- coding: utf-8 -*-
"""夜间结算的业务日窗口策略。

业务日必须在 DM 取数窗口之外、并且来源静默后，才允许首次结算或自动重算：
- 每个仓分别看当前调度配置里仍在生效的取数窗口（v2: ship/receipt.window_days；
  v1: rolling_days）；调度未启用时退到 wh_warehouse.default_window_days，再退到
  manifest.window_days；两个结算相关查询取最大值。
- lag_days = max_window_days + buffer_days（默认 buffer=1）。例如窗口 5 天时，业务日
  至少要到 T+6 才结算：因为 T 日 08:05 起的 DM 窗口仍覆盖部分 T-5 日。
- 可选的 meta 覆盖：
  settle_lag_days        正整数：显式指定业务日最小年龄（运维/测试用，不再加 buffer）
  settle_window_buffer_days 默认 1，范围 1..30
  settle_quiet_minutes   默认 120，范围 0..720；0 表示关闭静默门槛
  settle_days            默认 7，范围 1..90；没有 settle_since 时的新日期追溯范围
  settle_since           可选 YYYY-MM-DD；新日期自动结算的最早业务日（避免上线时
                         追溯生成更早的历史 states）
已有 settle_state 的仓日（pending/settled/reopened/finalized）不受 settle_since / settle_days
限制；只是 finalized 不回算，且 finalized 的来源变化只告警不自动覆盖。

同一窗口+静默门槛也用于 finalized：settled 只是暂定值，可以按水位自动重算；
但一旦定稿，业务日必须已走出所有仍生效的源窗口，且最后一笔来源更新已静默，
否则 02:00 的自动定稿可能把仍会被 DM 回写的业务日提前冻结。
"""
import datetime

from backend.core import db
from backend.settlement import source_watermark

SCHEDULER_META = "dm_sync_scheduler_config_v1"
SETTLEMENT_QUERIES = ("ship_tracking", "receipt_putaway")
SCHEDULE_V2_KEYS = {"ship_tracking": "ship", "receipt_putaway": "receipt"}
DEFAULT_WINDOW_DAYS = 10
DEFAULT_DAYS = 7
DEFAULT_BUFFER_DAYS = 1
DEFAULT_QUIET_MINUTES = 120


def _meta(conn, key, default=None):
    try:
        value = db.get_meta(conn, key)
    except Exception:
        value = None
    return default if value is None or str(value).strip() == "" else str(value).strip()


def _int_meta(conn, key, default, low, high):
    try:
        value = int(_meta(conn, key, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _manifest_windows():
    """读两个 DM 查询的 manifest 默认窗口；失败时保守返回 10 天。"""
    out = {}
    try:
        from tools.dm_sync import registry
        for code in SETTLEMENT_QUERIES:
            manifest = registry.load_query(code)["manifest"]
            try:
                days = int(manifest.get("window_days") or 0)
            except (TypeError, ValueError):
                days = 0
            if days <= 0:
                try:
                    days = int(manifest.get("max_window_days") or 0)
                except (TypeError, ValueError):
                    days = 0
            out[code] = days if days > 0 else DEFAULT_WINDOW_DAYS
    except Exception:
        for code in SETTLEMENT_QUERIES:
            out.setdefault(code, DEFAULT_WINDOW_DAYS)
    return out


def _warehouse_defaults(conn, warehouse_code):
    try:
        row = conn.execute(
            "SELECT default_window_days FROM wh_warehouse WHERE code=?", (warehouse_code,)
        ).fetchone()
    except Exception:
        return {}
    if not row:
        return {}
    raw = row[0] if not hasattr(row, "keys") else row["default_window_days"]
    import json
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    out = {}
    if isinstance(data, dict):
        for code in SETTLEMENT_QUERIES:
            try:
                days = int(data.get(code) or 0)
            except (TypeError, ValueError):
                days = 0
            if days > 0:
                out[code] = days
    return out


def _scheduler_windows(conn, warehouse_code):
    """当前生效调度配置中该仓的窗口（仅该仓 enabled 时）。"""
    raw = _meta(conn, SCHEDULER_META, "")
    if not raw:
        return {}
    try:
        import json
        doc = json.loads(raw)
        cfg = doc.get("config") if isinstance(doc, dict) else None
    except (TypeError, ValueError):
        return {}
    if not isinstance(cfg, dict) or not cfg.get("enabled", True):
        return {}
    code = str(warehouse_code or "").strip().upper()
    out = {}
    if cfg.get("version") == 2:
        for item in cfg.get("warehouses") or []:
            if not isinstance(item, dict) or str(item.get("code") or "").strip().upper() != code:
                continue
            if not item.get("enabled"):
                return {}
            for query_code, field in SCHEDULE_V2_KEYS.items():
                spec = item.get(field) or {}
                if isinstance(spec, dict):
                    try:
                        days = int(spec.get("window_days") or 0)
                    except (TypeError, ValueError):
                        days = 0
                    if days > 0:
                        out[query_code] = days
            return out
        return out
    # v1: 单仓配置 + rolling_days
    if str(cfg.get("warehouse") or "").strip().upper() != code:
        return {}
    rolling = cfg.get("rolling_days") or {}
    if isinstance(rolling, dict):
        for query_code in SETTLEMENT_QUERIES:
            try:
                days = int(rolling.get(query_code) or 0)
            except (TypeError, ValueError):
                days = 0
            if days > 0:
                out[query_code] = days
    return out


def effective_windows(conn, warehouse_code):
    """返回 {query_code: {days, source}}；只覆盖影响结算日结的两类 DM 查询。"""
    manifest = _manifest_windows()
    scheduled = _scheduler_windows(conn, warehouse_code)
    defaults = _warehouse_defaults(conn, warehouse_code)
    out = {}
    for code in SETTLEMENT_QUERIES:
        if code in scheduled:
            out[code] = {"days": int(scheduled[code]), "source": "scheduler_config"}
        elif code in defaults:
            out[code] = {"days": int(defaults[code]), "source": "warehouse_default"}
        else:
            out[code] = {"days": int(manifest.get(code) or DEFAULT_WINDOW_DAYS), "source": "manifest"}
    return out


def resolve_policy(conn, warehouse_code, now):
    """计算某仓当前夜间策略（全部为确定、可复现的本地日期规则）。"""
    if isinstance(now, str):
        now = datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
    today = now.date()
    windows = effective_windows(conn, warehouse_code)
    max_window = max(int(v["days"]) for v in windows.values()) if windows else DEFAULT_WINDOW_DAYS
    buffer_days = _int_meta(conn, "settle_window_buffer_days", DEFAULT_BUFFER_DAYS, 1, 30)
    override = _meta(conn, "settle_lag_days", "")
    lag_source = "effective_windows"
    if override:
        try:
            lag_days = int(override)
        except (TypeError, ValueError):
            lag_days = 0
        if lag_days > 0:
            lag_days = min(lag_days, 180)
            lag_source = "meta_override"
        else:
            lag_days = max_window + buffer_days
            lag_source = "effective_windows"
    else:
        lag_days = max_window + buffer_days
    days = _int_meta(conn, "settle_days", DEFAULT_DAYS, 1, 90)
    quiet_minutes = _int_meta(conn, "settle_quiet_minutes", DEFAULT_QUIET_MINUTES, 0, 720)
    since_raw = _meta(conn, "settle_since", "")
    settle_since = None
    if since_raw:
        try:
            settle_since = datetime.datetime.strptime(since_raw[:10], "%Y-%m-%d").date().isoformat()
        except (TypeError, ValueError):
            settle_since = None
    eligible_before = today - datetime.timedelta(days=lag_days)
    source_start = settle_since or (today - datetime.timedelta(days=days)).isoformat()
    return {
        "warehouse": warehouse_code,
        "today": today.isoformat(),
        "windows": windows,
        "max_window_days": max_window,
        "buffer_days": buffer_days,
        "lag_days": lag_days,
        "lag_source": lag_source,
        "quiet_minutes": quiet_minutes,
        "settle_days": days,
        "settle_since": settle_since,
        "eligible_before": eligible_before.isoformat(),
        "source_start": source_start,
    }


def quiet_status(watermark, now, quiet_minutes):
    """判断来源水位是否已静默至少 quiet_minutes。返回 {ok, reason, last_change, age_minutes}。"""
    if isinstance(now, str):
        now = datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
    last, invalid, age = source_watermark.latest_change(watermark, now)
    out = {"ok": True, "reason": "quiet", "last_change": last.isoformat() if last else None,
           "age_minutes": round(age, 2) if age is not None else None,
           "invalid_timestamps": invalid}
    if invalid:
        out.update({"ok": False, "reason": "invalid_timestamp"})
        return out
    if int(quiet_minutes or 0) <= 0 or last is None:
        return out
    if age is not None and age < int(quiet_minutes):
        out.update({"ok": False, "reason": "source_not_quiet"})
    return out


def _as_datetime(now):
    if now is None:
        return datetime.datetime.now()
    if isinstance(now, datetime.datetime):
        value = now
    else:
        text = str(now).strip()
        try:
            value = datetime.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            value = source_watermark._parse_timestamp(text)
    if value.tzinfo is not None:
        value = value.astimezone().replace(tzinfo=None)
    return value


def finalize_status(conn, warehouse_code, biz_date, now=None):
    """定稿前的窗口/静默门：返回 {ok, reason, detail, last_change, age_minutes, ...}。

    只有业务日不晚于 eligible_before（即已走出最长仍生效源窗口 + buffer）且来源
    静默达到 quiet_minutes，才允许 finalized。无法解析/查询失败时由调用方按失败处理。
    """
    now = _as_datetime(now)
    policy = resolve_policy(conn, warehouse_code, now)
    day = str(biz_date or "")[:10]
    try:
        biz = datetime.datetime.strptime(day, "%Y-%m-%d").date()
        day = biz.isoformat()
    except ValueError:
        biz = None
    out = {
        "ok": False,
        "reason": "invalid_biz_date",
        "warehouse": warehouse_code,
        "biz_date": day,
        "today": policy["today"],
        "lag_days": policy["lag_days"],
        "lag_source": policy["lag_source"],
        "max_window_days": policy["max_window_days"],
        "eligible_before": policy["eligible_before"],
        "quiet_minutes": policy["quiet_minutes"],
        "last_change": None,
        "age_minutes": None,
        "invalid_timestamps": [],
    }
    if biz is not None and day > policy["eligible_before"]:
        out["reason"] = "source_window_open"
    elif biz is None:
        pass
    else:
        watermark = source_watermark.collect(conn, warehouse_code, day)
        quiet = quiet_status(watermark, now, policy["quiet_minutes"])
        out.update(quiet)
        out["ok"] = bool(quiet.get("ok"))
    out["detail"] = (
        "ok=%s reason=%s biz_date=%s today=%s lag_days=%s lag_source=%s "
        "max_window_days=%s eligible_before=%s quiet_minutes=%s last_change=%s "
        "age_minutes=%s invalid_timestamps=%s"
    ) % (
        out["ok"], out["reason"], out["biz_date"], out["today"], out["lag_days"],
        out["lag_source"], out["max_window_days"], out["eligible_before"],
        out["quiet_minutes"], out["last_change"], out["age_minutes"],
        ",".join(out["invalid_timestamps"] or []) or "none",
    )
    return out
