# -*- coding: utf-8 -*-
"""大屏播放配置：结构归一、读取、保存校验、按页隐藏组件。

配置存在 meta.screen_config 里，一个 JSON：

    {"version": 2,
     "items": [{"id": "labor", "dwell": 20, "hidden": ["pg-lb-table"],
                "period": None, "offset": 0}],
     "interval": 15, "refresh_seconds": 60,
     "show_title": true, "show_clock": true, "show_banner": true,
     "audio": {"mode": "off", "triggers": ["overdue_new", "due_soon_new"],
               "beep": {"tone": 880, "times": 2, "volume": 0.08,
                        "duration_ms": 600, "gap_ms": 220},
               "speak": {"rate": 1.0, "volume": 0.9, "routes": true, "max_chars": 80},
               "min_gap_seconds": 30, "repeat_seconds": 300}}

旧配置（`items` 是字符串数组、`sound` 是布尔）读取时自动升级成新结构，写回时一律
写新版；`version` 只是给前端看的标记，后端不按版本分支处理。
"""
import copy
import json

from backend.core import db

VERSION = 2

# 默认播放的页面：与历史默认一致，按库里已有的公共页面看板解析，缺的会被忽略。
DEFAULT_ITEMS = ("overview", "progress", "labor", "volume", "trend")

INTERVAL_RANGE = (5, 300)
DWELL_RANGE = (5, 600)
REFRESH_RANGE = (30, 600)
MAX_ITEMS = 20
MAX_HIDDEN = 50

# 每页可选的「统计周期」：只对人工作业量汇总页里按周期统计的组件生效，
# 其它页面拿不到对应数据集，会直接忽略。
PERIODS = ("week", "month", "quarter")
PERIOD_OFFSET_RANGE = (-24, 0)

AUDIO_MODES = ("off", "beep", "speak", "both")
AUDIO_TRIGGERS = ("overdue_new", "due_soon_new", "overdue_repeat", "unread_new")
DEFAULT_TRIGGERS = ("overdue_new", "due_soon_new")
BEEP_TONES = (440, 660, 880, 1040)

DEFAULT = {
    "version": VERSION,
    "items": [
        {"id": item_id, "dwell": None, "hidden": [], "period": None, "offset": 0}
        for item_id in DEFAULT_ITEMS
    ],
    "interval": 15,
    "refresh_seconds": 60,
    "show_title": True,
    "show_clock": True,
    "show_banner": True,
    "audio": {
        "mode": "off",
        "triggers": list(DEFAULT_TRIGGERS),
        "beep": {"tone": 880, "times": 2, "volume": 0.08, "duration_ms": 600, "gap_ms": 220},
        "speak": {"rate": 1.0, "volume": 0.9, "routes": True, "max_chars": 80},
        "min_gap_seconds": 30,
        "repeat_seconds": 300,
    },
}


# ---------------------------------------------------------------- 标量收敛
def _int(value, default, low, high):
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _dwell(value):
    """每页停留秒数；null / 空表示跟随全局 interval。"""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    return max(DWELL_RANGE[0], min(DWELL_RANGE[1], number))


def _period(value):
    """每页统计周期；null / 空 / 非法值返回 None（跟随看板默认，即本周）。"""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if text in PERIODS else None


def _num(value, default, low, high, digits=2):
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    number = max(low, min(high, number))
    return round(number, digits)


def _bool(value, default):
    return value if isinstance(value, bool) else default


def _hidden_list(raw):
    """只做去空/去重/限量；是否属于当前布局由保存校验负责。"""
    if not isinstance(raw, list):
        return []
    kept = []
    for item in raw:
        widget_id = str(item or "").strip()
        if widget_id and widget_id not in kept:
            kept.append(widget_id)
        if len(kept) >= MAX_HIDDEN:
            break
    return kept


def _clean_hidden(raw, allowed):
    """只保留当前布局里真实存在的组件 id；allowed 为 None 时清空（布局已不存在）。"""
    if not allowed:
        return []
    kept = []
    for widget_id in _hidden_list(raw):
        if widget_id in allowed:
            kept.append(widget_id)
    return kept


def _clean_audio(raw, legacy_sound=None):
    base = copy.deepcopy(DEFAULT["audio"])
    src = raw if isinstance(raw, dict) else {}
    mode = str(src.get("mode") or "").strip().lower()
    if mode in AUDIO_MODES:
        base["mode"] = mode
    elif legacy_sound is not None:
        # 旧配置只有 sound 布尔：true 当作“响提示音”。
        base["mode"] = "beep" if legacy_sound else "off"

    triggers = src.get("triggers")
    if isinstance(triggers, list):
        picked = [t for t in AUDIO_TRIGGERS if t in {str(x) for x in triggers}]
        base["triggers"] = picked or list(DEFAULT_TRIGGERS)

    beep = src.get("beep") if isinstance(src.get("beep"), dict) else {}
    base["beep"]["tone"] = _int(beep.get("tone"), 880, 0, 10000)
    if base["beep"]["tone"] not in BEEP_TONES:
        base["beep"]["tone"] = 880
    base["beep"]["times"] = _int(beep.get("times"), 2, 1, 5)
    base["beep"]["volume"] = _num(beep.get("volume"), 0.08, 0.0, 1.0)
    base["beep"]["duration_ms"] = _int(beep.get("duration_ms"), 600, 100, 2000)
    base["beep"]["gap_ms"] = _int(beep.get("gap_ms"), 220, 0, 2000)

    speak = src.get("speak") if isinstance(src.get("speak"), dict) else {}
    base["speak"]["rate"] = _num(speak.get("rate"), 1.0, 0.5, 2.0)
    base["speak"]["volume"] = _num(speak.get("volume"), 0.9, 0.0, 1.0)
    base["speak"]["routes"] = _bool(speak.get("routes"), True)
    base["speak"]["max_chars"] = _int(speak.get("max_chars"), 80, 20, 200)

    base["min_gap_seconds"] = _int(src.get("min_gap_seconds"), 30, 0, 600)
    base["repeat_seconds"] = _int(src.get("repeat_seconds"), 300, 0, 3600)
    return base


# ---------------------------------------------------------------- 归一 / 读取
def normalize(raw):
    """把任意历史/半成品配置归一成完整 v2 结构；不修改入参。"""
    src = raw if isinstance(raw, dict) else {}
    out = copy.deepcopy(DEFAULT)

    items = []
    seen = set()
    raw_items = src.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, dict):
                item_id = str(entry.get("id") or "").strip()
                dwell = entry.get("dwell")
                hidden = entry.get("hidden")
                period = entry.get("period")
                offset = entry.get("offset")
            else:
                item_id = str(entry or "").strip()
                dwell, hidden, period, offset = None, [], None, 0
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            items.append({
                "id": item_id,
                "dwell": _dwell(dwell),
                "hidden": _hidden_list(hidden),
                "period": _period(period),
                "offset": _int(offset, 0, *PERIOD_OFFSET_RANGE),
            })
            if len(items) >= MAX_ITEMS:
                break
    out["items"] = items or copy.deepcopy(DEFAULT["items"])

    out["interval"] = _int(src.get("interval"), 15, *INTERVAL_RANGE)
    out["refresh_seconds"] = _int(src.get("refresh_seconds"), 60, *REFRESH_RANGE)
    out["show_title"] = _bool(src.get("show_title"), True)
    out["show_clock"] = _bool(src.get("show_clock"), True)
    out["show_banner"] = _bool(src.get("show_banner"), True)

    legacy_sound = src.get("sound") if isinstance(src.get("sound"), bool) else None
    out["audio"] = _clean_audio(src.get("audio"), legacy_sound)
    return out


def meta_key(warehouse_code=None):
    """大屏配置按仓库隔离：WMWHSE1 兼容旧 meta 键 screen_config。"""
    code = str(warehouse_code or "").strip()
    if not code or code == "WMWHSE1":
        return "screen_config"
    return "screen_config:" + code


def load(conn, warehouse_code=None):
    """读 meta 里的配置并归一；没存过 / 存坏了就返回默认。"""
    raw = db.get_meta(conn, meta_key(warehouse_code), "")
    parsed = None
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
    return normalize(parsed)


# ---------------------------------------------------------------- 保存 / 过滤
def _widget_ids(layout):
    if not isinstance(layout, dict):
        return set()
    widgets = layout.get("widgets")
    if not isinstance(widgets, list):
        return set()
    return {str(w.get("id")) for w in widgets if isinstance(w, dict) and w.get("id")}


def sanitize_save(raw_body, current, layouts_by_id, known_ids=None):
    """校验一次保存请求，返回可直接落库的 v2 配置。

    - items 兼容旧字符串数组；未知页面、重复项丢弃；最多 MAX_ITEMS 项。
    - hidden 按该页当前公共布局裁剪，布局不存在的项 hidden 清空。
    - 其余字段逐个 clamp，非法值退回原值；未知字段丢弃。
    """
    body = raw_body if isinstance(raw_body, dict) else {}
    out = normalize(current)
    known = set(known_ids) if known_ids is not None else None

    if isinstance(body.get("items"), list):
        items = []
        seen = set()
        for entry in body["items"][: MAX_ITEMS * 2]:
            if isinstance(entry, dict):
                item_id = str(entry.get("id") or "").strip()
                dwell = entry.get("dwell")
                hidden = entry.get("hidden")
                period = entry.get("period")
                offset = entry.get("offset")
            else:
                item_id = str(entry or "").strip()
                dwell, hidden, period, offset = None, None, None, 0
            if not item_id or item_id in seen:
                continue
            if known is not None and item_id not in known:
                continue
            seen.add(item_id)
            allowed = _widget_ids(layouts_by_id.get(item_id)) if layouts_by_id else None
            items.append({
                "id": item_id,
                "dwell": _dwell(dwell),
                "hidden": _clean_hidden(hidden, allowed),
                "period": _period(period),
                "offset": _int(offset, 0, *PERIOD_OFFSET_RANGE),
            })
            if len(items) >= MAX_ITEMS:
                break
        if items:
            out["items"] = items

    if body.get("interval") is not None:
        out["interval"] = _int(body.get("interval"), out["interval"], *INTERVAL_RANGE)
    if body.get("refresh_seconds") is not None:
        out["refresh_seconds"] = _int(
            body.get("refresh_seconds"), out["refresh_seconds"], *REFRESH_RANGE
        )
    for key in ("show_title", "show_clock", "show_banner"):
        if key in body:
            out[key] = _bool(body.get(key), out[key])

    if isinstance(body.get("audio"), dict):
        merged = copy.deepcopy(out["audio"])
        raw_audio = body["audio"]
        for key in ("mode", "triggers", "beep", "speak",
                    "min_gap_seconds", "repeat_seconds"):
            if key not in raw_audio:
                continue
            if isinstance(raw_audio[key], dict):
                merged[key] = {**merged.get(key, {}), **raw_audio[key]}
            else:
                merged[key] = raw_audio[key]
        legacy = body.get("sound") if isinstance(body.get("sound"), bool) else None
        out["audio"] = _clean_audio(merged, legacy)
    elif isinstance(body.get("sound"), bool):
        out["audio"] = _clean_audio(out["audio"], body["sound"])

    return normalize(out)


def filter_layout(layout, hidden):
    """按 hidden 去掉组件，返回新对象；没有隐藏项时原样返回（不复制）。"""
    src = layout if isinstance(layout, dict) else {}
    blocked = {str(x) for x in (hidden or ())}
    widgets = src.get("widgets")
    if not blocked or not isinstance(widgets, list):
        return src
    kept = [
        w for w in widgets
        if not (isinstance(w, dict) and str(w.get("id")) in blocked)
    ]
    return {**src, "widgets": kept}
