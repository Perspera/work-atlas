# -*- coding: utf-8 -*-
"""看板组件取数引擎。

前端只提交「数据集 + 维度 + 指标 + 筛选」的声明式 spec，后端用白名单映射成 SQL，
所有用户输入都走参数化，绝不拼接任意列名或表达式。
"""
import json
import threading
import time

from backend.domain import alerts
from backend.domain import battery
from backend.core import db
from backend.core import l2cache
from backend.domain import rules

# ---------------------------------------------------------------- 结果缓存
# 键只用业务参数，不再带全局数据版本：后台 DM/快照增量落账会频繁推进版本，
# 若版本进键，一次落账就会让整屏所有组件同时失效并重算，多客户端叠加会雪崩。
# 缓存按“仓库范围指纹”（scope）共享：数据范围由请求连接的 TEMP VIEW 约束，同范围
# 的多个账号（或总部选同一仓、分公司看同一仓）看到的结果一致，不再按 user_id 各算一遍。
# 未提供 scope 的调用仍按 user_id 隔离；archive 模式不传 scope，保持逐账号隔离。
# 前端仍通过 SSE/meta 收到变更信号；缓存 90 秒内直接命中，过期后先返回旧值并后台
# 单飞刷新，最长 600 秒兜底，避免每次轮询都重新压库。
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 180.0
#: 过期后仍可先返回旧值、同时在后台单飞重算的最长时间。
#: 这样浏览器刷新拿到的是“立即可用的上一版”，不会卡在整屏 40 个组件的重算上；
#: 超过该时间才同步重算，避免长期不用的键无限期返回旧数据。
_CACHE_STALE_MAX = 900.0
#: 键里带范围指纹 / context（周期等），多仓多屏的变体会远多于 512；
#: 上限太小会互相淘汰，导致每次刷新都重新冷算。2048 足以容纳多仓多屏的变体。
_CACHE_MAX = 2048
_BG_ERR_LAST_LOG = [0.0]


def _cache_key(kind, biz_date, user_id, spec, with_amount, archive, version, context=None, scope=None):
    # version 参数保留以兼容调用方，但故意不进键：缓存按 TTL 过期，不随全局版本整体失效。
    # scope 有值时替代 user_id 作为隔离维度；scope=None 保持旧的逐账号隔离行为。
    return json.dumps(
        [kind, biz_date, scope if scope is not None else user_id,
         bool(with_amount), bool(archive), spec, context or {}],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )


def _cache_get(key):
    now = time.time()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if not item:
            return None
        ts, value = item
        if now - ts > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        _CACHE[key] = (ts, value)
        return dict(value)


def _cache_put(key, value):
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX and key not in _CACHE:
            oldest = min(_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _CACHE.pop(oldest, None)
        _CACHE[key] = (time.time(), value)


# 同一 cache key 只让一个线程真正计算，其余并发请求等待并复用结果；
# 避免数据版本变化后多个标签页/轮询同时重算同一屏（缓存雪崩）。
_INFLIGHT = {}
_INFLIGHT_WAIT = 120.0
# 进程内组件重取数并发上限，避免多个不同屏幕同时打满 CPU 与数据库。
_COMPUTE_GATE = threading.BoundedSemaphore(4)


#: L1 条目对应的数据版本（与 _CACHE 平行维护，保持 _CACHE 二元组结构兼容测试）。
_CACHE_VERSIONS = {}


def _store_cache_at(key, ts, value, persist=True, version=None):
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX and key not in _CACHE:
            oldest = min(_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _CACHE.pop(oldest, None)
            _CACHE_VERSIONS.pop(oldest, None)
        _CACHE[key] = (float(ts), value)
        _CACHE_VERSIONS[key] = str(version) if version is not None else None
    if persist:
        # 同步写 L2 持久化缓存：跨 Worker 共享、服务重启后仍能命中热结果。
        l2cache.put(key, value, _CACHE_STALE_MAX, version or "")


def _store_cache(key, value):
    _store_cache_at(key, time.time(), value)


def _data_version_of(conn):
    try:
        return str(db.get_version(conn)) if conn is not None else None
    except Exception:  # noqa: BLE001
        return None


def _db_file_of(conn):
    """返回当前 SQLite 连接对应的磁盘路径；内存库返回空串。"""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            if row["name"] == "main":
                return str(row["file"] or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _run_in_bg_conn(db_file, scope, user_id, fn):
    """在后台刷新线程内打开独立连接并按 scope 恢复分仓 TEMP VIEW。"""
    import sqlite3
    from backend.core import warehouses

    bg_conn = sqlite3.connect(db_file, timeout=10, isolation_level=None)
    bg_conn.row_factory = sqlite3.Row
    bg_conn.execute("PRAGMA busy_timeout=10000")
    bg_conn.execute("PRAGMA temp_store=MEMORY")
    try:
        if scope == "all":
            warehouses.clear_session_scope(bg_conn, warehouses.READ_SCOPE_TABLES)
        elif isinstance(scope, str) and scope.startswith("codes:"):
            codes = [c for c in scope[6:].split(",") if c]
            warehouses.install_codes_scope(bg_conn, codes, tables=warehouses.READ_SCOPE_TABLES)
        elif user_id is not None:
            try:
                u = bg_conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
                if u is not None:
                    warehouses.install_session_scope(bg_conn, dict(u), tables=warehouses.READ_SCOPE_TABLES)
            except Exception:  # noqa: BLE001
                pass
        return fn(bg_conn)
    finally:
        try:
            warehouses.clear_session_scope(bg_conn, warehouses.READ_SCOPE_TABLES)
        except Exception:  # noqa: BLE001
            pass
        try:
            bg_conn.close()
        except Exception:  # noqa: BLE001
            pass


def _log_bg_error(exc):
    now = time.time()
    if now - _BG_ERR_LAST_LOG[0] < 60.0:
        return
    _BG_ERR_LAST_LOG[0] = now
    try:
        from api.runtime import log_line
        log_line("widget 后台 SWR 刷新失败（已保留旧值）：%s: %s" % (type(exc).__name__, exc))
    except Exception:  # noqa: BLE001
        pass


def _background_refresh(key, compute, event, persist=True, version=None):
    acquired = False
    try:
        # 后台刷新只利用空闲算力：拿不到闸门就放弃本次刷新，保留旧值。
        # 绝不排队占住闸门，否则 TTL 集中到期时几十个后台线程会把前台冷键请求饿死。
        acquired = _COMPUTE_GATE.acquire(False)
        if not acquired:
            return
        value = compute()
        _store_cache_at(key, time.time(), value, persist=persist, version=version)
    except Exception as exc:  # noqa: BLE001 - 后台刷新失败保留旧值并限频记日志
        _log_bg_error(exc)
    finally:
        if acquired:
            _COMPUTE_GATE.release()
        with _CACHE_LOCK:
            _INFLIGHT.pop(key, None)
        event.set()


def _spawn_bg_refresh(key, bg_compute, persist=True, version=None):
    with _CACHE_LOCK:
        if key in _INFLIGHT:
            return
        event = threading.Event()
        _INFLIGHT[key] = event
    worker = threading.Thread(
        target=_background_refresh,
        args=(key, bg_compute, event, persist, version),
        name="widget-refresh",
        daemon=True,
    )
    worker.start()


def _cache_compute(key, compute, bg_compute=None, use_l2=False, version=None):
    reader = getattr(db, "SERVER_ROLE", "primary") == "reader"
    version_text = str(version) if version is not None else None
    for _ in range(2):
        now = time.time()
        with _CACHE_LOCK:
            item = _CACHE.get(key)
            if item is not None:
                # 只读副进程：L1 命中前按全局 data_version 校验新鲜度（主进程写入即失效）
                if reader and version_text is not None:
                    cached_ver = _CACHE_VERSIONS.get(key)
                    if cached_ver is not None and cached_ver != version_text:
                        _CACHE.pop(key, None)
                        _CACHE_VERSIONS.pop(key, None)
                        item = None
            if item is not None:
                age = now - item[0]
                if age <= _CACHE_TTL:
                    return dict(item[1])
                if age <= _CACHE_STALE_MAX and bg_compute is not None:
                    # stale-while-revalidate：命中过期但未超上限的旧值先返回；
                    # 后台线程必须使用独立的 bg_compute（独立 SQLite 连接与分仓视图）。
                    if key not in _INFLIGHT:
                        event = threading.Event()
                        _INFLIGHT[key] = event
                        worker = threading.Thread(
                            target=_background_refresh,
                            args=(key, bg_compute, event, use_l2, version_text),
                            name="widget-refresh",
                            daemon=True,
                        )
                        worker.start()
                    return dict(item[1])
                _CACHE.pop(key, None)
                _CACHE_VERSIONS.pop(key, None)
        if use_l2:
            # L1 未命中时查 L2 持久化缓存（多 Worker 共享 + 重启不冷启动）。
            hit = l2cache.get(key)
            if hit is not None:
                created_at, value, l2_version = hit
                # 版本不一致说明主进程已写入新数据：忽略旧汇总，重新计算。
                if version_text is not None and l2_version and l2_version != version_text:
                    hit = None
                else:
                    age = time.time() - created_at
                    if age <= _CACHE_TTL:
                        _store_cache_at(key, created_at, value, persist=False, version=version_text)
                        return dict(value)
                    if age <= _CACHE_STALE_MAX and bg_compute is not None:
                        _store_cache_at(key, created_at, value, persist=False, version=version_text)
                        _spawn_bg_refresh(key, bg_compute, persist=use_l2, version=version_text)
                        return dict(value)
        with _CACHE_LOCK:
            event = _INFLIGHT.get(key)
            if event is None:
                event = threading.Event()
                _INFLIGHT[key] = event
                leader = True
            else:
                leader = False
        if not leader:
            event.wait(_INFLIGHT_WAIT)
            with _CACHE_LOCK:
                item = _CACHE.get(key)
                if item is not None and time.time() - item[0] <= _CACHE_TTL:
                    return dict(item[1])
            continue
        try:
            with _COMPUTE_GATE:
                value = compute()
            _store_cache_at(key, time.time(), value, persist=use_l2, version=version_text)
            return dict(value)
        finally:
            with _CACHE_LOCK:
                _INFLIGHT.pop(key, None)
            event.set()
    with _COMPUTE_GATE:
        return compute()


def _zone_names(conn):
    return rules.zone_name_map(conn)


def _zone_value(value, mapping):
    return rules.zone_display(value, mapping)

# ---------------------------------------------------------------- 数据集
DATASETS = {
    "orders": {
        "title": "订单组（已登记波次，按组汇总）",
        "dims": ["route", "zone", "region", "doc_type", "dealer", "wave",
                 "carrier_tms", "tms_status", "status", "erp_status"],
    },
    "lines": {
        "title": "发运明细（已登记波次，按行）",
        "dims": ["route", "zone", "region", "doc_type", "dealer", "wave",
                 "carrier_tms", "tms_status", "status", "hour", "date",
                 "pick_person", "check_person", "warehouse", "freight_free", "erp_status"],
    },
    "waves": {
        "title": "波次",
        "dims": ["wave", "route", "carrier_tms", "tms_status", "status"],
    },
    "trend": {"title": "每日趋势", "dims": ["date"]},
    "coverage": {
        "title": "今日订单量 / 登记覆盖",
        "dims": ["route", "zone", "region", "doc_type"],
    },
    "labor": {"title": "人工作业量（按人）", "dims": ["person"]},
    "labor_hour": {"title": "人工作业量（按小时）", "dims": ["hour"]},
    "labor_summary": {"title": "人工作业量（周/月/季度组汇总）", "dims": []},
    "labor_summary_period": {"title": "人工作业量（本周/本月/本季度）", "dims": ["period"]},
    "labor_summary_daily": {"title": "人工作业量（汇总每日）", "dims": ["date"]},
    "labor_summary_person": {"title": "人工作业量（汇总按人）", "dims": ["person"]},
    "erp_detail": {"title": "ERP回传明细（按订单组）", "dims": []},
    "battery": {"title": "动力电池登记（当天已登记）", "dims": []},
    "alerts": {"title": "预警清单", "dims": []},
    "overdue": {"title": "超期未复核订单组", "dims": []},
    "metrics_escape_modes": {
        "title": "未拦截·按满足方式",
        "dims": ["mode"],
        "metrics": ["miss_rows", "miss_sku"], "filters": [],
    },
    "metrics_escape_buckets": {
        "title": "未拦截·SKU行数分档",
        "dims": ["bucket"],
        "metrics": ["miss_sku", "miss_rows"], "filters": [],
    },
    "metrics_escape_top": {
        "title": "未拦截·Top SKU",
        "dims": ["part_code"],
        "metrics": ["miss_rows"], "filters": [],
    },
    "metrics_nonnew_daily": {
        "title": "非新品拦截率（按提交日期）",
        "dims": ["date"],
        "metrics": ["nonnew_rate"], "filters": [],
    },
    "metrics_new_daily": {
        "title": "新品拦截率（按提交日期）",
        "dims": ["date"],
        "metrics": ["new_rate"], "filters": [],
    },
    "metrics_bo_daily": {
        "title": "BO 订单七天满足率（按提交日期）",
        "dims": ["date"],
        "metrics": ["bo_rate"], "filters": [],
    },
}

# ---------------------------------------------------------------- 指标
METRIC_META = {
    "miss_rows": {"label": "未拦截行", "unit": "行", "kind": "int"},
    "miss_sku": {"label": "涉及 SKU", "unit": "个", "kind": "int"},
    "nonnew_rate": {"label": "非新品拦截率", "unit": "", "kind": "rate"},
    "new_rate": {"label": "新品拦截率", "unit": "", "kind": "rate"},
    "bo_rate": {"label": "BO 订单七天满足率", "unit": "", "kind": "rate"},
    # 数量
    "rows": {"label": "行数", "unit": "行", "kind": "int"},
    "amount": {"label": "金额", "unit": "万元", "kind": "money"},
    "qty": {"label": "数量", "unit": "", "kind": "num"},
    # 进度
    "picked": {"label": "已拣行数", "unit": "行", "kind": "int"},
    "checked": {"label": "已复核行数", "unit": "行", "kind": "int"},
    "out": {"label": "已出库行数", "unit": "行", "kind": "int"},
    "unchecked": {"label": "未复核行数", "unit": "行", "kind": "int"},
    "unpicked": {"label": "未拣货行数", "unit": "行", "kind": "int"},
    "pending": {"label": "未出库行数", "unit": "行", "kind": "int"},
    "checked_rate": {"label": "复核完成率", "unit": "", "kind": "pct"},
    "picked_rate": {"label": "拣货完成率", "unit": "", "kind": "pct"},
    "out_rate": {"label": "出库完成率", "unit": "", "kind": "pct"},
    "tms_rate": {"label": "运输单释放率", "unit": "", "kind": "pct"},
    # 时效（小时）
    "pick_lag_avg": {"label": "波次→拣货 平均(h)", "unit": "h", "kind": "hours"},
    "check_lag_avg": {"label": "拣货→复核 平均(h)", "unit": "h", "kind": "hours"},
    "out_lag_avg": {"label": "复核→出库 平均(h)", "unit": "h", "kind": "hours"},
    "cycle_avg": {"label": "全链路 平均(h)", "unit": "h", "kind": "hours"},
    "cycle_max": {"label": "全链路 最长(h)", "unit": "h", "kind": "hours"},
    # 覆盖
    "registered_lines": {"label": "已组波行数", "unit": "行", "kind": "int"},
    "registered_amount": {"label": "已组波金额", "unit": "万元", "kind": "money"},
    "unregistered_lines": {"label": "待组波行数", "unit": "行", "kind": "int"},
    "unregistered_amount": {"label": "待组波金额", "unit": "万元", "kind": "money"},
    "coverage_rate": {"label": "登记覆盖率", "unit": "", "kind": "pct"},
    # ERP 回传
    "erp_failed_lines": {"label": "回传失败行数", "unit": "行", "kind": "int"},
    "erp_failed_amount": {"label": "回传失败金额", "unit": "万元", "kind": "money"},
    "erp_missing_lines": {"label": "未回传行数", "unit": "行", "kind": "int"},
    "erp_missing_amount": {"label": "未回传金额", "unit": "万元", "kind": "money"},
    # 人员（拣货 / 复核分开）
    "workers": {"label": "作业人数", "unit": "人", "kind": "int"},
    "labor_hours": {"label": "工时", "unit": "h", "kind": "hours"},
    "labor_rate": {"label": "人效(行/小时)", "unit": "行/小时", "kind": "num"},
    "days": {"label": "出勤天数", "unit": "天", "kind": "int"},
    "hours": {"label": "有效工时", "unit": "h", "kind": "hours"},
    "rate": {"label": "人效", "unit": "行/小时", "kind": "num"},
    "pick_people": {"label": "拣货人数", "unit": "人", "kind": "int"},
    "check_people": {"label": "复核人数", "unit": "人", "kind": "int"},
    "pick_rows": {"label": "拣货行数", "unit": "行", "kind": "int"},
    "check_rows": {"label": "复核行数", "unit": "行", "kind": "int"},
    "pick_hours": {"label": "拣货有效小时", "unit": "h", "kind": "hours"},
    "check_hours": {"label": "复核有效小时", "unit": "h", "kind": "hours"},
    "pick_rate": {"label": "拣货人效(行/小时)", "unit": "行/小时", "kind": "num"},
    "check_rate": {"label": "复核人效(行/小时)", "unit": "行/小时", "kind": "num"},
    "pick_amount": {"label": "拣货金额", "unit": "万元", "kind": "money"},
    "check_amount": {"label": "复核金额", "unit": "万元", "kind": "money"},
    "group_pick_rows": {"label": "拣货组作业量(行)", "unit": "行", "kind": "int"},
    "group_check_rows": {"label": "复核组作业量(行)", "unit": "行", "kind": "int"},
    "group_receive_rows": {"label": "收货组作业量(行)", "unit": "行", "kind": "int"},
    "group_flexible_rows": {"label": "机动组作业量(行)", "unit": "行", "kind": "int"},
    # 收货 / 上架（按作业类型各自记）
    "receive_people": {"label": "收货人数", "unit": "人", "kind": "int"},
    "putaway_people": {"label": "上架人数", "unit": "人", "kind": "int"},
    "receive_rows": {"label": "收货行数", "unit": "行", "kind": "int"},
    "putaway_rows": {"label": "上架行数", "unit": "行", "kind": "int"},
    "receive_hours": {"label": "收货有效小时", "unit": "h", "kind": "hours"},
    "putaway_hours": {"label": "上架有效小时", "unit": "h", "kind": "hours"},
    "receive_rate": {"label": "收货人效(行/小时)", "unit": "行/小时", "kind": "num"},
    "putaway_rate": {"label": "上架人效(行/小时)", "unit": "行/小时", "kind": "num"},
    "receive_amount": {"label": "收货金额", "unit": "万元", "kind": "money"},
    "putaway_amount": {"label": "上架金额", "unit": "万元", "kind": "money"},
    "pick_check_amount": {"label": "拣货+复核金额", "unit": "万元", "kind": "money"},
    # 周 / 月 / 季度汇总（组级）
    "pick_group_people": {"label": "拣货组人数", "unit": "人", "kind": "int"},
    "pick_group_days": {"label": "拣货组作业天数", "unit": "天", "kind": "int"},
    "pick_group_rows": {"label": "拣货组作业行数", "unit": "行", "kind": "int"},
    "pick_group_pick_rows": {"label": "拣货组拣货行", "unit": "行", "kind": "int"},
    "pick_group_check_rows": {"label": "拣货组复核行", "unit": "行", "kind": "int"},
    "pick_group_hours": {"label": "拣货组有效工时", "unit": "h", "kind": "hours"},
    "pick_group_rate": {"label": "拣货组人效", "unit": "行/小时", "kind": "num"},
    "pick_group_amount": {"label": "拣货组金额", "unit": "万元", "kind": "money"},
    "check_group_people": {"label": "复核组人数", "unit": "人", "kind": "int"},
    "check_group_days": {"label": "复核组作业天数", "unit": "天", "kind": "int"},
    "check_group_rows": {"label": "复核组作业行数", "unit": "行", "kind": "int"},
    "check_group_pick_rows": {"label": "复核组拣货行", "unit": "行", "kind": "int"},
    "check_group_check_rows": {"label": "复核组复核行", "unit": "行", "kind": "int"},
    "check_group_hours": {"label": "复核组有效工时", "unit": "h", "kind": "hours"},
    "check_group_rate": {"label": "复核组人效", "unit": "行/小时", "kind": "num"},
    "check_group_amount": {"label": "复核组金额", "unit": "万元", "kind": "money"},
    "receive_group_people": {"label": "收货组人数", "unit": "人", "kind": "int"},
    "receive_group_days": {"label": "收货组作业天数", "unit": "天", "kind": "int"},
    "receive_group_rows": {"label": "收货组作业行数", "unit": "行", "kind": "int"},
    "receive_group_hours": {"label": "收货组有效工时", "unit": "h", "kind": "hours"},
    "receive_group_rate": {"label": "收货组人效", "unit": "行/小时", "kind": "num"},
    "receive_group_amount": {"label": "收货组金额", "unit": "万元", "kind": "money"},
    "flexible_group_people": {"label": "机动组人数", "unit": "人", "kind": "int"},
    "flexible_group_days": {"label": "机动组作业天数", "unit": "天", "kind": "int"},
    "flexible_group_rows": {"label": "机动组作业行数", "unit": "行", "kind": "int"},
    "flexible_group_hours": {"label": "机动组有效工时", "unit": "h", "kind": "hours"},
    "flexible_group_rate": {"label": "机动组人效", "unit": "行/小时", "kind": "num"},
    "flexible_group_amount": {"label": "机动组金额", "unit": "万元", "kind": "money"},
    # 趋势
    "ship_rate": {"label": "发运完成率", "unit": "", "kind": "pct"},
}

ORDER_METRICS = [
    "rows", "amount", "qty", "picked", "checked", "out", "unchecked",
    "unpicked", "pending", "checked_rate", "picked_rate", "out_rate", "tms_rate",
    "pick_lag_avg", "check_lag_avg", "out_lag_avg", "cycle_avg", "cycle_max",
]
LINE_METRICS = [
    "rows", "amount", "qty", "picked", "checked", "out", "unchecked",
    "unpicked", "pending", "checked_rate", "picked_rate", "out_rate", "tms_rate",
    "erp_failed_lines", "erp_failed_amount", "erp_missing_lines", "erp_missing_amount",
]
WAVE_METRICS = ["rows", "out", "out_rate", "checked", "picked", "amount", "tms_rate"]
TREND_METRICS = ["rows", "amount", "out_rate", "ship_rate"]
COVERAGE_METRICS = [
    "rows", "amount", "registered_lines", "registered_amount",
    "unregistered_lines", "unregistered_amount", "coverage_rate",
]
LABOR_METRICS = [
    "pick_people", "check_people", "receive_people", "putaway_people",
    "pick_rows", "check_rows", "receive_rows", "putaway_rows",
    "pick_hours", "check_hours", "receive_hours", "putaway_hours",
    "pick_rate", "check_rate", "receive_rate", "putaway_rate", "rows",
    "pick_amount", "check_amount", "receive_amount", "putaway_amount",
    "pick_check_amount", "amount",
]
LABOR_HOUR_METRICS = [
    "pick_rows", "check_rows", "receive_rows", "putaway_rows",
    "pick_people", "check_people", "receive_people", "putaway_people",
    "group_pick_rows", "group_check_rows", "group_receive_rows", "group_flexible_rows",
]
LABOR_SUMMARY_METRICS = [
    # 作业类型合计（跨组）
    "rows", "hours", "pick_rows", "check_rows", "receive_rows", "putaway_rows",
    "pick_amount", "check_amount", "receive_amount", "putaway_amount",
    "pick_check_amount", "amount",
    # 分组
    "pick_group_people", "pick_group_days", "pick_group_rows",
    "pick_group_pick_rows", "pick_group_check_rows",
    "pick_group_hours", "pick_group_rate", "pick_group_amount",
    "check_group_people", "check_group_days", "check_group_rows",
    "check_group_pick_rows", "check_group_check_rows",
    "check_group_hours", "check_group_rate", "check_group_amount",
    "receive_group_people", "receive_group_days", "receive_group_rows",
    "receive_group_hours", "receive_group_rate", "receive_group_amount",
    "flexible_group_people", "flexible_group_days", "flexible_group_rows",
    "flexible_group_hours", "flexible_group_rate", "flexible_group_amount",
]
LABOR_SUMMARY_VALUE_METRICS = [
    "pick_rows", "check_rows", "receive_rows", "putaway_rows",
    "pick_amount", "check_amount", "receive_amount", "putaway_amount",
    "pick_check_amount", "amount", "hours",
]
LABOR_SUMMARY_DAILY_METRICS = [
    "pick_group_rows", "check_group_rows", "receive_group_rows", "flexible_group_rows",
    "pick_group_amount", "check_group_amount",
    "receive_group_amount", "flexible_group_amount",
    "pick_group_pick_rows", "pick_group_check_rows",
    "check_group_pick_rows", "check_group_check_rows",
]
LABOR_SUMMARY_PERSON_METRICS = [
    "pick_rows", "pick_hours", "pick_rate", "pick_amount",
    "check_rows", "check_hours", "check_rate", "check_amount",
    "receive_rows", "receive_hours", "receive_rate", "receive_amount",
    "putaway_rows", "putaway_hours", "putaway_rate", "putaway_amount",
    "days", "rows", "hours", "rate", "amount",
]

DATASET_METRICS = {
    "orders": ORDER_METRICS,
    "lines": LINE_METRICS,
    "waves": WAVE_METRICS,
    "trend": TREND_METRICS,
    "coverage": COVERAGE_METRICS,
    "labor": LABOR_METRICS,
    "labor_hour": LABOR_HOUR_METRICS,
    "labor_summary": LABOR_SUMMARY_METRICS,
    "labor_summary_period": LABOR_SUMMARY_VALUE_METRICS,
    "labor_summary_daily": LABOR_SUMMARY_DAILY_METRICS,
    "labor_summary_person": LABOR_SUMMARY_PERSON_METRICS,
    "metrics_escape_modes": ["miss_rows", "miss_sku"],
    "metrics_escape_buckets": ["miss_sku", "miss_rows"],
    "metrics_escape_top": ["miss_rows"],
    "metrics_nonnew_daily": ["nonnew_rate"],
    "metrics_new_daily": ["new_rate"],
    "metrics_bo_daily": ["bo_rate"],
    "erp_detail": ["rows"],
    "battery": ["rows", "qty", "amount", "picked", "checked"],
    "alerts": ["rows"],
    "overdue": ["rows"],
}

# ---------------------------------------------------------------- 维度映射（白名单）
GROUP_DIM = {
    "route": "COALESCE(route,'未映射')",
    "zone": "COALESCE(zone,'未映射')",
    "region": "COALESCE(region,'未映射')",
    "doc_type": "COALESCE(doc_type,'未映射')",
    "dealer": "COALESCE(dealer_short,'未映射')",
    "wave": "wave_no",
    "carrier_tms": "COALESCE(tms_carrier,'无运输单')",
    "tms_status": "COALESCE(tms_status,'无运输单')",
    "status": "COALESCE(status,'未知')",
    "erp_status": "CASE COALESCE(erp_rank,0) WHEN 3 THEN '回传ERP失败' WHEN 2 THEN '未回传ERP' "
                  "WHEN 1 THEN '回传ERP成功' ELSE '未记录' END",
}

LINE_DIM = {
    "route": "COALESCE(route,'未映射')",
    "zone": "COALESCE(zone,'未映射')",
    "region": "COALESCE(region,'未映射')",
    "doc_type": "COALESCE(doc_type,'未映射')",
    "dealer": "COALESCE(dealer_short,'未映射')",
    "wave": "wave_no",
    "carrier_tms": "COALESCE(tms_carrier,'无运输单')",
    "tms_status": "COALESCE(tms_status,'无运输单')",
    "status": "COALESCE(status,'未知')",
    "hour": "COALESCE(substr(out_time,12,2),substr(pick_time,12,2),'未作业')",
    "date": "order_date",
    "pick_person": "COALESCE(pick_person,'未记录')",
    "check_person": "COALESCE(check_person,'未记录')",
    "warehouse": "COALESCE(warehouse,'未记录')",
    "freight_free": "COALESCE(freight_free,'未记录')",
    "erp_status": "COALESCE(erp_status,'未记录')",
}

COVERAGE_DIM = {
    "route": "COALESCE(route,'未映射')",
    "zone": "COALESCE(zone,'未映射')",
    "region": "COALESCE(region,'未映射')",
    "doc_type": "COALESCE(doc_type,'未映射')",
}

# ---------------------------------------------------------------- 配置向导元数据
# 只服务前端配置界面，不影响取数；supports 用于过滤当前组件类型可用的数据集。
DATASET_UI = {
    "orders": {
        "group": "订单与波次", "desc": "已登记波次的订单组，按组汇总；适合看线路、库区、区域的单量分布",
        "supports": ["kpi", "bar", "line", "pie", "table", "progress", "detail"],
        "default_dimension": "route", "default_metrics": ["rows"],
        "filters": ["route", "zone", "region", "doc_type"],
    },
    "lines": {
        "group": "订单与波次", "desc": "已登记波次的发运行明细；适合看进度、ERP 回传、人员与小时分布",
        "supports": ["kpi", "bar", "line", "pie", "table", "progress", "detail"],
        "default_dimension": "route", "default_metrics": ["rows"],
        "filters": ["route", "zone", "region", "doc_type"],
    },
    "waves": {
        "group": "订单与波次", "desc": "按波次汇总的行数与作业进度",
        "supports": ["kpi", "bar", "line", "table", "progress"],
        "default_dimension": "wave", "default_metrics": ["rows"],
        "filters": ["route", "zone", "region"],
    },
    "trend": {
        "group": "趋势", "desc": "按业务日期汇总的历史趋势",
        "supports": ["line", "bar"],
        "default_dimension": "date", "default_metrics": ["rows"],
        "filters": [],
    },
    "coverage": {
        "group": "订单与波次", "desc": "今日订单量、已登记/待组波的行数与金额，以及登记覆盖率（系统订单不含缓发出库单）",
        "supports": ["kpi", "bar", "line", "pie", "table"],
        "default_dimension": "route", "default_metrics": ["coverage_rate"],
        "filters": ["route", "zone", "region", "doc_type"],
    },
    "labor": {
        "group": "作业与人效", "desc": "按作业人员汇总的拣货/复核/收货/上架人数、行数、有效工时与人效",
        "supports": ["kpi", "bar", "line", "table", "detail"],
        "default_dimension": "person", "default_metrics": ["pick_rate"],
        "filters": [{"key": "group", "label": "人员分组", "type": "radio",
                     "options": [{"value": "all", "label": "全部"},
                                 {"value": "pick", "label": "拣货组"},
                                 {"value": "check", "label": "复核组"},
                                 {"value": "receive", "label": "收货组"},
                                 {"value": "flexible", "label": "机动组"}],
                     "default": "all"}],
    },
    "labor_hour": {
        "group": "作业与人效", "desc": "按小时汇总的拣货/复核作业量；适合曲线看作业节奏",
        "supports": ["line", "bar"],
        "default_dimension": "hour", "default_metrics": ["pick_rows"],
        "filters": [],
    },
    "labor_summary": {
        "group": "作业与人效", "desc": "周/月/季度名单内两组的行数、人数、工时、人效与金额（KPI）",
        "supports": ["kpi"],
        "default_dimension": "", "default_metrics": ["pick_group_rows"],
        "filters": [],
    },
    "labor_summary_period": {
        "group": "作业与人效", "desc": "本周 / 本月 / 本季度的两组行数与金额对比",
        "supports": ["bar", "line", "table", "pie"],
        "default_dimension": "period", "default_metrics": ["pick_rows", "check_rows"],
        "filters": [],
    },
    "labor_summary_daily": {
        "group": "作业与人效", "desc": "汇总周期内两组的每日工作量趋势",
        "supports": ["line", "bar", "table"],
        "default_dimension": "date", "default_metrics": ["pick_group_rows", "check_group_rows"],
        "filters": [],
    },
    "labor_summary_person": {
        "group": "作业与人效", "desc": "汇总周期内名单人员的拣货/复核/收货/上架行、工时、人效与金额",
        "supports": ["bar", "table", "detail"],
        "default_dimension": "person", "default_metrics": ["pick_rows", "check_rows"],
        "filters": [{"key": "group", "label": "人员分组", "type": "radio",
                     "options": [{"value": "all", "label": "全部"},
                                 {"value": "pick", "label": "拣货组"},
                                 {"value": "check", "label": "复核组"},
                                 {"value": "receive", "label": "收货组"},
                                 {"value": "flexible", "label": "机动组"}],
                     "default": "all"}],
    },
    "erp_detail": {
        "group": "ERP 回传", "desc": "按订单组列出回传失败或未回传的明细；只能做表格",
        "supports": ["table", "detail"],
        "default_dimension": "", "default_metrics": ["rows"],
        "filters": [
            {"key": "erp_status", "label": "明细类型", "type": "radio",
             "options": [{"value": "failed", "label": "回传失败"}, {"value": "missing", "label": "未回传"}],
             "default": "failed"},
        ],
    },
    "overdue": {
        "group": "今日总览", "desc": "超过预警中心线路截止时间、复核未完成的订单组，表格可配置",
        "supports": ["table"],
        "default_dimension": "", "default_metrics": ["rows"],
        "filters": [],
    },
    "battery": {
        "group": "今日总览", "desc": "当天已登记的动力电池订单组明细；固定列、汇总行、未完成标红",
        "supports": ["table"],
        "default_dimension": "", "default_metrics": ["rows"],
        "filters": [],
    },
    "alerts": {
        "group": "预警", "desc": "当前超时未出库的订单组清单",
        "supports": ["alert"],
        "default_dimension": "", "default_metrics": ["rows"],
        "filters": [],
    },
    "metrics_escape_modes": {
        "group": "本地拦截分析", "desc": "未拦截行按满足方式分布",
        "supports": ["bar", "pie", "table"],
        "default_dimension": "mode", "default_metrics": ["miss_rows"], "filters": [],
    },
    "metrics_escape_buckets": {
        "group": "本地拦截分析", "desc": "未拦截 SKU 按行数分档，可用 cards 卡片、柱状图或表格",
        "supports": ["bar", "line", "table", "cards"],
        "default_dimension": "bucket", "default_metrics": ["miss_sku", "miss_rows"], "filters": [],
    },
    "metrics_escape_top": {
        "group": "本地拦截分析", "desc": "未拦截行数最多的零件编码（Top 12）",
        "supports": ["bar", "table"],
        "default_dimension": "part_code", "default_metrics": ["miss_rows"], "filters": [],
    },
    "metrics_nonnew_daily": {
        "group": "本地拦截分析", "desc": "非新品累计拦截率趋势（目标 96.5%）",
        "supports": ["line", "bar", "table"],
        "default_dimension": "date", "default_metrics": ["nonnew_rate"], "filters": [],
    },
    "metrics_new_daily": {
        "group": "本地拦截分析", "desc": "新品拦截率趋势（目标 90%，日样本小）",
        "supports": ["line", "bar", "table"],
        "default_dimension": "date", "default_metrics": ["new_rate"], "filters": [],
    },
    "metrics_bo_daily": {
        "group": "本地拦截分析", "desc": "BO 订单七天满足率趋势（目标 70%，按提交日统计全部订单）",
        "supports": ["line", "bar", "table"],
        "default_dimension": "date", "default_metrics": ["bo_rate"], "filters": [],
    },
}

# 模板库：每个模板都是完整、可用的 spec，供“添加组件”直接使用。
PRESETS = [
    {"key": "kpi-orders-lines", "group": "今日总览", "title": "今日订单量（行）", "desc": "订单日期=业务日的全部行数（不含缓发出库单）",
     "type": "kpi", "spec": {"dataset": "coverage", "metrics": ["rows"]}, "w": 2, "h": 3},
    {"key": "kpi-orders-amount", "group": "今日总览", "title": "今日订单金额", "desc": "订单日期=业务日的全部金额（万元，不含缓发出库单）",
     "type": "kpi", "spec": {"dataset": "coverage", "metrics": ["amount"]}, "w": 2, "h": 3},
    {"key": "kpi-coverage-rate", "group": "今日总览", "title": "登记覆盖率", "desc": "今日订单中已登记波次的比例（不含缓发出库单）",
     "type": "kpi", "spec": {"dataset": "coverage", "metrics": ["coverage_rate"]}, "w": 2, "h": 3},
    {"key": "kpi-picked-rate", "group": "作业进度", "title": "拣货完成率", "desc": "已拣行数 ÷ 已登记行数",
     "type": "kpi", "spec": {"dataset": "orders", "metrics": ["picked_rate"]}, "w": 2, "h": 3},
    {"key": "kpi-checked-rate", "group": "作业进度", "title": "复核完成率", "desc": "已复核行数 ÷ 已登记行数",
     "type": "kpi", "spec": {"dataset": "orders", "metrics": ["checked_rate"]}, "w": 2, "h": 3},
    {"key": "line-hourly", "group": "作业进度", "title": "每小时拣货/复核", "desc": "按小时看两段作业节奏",
     "type": "line", "spec": {"dataset": "lines", "dimension": "hour", "metrics": ["picked", "checked"]}, "w": 6, "h": 5},
    {"key": "bar-zone-progress", "group": "作业进度", "title": "库区作业进度",
     "desc": "按库区看已登记、已拣货、已复核行数（横向三序列，柱上显示数值）", "type": "bar",
     "spec": {"dataset": "orders", "dimension": "zone", "metrics": ["rows", "picked", "checked"],
              "limit": 8, "orientation": "horizontal", "show_values": True}, "w": 6, "h": 5},
    {"key": "pie-zone-share", "group": "作业进度", "title": "库区占比",
     "desc": "按库区看订单行数占比", "type": "pie",
     "spec": {"dataset": "orders", "dimension": "zone", "metrics": ["rows"], "limit": 8},
     "w": 4, "h": 5},
    {"key": "table-routes", "group": "作业进度", "title": "线路进度", "desc": "按线路看行数、已复核与完成率",
     "type": "table", "spec": {"dataset": "orders", "dimension": "route", "metrics": ["rows", "checked", "checked_rate"], "limit": 12}, "w": 12, "h": 6},
    {"key": "table-waves", "group": "作业进度", "title": "波次进度", "desc": "按波次看行数、已拣、已复核与完成率",
     "type": "table", "spec": {"dataset": "waves", "dimension": "wave", "metrics": ["rows", "picked", "checked", "checked_rate"], "limit": 20}, "w": 6, "h": 8},
    {"key": "progress-route-check", "group": "作业进度", "title": "线路复核完成率",
     "desc": "按线路看复核完成比例，并标注登记行数", "type": "progress",
     "spec": {"dataset": "orders", "dimension": "route", "metrics": ["checked_rate", "rows"],
              "limit": 12}, "w": 5, "h": 5},
    {"key": "bar-wave-rows", "group": "作业进度", "title": "波次行数排行",
     "desc": "按波次看行数，最多 15 个波次", "type": "bar",
     "spec": {"dataset": "waves", "dimension": "wave", "metrics": ["rows"], "limit": 15,
              "orientation": "horizontal", "show_values": True}, "w": 6, "h": 5},
    {"key": "bar-carrier-rows", "group": "作业进度", "title": "运输单承运商",
     "desc": "按运输单承运商看发运行数", "type": "bar",
     "spec": {"dataset": "waves", "dimension": "carrier_tms", "metrics": ["rows"], "limit": 8},
     "w": 7, "h": 5},
    {"key": "bar-labor-rank", "group": "作业与人效", "title": "拣货人效排行", "desc": "按人看每小时拣货行数",
     "type": "bar", "spec": {"dataset": "labor", "dimension": "person", "metrics": ["pick_rate"], "limit": 12}, "w": 6, "h": 6},
    {"key": "bar-labor-person-stack", "group": "作业与人效", "title": "人员作业量（拣货/复核堆叠）",
     "desc": "一人一根横向柱，拣货段 + 复核段堆叠；同一人两种作业用不同颜色",
     "type": "bar", "spec": {"dataset": "labor", "dimension": "person",
                             "metrics": ["pick_rows", "check_rows"], "limit": 15,
                             "orientation": "horizontal", "stacked": True}, "w": 12, "h": 6},
    {"key": "bar-labor-person-pick", "group": "作业与人效", "title": "拣货组人员作业量",
     "desc": "只取拣货组人员；拣货段在左/底，复核段在上/右",
     "type": "bar", "spec": {"dataset": "labor", "dimension": "person",
                             "filter": {"group": "pick"}, "metrics": ["pick_rows", "check_rows"],
                             "limit": 15, "orientation": "horizontal", "stacked": True,
                             "show_values": True}, "w": 6, "h": 6},
    {"key": "bar-labor-person-check", "group": "作业与人效", "title": "复核组人员作业量",
     "desc": "只取复核组人员；复核段在左/底，拣货段在上/右",
     "type": "bar", "spec": {"dataset": "labor", "dimension": "person",
                             "filter": {"group": "check"}, "metrics": ["check_rows", "pick_rows"],
                             "limit": 15, "orientation": "horizontal", "stacked": True,
                             "show_values": True}, "w": 6, "h": 6},
    {"key": "kpi-labor-pick-people", "group": "作业与人效", "title": "拣货人数",
     "desc": "当天有拣货作业的名单人数", "type": "kpi",
     "spec": {"dataset": "labor", "metrics": ["pick_people"], "compare": True}, "w": 2, "h": 3},
    {"key": "kpi-labor-check-people", "group": "作业与人效", "title": "复核人数",
     "desc": "当天有复核作业的名单人数", "type": "kpi",
     "spec": {"dataset": "labor", "metrics": ["check_people"], "compare": True}, "w": 2, "h": 3},
    {"key": "kpi-labor-receive-people", "group": "作业与人效", "title": "收货人数",
     "desc": "当天有收货作业的名单人数", "type": "kpi",
     "spec": {"dataset": "labor", "metrics": ["receive_people"], "compare": True}, "w": 2, "h": 3},
    {"key": "kpi-labor-putaway-people", "group": "作业与人效", "title": "上架人数",
     "desc": "当天有上架作业的名单人数", "type": "kpi",
     "spec": {"dataset": "labor", "metrics": ["putaway_people"], "compare": True}, "w": 2, "h": 3},
    {"key": "table-labor-person", "group": "作业与人效", "title": "人员明细",
     "desc": "按人列出拣货/复核/收货/上架的行数、工时、人效与金额，最多 100 人",
     "type": "table", "spec": {"dataset": "labor", "dimension": "person",
                               "metrics": ["pick_rows", "pick_hours", "pick_rate",
                                           "check_rows", "check_hours", "check_rate",
                                           "receive_rows", "receive_hours", "receive_amount",
                                           "putaway_rows", "putaway_hours", "putaway_amount"],
                               "limit": 100}, "w": 12, "h": 8},
    {"key": "kpi-labor-summary-pick", "group": "人工作业量汇总", "title": "拣货组作业行数",
     "desc": "所选周/月/季度内拣货组名单人员的拣货+复核行",
     "type": "kpi", "spec": {"dataset": "labor_summary", "metrics": ["pick_group_rows"],
                             "compare": True}, "w": 2, "h": 3},
    {"key": "kpi-labor-summary-check", "group": "人工作业量汇总", "title": "复核组作业行数",
     "desc": "所选周/月/季度内复核组名单人员的拣货+复核行",
     "type": "kpi", "spec": {"dataset": "labor_summary", "metrics": ["check_group_rows"],
                             "compare": True}, "w": 2, "h": 3},
    {"key": "bar-labor-summary-period", "group": "人工作业量汇总", "title": "本周/本月/本季度作业行数",
     "desc": "两组在周/月/季度的作业行对比",
     "type": "bar", "spec": {"dataset": "labor_summary_period", "dimension": "period",
                             "metrics": ["pick_rows", "check_rows"], "limit": 3,
                             "orientation": "horizontal", "show_values": True}, "w": 6, "h": 5},
    {"key": "line-labor-summary-daily", "group": "人工作业量汇总", "title": "每日工作量",
     "desc": "所选周期内两组的每日作业行",
     "type": "line", "spec": {"dataset": "labor_summary_daily", "dimension": "date",
                              "metrics": ["pick_group_rows", "check_group_rows"], "limit": 31,
                              "show_values": True}, "w": 12, "h": 5},
    {"key": "bar-labor-summary-person-pick", "group": "人工作业量汇总",
     "title": "拣货组人员工作量（汇总）",
     "desc": "所选周/月/季度内拣货组名单人员，一人一根横向柱，拣货段 + 复核段堆叠",
     "type": "bar", "spec": {"dataset": "labor_summary_person", "dimension": "person",
                             "filter": {"group": "pick"}, "metrics": ["pick_rows", "check_rows"],
                             "limit": 15, "orientation": "horizontal", "stacked": True,
                             "show_values": True}, "w": 6, "h": 6},
    {"key": "bar-labor-summary-person-check", "group": "人工作业量汇总",
     "title": "复核组人员工作量（汇总）",
     "desc": "所选周/月/季度内复核组名单人员，一人一根横向柱，复核段 + 拣货段堆叠",
     "type": "bar", "spec": {"dataset": "labor_summary_person", "dimension": "person",
                             "filter": {"group": "check"}, "metrics": ["check_rows", "pick_rows"],
                             "limit": 15, "orientation": "horizontal", "stacked": True,
                             "show_values": True}, "w": 6, "h": 6},
    {"key": "table-labor-summary-person", "group": "人工作业量汇总",
     "title": "人员工作量汇总明细",
     "desc": "按人列出拣货/复核/收货/上架的行数、工时、人效与金额，最多 100 人",
     "type": "table", "spec": {"dataset": "labor_summary_person", "dimension": "person",
                               "metrics": ["pick_rows", "pick_hours", "pick_rate", "pick_amount",
                                           "check_rows", "check_hours", "check_rate", "check_amount",
                                           "receive_rows", "receive_hours", "receive_amount",
                                           "putaway_rows", "putaway_hours", "putaway_amount",
                                           "days", "rows", "hours"],
                               "limit": 100}, "w": 12, "h": 8},
    {"key": "line-labor-group-pick", "group": "作业与人效", "title": "拣货组每小时作业量",
     "desc": "拣货组人员的拣货 + 复核行数，按小时",
     "type": "line", "spec": {"dataset": "labor_hour", "dimension": "hour",
                              "metrics": ["group_pick_rows"], "limit": 24}, "w": 6, "h": 5},
    {"key": "line-labor-group-check", "group": "作业与人效", "title": "复核组每小时作业量",
     "desc": "复核组人员的拣货 + 复核行数，按小时",
     "type": "line", "spec": {"dataset": "labor_hour", "dimension": "hour",
                              "metrics": ["group_check_rows"], "limit": 24}, "w": 6, "h": 5},
    {"key": "line-labor-hour", "group": "作业与人效", "title": "每小时拣货 / 复核（人工作业量）",
     "desc": "按小时看人工作业量的拣货行与复核行",
     "type": "line", "spec": {"dataset": "labor_hour", "dimension": "hour",
                              "metrics": ["pick_rows", "check_rows"], "limit": 24}, "w": 12, "h": 5},
    {"key": "bar-erp-status", "group": "ERP 回传", "title": "ERP 回传状态", "desc": "成功/未回传/失败的行数与金额",
     "type": "bar", "spec": {"dataset": "lines", "dimension": "erp_status", "metrics": ["rows", "amount"], "limit": 8}, "w": 6, "h": 5},
    {"key": "table-erp-failed", "group": "ERP 回传", "title": "回传失败明细", "desc": "回传 ERP 失败的订单组明细",
     "type": "table", "spec": {"dataset": "erp_detail", "filter": {"erp_status": "failed"}, "limit": 200}, "w": 12, "h": 8},
    {"key": "table-erp-missing", "group": "ERP 回传", "title": "未回传明细", "desc": "尚未回传 ERP 的订单组明细",
     "type": "table", "spec": {"dataset": "erp_detail", "filter": {"erp_status": "missing"}, "limit": 200}, "w": 12, "h": 8},
    {"key": "table-overdue", "group": "预警", "title": "超期未复核",
     "desc": "超过线路预警截止时间且复核未完成的订单组", "type": "table",
     "spec": {"dataset": "overdue", "limit": 200}, "w": 6, "h": 7},
    {"key": "alert-overdue-unchecked", "group": "预警", "title": "超时未复核预警",
     "desc": "当前超时未出库的订单组清单", "type": "alert",
     "spec": {"dataset": "alerts"}, "w": 5, "h": 8},
    {"key": "table-battery", "group": "今日总览", "title": "今日动力电池登记",
     "desc": "当天已登记动力电池明细，含拣货/复核与汇总行", "type": "table",
     "spec": {"dataset": "battery", "limit": 200}, "w": 12, "h": 8},
    {"key": "funnel-progress", "group": "今日总览", "title": "作业进度漏斗",
     "desc": "波次生成 → 已拣货 → 已复核 → 已出库", "type": "funnel",
     "spec": {"dataset": "orders"}, "w": 6, "h": 5},
    {"key": "pie-ship-status", "group": "今日总览", "title": "发运状态分布",
     "desc": "按发运状态看行数占比", "type": "pie",
     "spec": {"dataset": "lines", "dimension": "status", "metrics": ["rows"], "limit": 8},
     "w": 4, "h": 5},
    {"key": "kpi-erp-failed", "group": "今日总览", "title": "回传失败行数",
     "desc": "回传 ERP 失败的发运行数", "type": "kpi",
     "spec": {"dataset": "lines", "metrics": ["erp_failed_lines"]}, "w": 2, "h": 3},
    {"key": "table-erp-summary", "group": "今日总览", "title": "ERP 回传状态汇总",
     "desc": "按 ERP 回传状态看行数、金额与失败行数", "type": "table",
     "spec": {"dataset": "lines", "dimension": "erp_status",
              "metrics": ["rows", "amount", "erp_failed_lines"], "limit": 8}, "w": 6, "h": 5},
    {"key": "line-trend", "group": "趋势", "title": "每日趋势", "desc": "按业务日看单量与完成率变化",
     "type": "line", "spec": {"dataset": "trend", "metrics": ["rows"]}, "w": 12, "h": 6},
    {"key": "metrics-nonnew-trend", "group": "本地拦截分析", "title": "非新品拦截率趋势", "desc": "非新品累计拦截率，目标 96.5%",
     "type": "line",
     "spec": {"dataset": "metrics_nonnew_daily", "dimension": "date", "metrics": ["nonnew_rate"], "limit": 60,
              "sort": {"dir": "asc"}, "target": 96.5, "y_min": 91, "y_max": 101, "show_values": True},
     "w": 12, "h": 5},
    {"key": "metrics-new-trend", "group": "本地拦截分析", "title": "新品拦截率趋势", "desc": "新品拦截率，目标 90%；日样本小，波动大",
     "type": "line",
     "spec": {"dataset": "metrics_new_daily", "dimension": "date", "metrics": ["new_rate"], "limit": 60,
              "sort": {"dir": "asc"}, "target": 90, "y_min": 86, "y_max": 101, "show_values": True},
     "w": 12, "h": 5},
    {"key": "metrics-bo-trend", "group": "本地拦截分析", "title": "BO 订单七天满足率趋势", "desc": "BO 订单七天满足率，目标 70%；按提交日统计全部订单",
     "type": "line",
     "spec": {"dataset": "metrics_bo_daily", "dimension": "date", "metrics": ["bo_rate"], "limit": 60,
              "sort": {"dir": "asc"}, "target": 70, "y_min": 0, "y_max": 101, "show_values": True},
     "w": 12, "h": 5},
    {"key": "metrics-escape-modes", "group": "本地拦截分析", "title": "未拦截行按满足方式", "desc": "未拦截行数按满足方式排序",
     "type": "bar",
     "spec": {"dataset": "metrics_escape_modes", "dimension": "mode", "metrics": ["miss_rows"], "limit": 20,
              "sort": {"dir": "desc"}, "orientation": "horizontal", "show_values": True},
     "w": 6, "h": 4},
    {"key": "metrics-escape-buckets", "group": "本地拦截分析", "title": "未拦截 SKU 行数分布", "desc": "按 SKU 未拦截行数分档",
     "type": "bar",
     "spec": {"dataset": "metrics_escape_buckets", "dimension": "bucket", "metrics": ["miss_sku", "miss_rows"], "limit": 10,
              "sort": {"dir": "desc"}, "orientation": "vertical", "show_values": True},
     "w": 6, "h": 4},
    {"key": "metrics-escape-cards", "group": "本地拦截分析", "title": "未拦截 SKU 分档卡片", "desc": "四档卡片（1 行 / 2-3 行 / 4-9 行 / ≥10 行）",
     "type": "cards",
     "spec": {"dataset": "metrics_escape_buckets", "dimension": "bucket", "metrics": ["miss_sku", "miss_rows"], "limit": 10},
     "w": 6, "h": 2},
    {"key": "metrics-escape-top", "group": "本地拦截分析", "title": "未拦截行数最多的 SKU", "desc": "按未拦截行数 Top 12",
     "type": "bar",
     "spec": {"dataset": "metrics_escape_top", "dimension": "part_code", "metrics": ["miss_rows"], "limit": 12,
              "sort": {"dir": "desc"}, "orientation": "horizontal", "show_values": True},
     "w": 12, "h": 4},
]

ALERT_LIMIT = 200


def _allowed_metrics(dataset):
    return set(DATASET_METRICS.get(dataset, list(METRIC_META)))


def _num_or_none(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_spec(spec):
    """补默认值并做类型收敛；非法内容直接丢弃。"""
    spec = dict(spec or {})
    dataset = spec.get("dataset") or "orders"
    if dataset not in DATASETS:
        dataset = "orders"
    allowed = _allowed_metrics(dataset)

    dims = DATASETS[dataset]["dims"]
    dimension = spec.get("dimension")
    if dimension not in dims:
        dimension = dims[0] if dims else None

    chosen = spec.get("metrics") or ["rows"]
    if isinstance(chosen, str):
        chosen = [chosen]
    metrics = [m for m in chosen if m in allowed]
    if not metrics:
        metrics = ["rows"] if "rows" in allowed else [sorted(allowed)[0]]

    filters = {}
    for key, value in (spec.get("filter") or {}).items():
        if key in rules.FILTERABLE:
            filters[key] = value
    if dataset in ("labor", "labor_summary_person"):
        group = str((spec.get("filter") or {}).get("group") or "").strip().lower()
        if group in rules.LABOR_GROUPS:
            filters["group"] = group
    if dataset == "erp_detail":
        dimension = ""
        metrics = ["rows"]
        filters["erp_status"] = "missing" if filters.get("erp_status") == "missing" else "failed"

    sort = spec.get("sort") or {}
    sort_by = sort.get("by") if isinstance(sort, dict) else None
    if sort_by not in metrics + ["label"]:
        sort_by = metrics[0]
    direction = "asc" if str((sort or {}).get("dir", "desc")).lower() == "asc" else "desc"

    try:
        limit = int(spec.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 200))

    scheme = str(spec.get("color_scheme") or "").strip().lower()
    if scheme not in ("", "macaron", "dopamine"):
        scheme = ""
    color = str(spec.get("color") or "").strip()
    if not __import__("re").match(r"^#[0-9a-fA-F]{6}$", color):
        color = ""
    result = {
        "dataset": dataset,
        "dimension": dimension,
        "metrics": metrics,
        "filter": filters,
        "sort": {"by": sort_by, "dir": direction},
        "limit": limit,
    }
    target = _num_or_none(spec.get("target"))
    if target is not None and target <= 0:
        target = None
    y_min = _num_or_none(spec.get("y_min"))
    y_max = _num_or_none(spec.get("y_max"))
    if y_min is None or y_max is None or y_min >= y_max:
        y_min = y_max = None
    if target is not None:
        result["target"] = target
    if y_min is not None:
        result["y_min"] = y_min
        result["y_max"] = y_max
    if scheme:
        result["color_scheme"] = scheme
    if color:
        result["color"] = color
    if spec.get("compare") is True:
        result["compare"] = True
    if spec.get("stacked") is True:
        result["stacked"] = True
    widths = spec.get("column_widths")
    if isinstance(widths, dict):
        clean_widths = {}
        for key, value in widths.items():
            try:
                px = int(value)
            except (TypeError, ValueError):
                continue
            if 40 <= px <= 600 and str(key).strip():
                clean_widths[str(key).strip()] = px
        if clean_widths:
            result["column_widths"] = clean_widths
    for key in ("column_order", "hidden_columns", "fields"):
        value = spec.get(key)
        if isinstance(value, list):
            clean = []
            for item in value:
                item = str(item or "").strip()
                if item and item not in clean:
                    clean.append(item)
            if clean:
                result[key] = clean
    if spec.get("show_values") is False:
        result["show_values"] = False
    if dataset == "battery" and "hidden_columns" not in result:
        result["hidden_columns"] = ["address", "confirmed", "dealer_full"]
    return result


# ---------------------------------------------------------------- 组/行级聚合
def _group_metric_sql(m):
    """订单组级事实上的指标表达式（alias = metric）。

    「行数」可能被订单组登记手工覆盖，而已拣/已复核/已出库仍按发运表原始行
    统计，所以差值类指标兜底不小于 0、完成率封顶 100%。
    """
    mapping = {
        "rows": "COALESCE(SUM(lines),0)",
        "amount": "COALESCE(SUM(amount),0)",
        "qty": "COALESCE(SUM(qty),0)",
        "picked": "COALESCE(SUM(picked),0)",
        "checked": "COALESCE(SUM(checked),0)",
        "out": "COALESCE(SUM(out_lines),0)",
        "unchecked": "MAX(COALESCE(SUM(lines),0) - COALESCE(SUM(checked),0), 0)",
        "unpicked": "MAX(COALESCE(SUM(lines),0) - COALESCE(SUM(picked),0), 0)",
        "pending": "MAX(COALESCE(SUM(lines),0) - COALESCE(SUM(out_lines),0), 0)",
        "checked_rate": "MIN(CAST(COALESCE(SUM(checked),0) AS REAL)/MAX(COALESCE(SUM(lines),0),1), 1.0)",
        "picked_rate": "MIN(CAST(COALESCE(SUM(picked),0) AS REAL)/MAX(COALESCE(SUM(lines),0),1), 1.0)",
        "out_rate": "MIN(CAST(COALESCE(SUM(out_lines),0) AS REAL)/MAX(COALESCE(SUM(lines),0),1), 1.0)",
        "tms_rate": "CAST(COUNT(DISTINCT CASE WHEN tms_status IS NOT NULL THEN wave_no END) AS REAL)"
                    "/MAX(COUNT(DISTINCT wave_no),1)",
        "pick_lag_avg": "AVG(pick_lag_h)",
        "check_lag_avg": "AVG(check_lag_h)",
        "out_lag_avg": "AVG(out_lag_h)",
        "cycle_avg": "AVG(cycle_h)",
        "cycle_max": "MAX(cycle_h)",
    }
    return mapping.get(m)


def _line_metric_sql(m):
    mapping = {
        "rows": "COUNT(*)",
        "amount": "COALESCE(SUM(amount),0)",
        "qty": "COALESCE(SUM(qty),0)",
        "picked": "SUM(CASE WHEN pick_time IS NOT NULL AND pick_time<>'' THEN 1 ELSE 0 END)",
        "checked": "SUM(CASE WHEN (check_time IS NOT NULL AND check_time<>'') OR "
                   "(out_time IS NOT NULL AND out_time<>'') THEN 1 ELSE 0 END)",
        "out": "SUM(CASE WHEN out_time IS NOT NULL AND out_time<>'' THEN 1 ELSE 0 END)",
        "unchecked": "SUM(CASE WHEN (check_time IS NULL OR check_time='') AND "
                     "(out_time IS NULL OR out_time='') THEN 1 ELSE 0 END)",
        "unpicked": "SUM(CASE WHEN pick_time IS NULL OR pick_time='' THEN 1 ELSE 0 END)",
        "pending": "SUM(CASE WHEN out_time IS NULL OR out_time='' THEN 1 ELSE 0 END)",
        "checked_rate": "CAST(SUM(CASE WHEN (check_time IS NOT NULL AND check_time<>'') OR "
                        "(out_time IS NOT NULL AND out_time<>'') THEN 1 ELSE 0 END) AS REAL)/MAX(COUNT(*),1)",
        "picked_rate": "CAST(SUM(CASE WHEN pick_time IS NOT NULL AND pick_time<>'' THEN 1 ELSE 0 END) AS REAL)"
                       "/MAX(COUNT(*),1)",
        "out_rate": "CAST(SUM(CASE WHEN out_time IS NOT NULL AND out_time<>'' THEN 1 ELSE 0 END) AS REAL)"
                    "/MAX(COUNT(*),1)",
        "erp_failed_lines": "SUM(CASE WHEN erp_status='回传ERP失败' THEN 1 ELSE 0 END)",
        "erp_failed_amount": "COALESCE(SUM(CASE WHEN erp_status='回传ERP失败' THEN amount ELSE 0 END),0)",
        "erp_missing_lines": "SUM(CASE WHEN erp_status='未回传ERP' THEN 1 ELSE 0 END)",
        "erp_missing_amount": "COALESCE(SUM(CASE WHEN erp_status='未回传ERP' THEN amount ELSE 0 END),0)",
        "tms_rate": "CAST(COUNT(DISTINCT CASE WHEN tms_status IS NOT NULL THEN wave_no END) AS REAL)"
                    "/MAX(COUNT(DISTINCT wave_no),1)",
    }
    return mapping.get(m)


def _aggregate_sql(conn, biz_date, user_id, spec, with_amount):
    metrics = [m for m in spec["metrics"] if with_amount or m != "amount"]
    if not metrics:
        metrics = ["rows"]
    dataset = spec["dataset"]
    if dataset == "lines":
        # 快路径：维度/筛选/指标都在发运日汇总立方覆盖范围内时直接查汇总桶。
        from backend.domain import rollup

        fast = rollup.ship_line_query(
            conn, biz_date, spec["dimension"], spec["filter"], metrics,
            sort_by=spec["sort"]["by"], sort_dir=spec["sort"]["dir"], limit=spec["limit"],
        )
        if fast is not None:
            return fast
    dim_map = LINE_DIM if dataset == "lines" else GROUP_DIM
    make = _line_metric_sql if dataset == "lines" else _group_metric_sql
    if dataset == "lines":
        base, params = rules.lines_sql(conn, biz_date, user_id, spec["filter"])
    else:
        base, params = rules.groups_sql(conn, biz_date, user_id, spec["filter"])

    dim = dim_map.get(spec["dimension"]) or list(dim_map.values())[0]
    parts = []
    for m in metrics:
        expr = make(m)
        if not expr:
            continue
        parts.append("%s AS %s" % (expr, m))
    if not parts:
        parts = ["COUNT(*) AS rows"]
        metrics = ["rows"]

    select = ", ".join([dim + " AS label"] + parts)
    sql = "SELECT %s FROM (%s) f GROUP BY label" % (select, base)

    order_col = "label" if spec["sort"]["by"] == "label" else spec["sort"]["by"]
    if order_col not in metrics + ["label"]:
        order_col = "label"
    direction = "ASC" if spec["sort"]["dir"] == "asc" else "DESC"
    # 时间类维度默认按维度升序，图表才是一条时间轴
    if spec["dimension"] in ("hour", "date") and spec["sort"]["by"] != "label":
        order_col, direction = "label", "ASC"
    sql += " ORDER BY %s %s" % (order_col, direction)
    sql += " LIMIT ?"
    params = list(params) + [spec["limit"]]
    return sql, params, metrics


def _format_value(metric, value):
    if value is None:
        value = 0
    if metric == "amount" or str(metric).endswith("_amount"):
        return round(float(value) / 10000.0, 2)
    if str(metric).endswith("_rate"):
        return round(float(value), 4)
    if metric in ("rows", "picked", "checked", "out", "unchecked", "unpicked", "pending",
                  "workers", "registered_lines", "unregistered_lines"):
        return int(value)
    return round(float(value), 2)


def _scope_warehouse_codes(conn):
    """当前连接 TEMP VIEW 的仓库范围：None=不限，[]=空集，否则编码列表。"""
    try:
        from backend.domain import rollup

        return rollup._scope_warehouse_codes(conn)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 特殊数据集
def _trend_series(conn, spec, with_amount, user_id=None):
    codes = _scope_warehouse_codes(conn)
    if codes is None:
        data = rules.trend(conn, 30)
    else:
        # daily_snapshot 无仓库列，非全局范围按当前可见仓逐日现算，避免跨仓趋势泄露。
        dates = [
            r["biz_date"]
            for r in conn.execute(
                "SELECT biz_date FROM daily_snapshot ORDER BY biz_date DESC LIMIT 30"
            ).fetchall()
        ]
        if not dates:
            dates = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT substr(order_date,1,10) AS d FROM ship_lines "
                    "WHERE COALESCE(order_date,'') <> '' ORDER BY d DESC LIMIT 30"
                ).fetchall()
            ]
        dates = list(reversed(dates))
        kpis = [rules.kpi(conn, d, user_id, with_amount) for d in dates]
        data = {
            "dates": dates,
            "groups": [int(k.get("groups") or 0) for k in kpis],
            "lines": [int(k.get("lines") or 0) for k in kpis],
            "amount": [round(float(k.get("amount") or 0) / 10000.0, 2) for k in kpis],
            "waves": [int(k.get("waves") or 0) for k in kpis],
            "out_rate": [k.get("out_rate") or 0 for k in kpis],
            "ship_rate": [k.get("ship_rate") or 0 for k in kpis],
        }
    dates = data["dates"]
    wanted = [m for m in spec["metrics"] if with_amount or m != "amount"]
    series = []
    for m in wanted:
        if m == "rows":
            values = data["lines"]
        elif m == "amount":
            values = data["amount"]
        elif m == "out_rate":
            values = [round(v, 4) for v in data["out_rate"]]
        elif m == "ship_rate":
            values = [round(v, 4) for v in data["ship_rate"]]
        else:
            values = [0] * len(dates)
        series.append({"name": METRIC_META[m]["label"], "values": values, "metric": m})
    return {
        "kind": "series", "dataset": "trend", "dimension": "date",
        "categories": dates, "series": series, "spec": spec, "with_amount": with_amount,
    }


def _coverage_series(conn, biz_date, user_id, spec):
    dim = COVERAGE_DIM.get(spec["dimension"], COVERAGE_DIM["route"])
    day_sql, day_params = rules.day_lines_sql(conn, biz_date, user_id, spec["filter"])
    pending_sql = day_sql + (
        " AND (f.wave_no IS NULL OR TRIM(f.wave_no) = '')"
        " AND COALESCE(TRIM(f.status), '') NOT IN ('关闭', '作废', '外部取消', '内部取消')"
    )
    reg_sql, reg_params = rules.lines_sql(conn, biz_date, user_id, spec["filter"])
    all_rows = conn.execute(
        "SELECT %s AS label, COUNT(*) AS lines, COALESCE(SUM(amount),0) AS amount "
        "FROM (%s) f GROUP BY label" % (dim, day_sql), day_params,
    ).fetchall()
    pending_rows = {
        r["label"]: r
        for r in conn.execute(
            "SELECT %s AS label, COUNT(*) AS lines, COALESCE(SUM(amount),0) AS amount "
            "FROM (%s) f GROUP BY label" % (dim, pending_sql),
            day_params,
        ).fetchall()
    }
    reg_all_rows = {
        r["label"]: r
        for r in conn.execute(
            "SELECT %s AS label, COUNT(*) AS lines, COALESCE(SUM(amount),0) AS amount "
            "FROM (%s) f GROUP BY label" % (dim, reg_sql),
            list(reg_params),
        ).fetchall()
    }
    rows = []
    for r in all_rows:
        label = r["label"]
        pending = pending_rows.get(label)
        reg_all = reg_all_rows.get(label)
        pending_lines = pending["lines"] if pending else 0
        pending_amount = float(pending["amount"]) if pending else 0.0
        rows.append(
            {
                "label": label,
                "rows": r["lines"],
                "amount": float(r["amount"] or 0),
                # 已组波 = 该业务日已登记波次的台账口径（含跨天、含已移出）
                "registered_lines": reg_all["lines"] if reg_all else 0,
                "registered_amount": float(reg_all["amount"]) if reg_all else 0.0,
                # 待组波 = 所选订单日期中波次号为空的行
                "unregistered_lines": pending_lines,
                "unregistered_amount": pending_amount,
                "coverage_rate": ((r["lines"] - pending_lines) / r["lines"]) if r["lines"] else 0.0,
            }
        )

    order_col = "label" if spec["sort"]["by"] == "label" else spec["sort"]["by"]
    reverse = spec["sort"]["dir"] != "asc"
    if spec["sort"]["by"] == "label":
        rows.sort(key=lambda x: str(x["label"]))
        if reverse:
            rows.reverse()
    else:
        rows.sort(key=lambda x: x.get(order_col, 0) or 0, reverse=reverse)
    rows = rows[: spec["limit"]]

    series = []
    for m in spec["metrics"]:
        if m not in COVERAGE_METRICS:
            continue
        values = [_format_value(m, row.get(m, 0)) for row in rows]
        series.append({"name": METRIC_META[m]["label"], "values": values, "metric": m})
    return {
        "kind": "series", "dataset": "coverage", "dimension": spec["dimension"],
        "categories": [
            _zone_value(str(r["label"]), _zone_names(conn))
            if spec["dimension"] == "zone" else str(r["label"])
            for r in rows
        ],
        "series": series,
        "spec": spec, "with_amount": False,
    }


def _labor_payload(conn, biz_date, user_id, archive=False):
    if archive:
        return rules.labor_archive_stats(conn, biz_date)
    return rules.labor_stats(conn, biz_date, user_id)


def _labor_series(conn, biz_date, user_id, spec, archive=False, with_amount=True):
    data = _labor_payload(conn, biz_date, user_id, archive)
    rows = data["rows"]
    group = (spec.get("filter") or {}).get("group")
    if group in rules.LABOR_GROUPS:
        rows = [row for row in rows if row.get("group") == group]
    order_col = "rows" if spec["sort"]["by"] == "label" else spec["sort"]["by"]
    reverse = spec["sort"]["dir"] != "asc"
    if order_col == "person":
        rows = sorted(rows, key=lambda x: x["person"])
    else:
        rows = sorted(rows, key=lambda x: x.get(order_col) or 0, reverse=reverse)
    rows = rows[: spec["limit"]]
    series = []
    for m in spec["metrics"]:
        values = []
        for row in rows:
            v = row.get(m)
            if not with_amount and METRIC_META.get(m, {}).get("kind") == "money":
                v = None
            values.append(0 if v is None else (round(v, 2) if isinstance(v, float) else v))
        series.append({"name": METRIC_META[m]["label"], "values": values, "metric": m})
    return {
        "kind": "series", "dataset": "labor", "dimension": "person",
        "categories": [r["person"] for r in rows], "series": series,
        "spec": spec, "with_amount": False,
    }


def _labor_hour_series(conn, biz_date, user_id, spec, archive=False):
    data = _labor_payload(conn, biz_date, user_id, archive)
    rows = data.get("hourly") or []
    series = []
    for m in spec["metrics"]:
        values = [int(row.get(m) or 0) for row in rows]
        series.append({"name": METRIC_META[m]["label"], "values": values, "metric": m})
    return {
        "kind": "series", "dataset": "labor_hour", "dimension": "hour",
        "categories": [str(row["hour"]) + "点" for row in rows], "series": series,
        "spec": spec, "with_amount": False,
    }


# ---------------------------------------------------------------- 周/月/季度汇总组件
_SUMMARY_CACHE = {}
_SUMMARY_CACHE_TTL = 90.0
_SUMMARY_CACHE_MAX = 256
_SUMMARY_CACHE_LOCK = threading.Lock()

_SUMMARY_GROUP_FIELDS = {
    "pick_group_people": ("pick", "people"),
    "pick_group_days": ("pick", "days"),
    "pick_group_rows": ("pick", "rows"),
    "pick_group_pick_rows": ("pick", "pick_rows"),
    "pick_group_check_rows": ("pick", "check_rows"),
    "pick_group_hours": ("pick", "hours"),
    "pick_group_rate": ("pick", "rate"),
    "pick_group_amount": ("pick", "amount"),
    "check_group_people": ("check", "people"),
    "check_group_days": ("check", "days"),
    "check_group_rows": ("check", "rows"),
    "check_group_pick_rows": ("check", "pick_rows"),
    "check_group_check_rows": ("check", "check_rows"),
    "check_group_hours": ("check", "hours"),
    "check_group_rate": ("check", "rate"),
    "check_group_amount": ("check", "amount"),
    "receive_group_people": ("receive", "people"),
    "receive_group_days": ("receive", "days"),
    "receive_group_rows": ("receive", "rows"),
    "receive_group_hours": ("receive", "hours"),
    "receive_group_rate": ("receive", "rate"),
    "receive_group_amount": ("receive", "amount"),
    "flexible_group_people": ("flexible", "people"),
    "flexible_group_days": ("flexible", "days"),
    "flexible_group_rows": ("flexible", "rows"),
    "flexible_group_hours": ("flexible", "hours"),
    "flexible_group_rate": ("flexible", "rate"),
    "flexible_group_amount": ("flexible", "amount"),
}

# 汇总 KPI 里按「作业类型合计」而不是按组取的指标
_SUMMARY_TOTAL_FIELDS = {
    "rows": "rows",
    "hours": "hours",
    "pick_rows": "pick_rows",
    "check_rows": "check_rows",
    "receive_rows": "receive_rows",
    "putaway_rows": "putaway_rows",
    "pick_amount": "pick_amount",
    "check_amount": "check_amount",
    "receive_amount": "receive_amount",
    "putaway_amount": "putaway_amount",
    "pick_check_amount": "pick_check_amount",
    "amount": "amount",
}


def _summary_context(context):
    context = context or {}
    period = str(context.get("period") or "week").strip().lower()
    if period not in ("week", "month", "quarter"):
        period = "week"
    try:
        offset = int(context.get("offset") or 0)
    except (TypeError, ValueError):
        offset = 0
    return period, max(-520, min(0, offset))


def _summary_payload(conn, biz_date, user_id, context, with_amount):
    period, offset = _summary_context(context)
    key = (biz_date, user_id, bool(with_amount), period, offset, rules.conn_scope_key(conn))
    now = time.time()
    item = _SUMMARY_CACHE.get(key)
    if item and now - item[0] <= _SUMMARY_CACHE_TTL:
        return item[1]
    # 汇总页同时发十几个组件请求；只允许一个线程重算，其余等锁后直接命中缓存。
    with _SUMMARY_CACHE_LOCK:
        item = _SUMMARY_CACHE.get(key)
        if item and time.time() - item[0] <= _SUMMARY_CACHE_TTL:
            return item[1]
        data = rules.labor_summary(
            conn, biz_date, period, offset, user_id, bool(with_amount)
        )
        if len(_SUMMARY_CACHE) >= _SUMMARY_CACHE_MAX and key not in _SUMMARY_CACHE:
            oldest = min(_SUMMARY_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _SUMMARY_CACHE.pop(oldest, None)
        _SUMMARY_CACHE[key] = (time.time(), data)
        return data


def prime_summary_cache(conn, biz_date, user_id, context, with_amount, data):
    """把 /api/labor/summary 已算好的结果塞进组件缓存，避免汇总页重复计算。"""
    period, offset = _summary_context(context)
    key = (biz_date, user_id, bool(with_amount), period, offset, rules.conn_scope_key(conn))
    with _SUMMARY_CACHE_LOCK:
        _SUMMARY_CACHE[key] = (time.time(), data)


def _summary_group_value(data, metric, with_amount=True):
    if metric in _SUMMARY_TOTAL_FIELDS:
        totals = data.get("totals") or {}
        value = totals.get(_SUMMARY_TOTAL_FIELDS[metric])
        if METRIC_META.get(metric, {}).get("kind") == "money":
            return None if not with_amount else round(float(value or 0), 2)
        return value
    groups = data.get("groups") or {}
    return _summary_group_field(groups, metric, with_amount)


def _summary_prev_group_value(data, metric, with_amount=True):
    if metric in _SUMMARY_TOTAL_FIELDS:
        return None
    groups = (data.get("prev") or {}).get("groups") or {}
    return _summary_group_field(groups, metric, with_amount)


def _summary_group_field(groups, metric, with_amount=True):
    group, field = _SUMMARY_GROUP_FIELDS[metric]
    payload = groups.get(group) or {}
    value = payload.get(field)
    if field == "amount":
        if not with_amount:
            return None
        # 汇总 payload 里的金额已经是万元，这里不再换算
        return round(float(value or 0), 2)
    return value


def _summary_period_series(conn, biz_date, user_id, spec, context, with_amount):
    data = _summary_payload(conn, biz_date, user_id, context, with_amount)
    if not data.get("configured"):
        return {
            "kind": "series", "dataset": "labor_summary_period", "dimension": "period",
            "categories": [], "series": [], "spec": spec, "with_amount": bool(with_amount),
        }
    labels = {"week": "本周", "month": "本月", "quarter": "本季度"}
    strips = data.get("strip") or []
    categories = [labels.get(item.get("period"), item.get("period") or "") for item in strips]
    series = []
    for metric in spec["metrics"]:
        values = []
        for item in strips:
            groups_payload = item.get("groups") or {}
            if metric in ("rows", "pick_rows", "check_rows", "receive_rows", "putaway_rows"):
                value = sum(int((g or {}).get(metric) or 0) for g in groups_payload.values())
            elif metric == "hours":
                value = round(sum(float((g or {}).get("hours") or 0) for g in groups_payload.values()), 2)
            elif METRIC_META.get(metric, {}).get("kind") == "money":
                # 组 payload 的金额已是万元
                value = (
                    round(sum(float((g or {}).get(metric) or 0) for g in groups_payload.values()), 2)
                    if with_amount else None
                )
            else:
                group, field = _SUMMARY_GROUP_FIELDS.get(metric, (None, None))
                if not group:
                    value = None
                else:
                    payload = groups_payload.get(group) or {}
                    value = payload.get(field)
                    if field == "amount":
                        value = round(float(value or 0), 2) if with_amount else None
            values.append(value)
        if any(value is not None for value in values) or metric not in _SUMMARY_GROUP_FIELDS:
            series.append({"name": METRIC_META[metric]["label"], "values": values, "metric": metric})
    return {
        "kind": "series", "dataset": "labor_summary_period", "dimension": "period",
        "categories": categories, "series": series, "spec": spec,
        "with_amount": bool(with_amount),
    }


def _summary_daily_series(conn, biz_date, user_id, spec, context, with_amount):
    data = _summary_payload(conn, biz_date, user_id, context, with_amount)
    daily = data.get("daily") or [] if data.get("configured") else []
    metric_map = {}
    for group in rules.LABOR_GROUPS:
        for suffix in ("rows", "pick_rows", "check_rows", "receive_rows", "putaway_rows", "amount"):
            metric_map["%s_group_%s" % (group, suffix)] = (group, suffix)
    series = []
    for metric in spec["metrics"]:
        group, field = metric_map.get(metric, (None, None))
        if not group:
            continue
        values = []
        for item in daily:
            payload = (item.get(group) or {})
            value = payload.get(field)
            if field == "amount":
                # 每日明细的金额已是万元
                value = round(float(value or 0), 2) if with_amount else None
            values.append(value)
        series.append({"name": METRIC_META[metric]["label"], "values": values, "metric": metric})
    return {
        "kind": "series", "dataset": "labor_summary_daily", "dimension": "date",
        "categories": [str(item.get("date"))[5:] for item in daily],
        "series": series, "spec": spec, "with_amount": bool(with_amount),
    }


def _summary_person_series(conn, biz_date, user_id, spec, context, with_amount):
    data = _summary_payload(conn, biz_date, user_id, context, with_amount)
    people = list(data.get("people") or []) if data.get("configured") else []
    group = (spec.get("filter") or {}).get("group")
    if group in rules.LABOR_GROUPS:
        people = [item for item in people if item.get("group") == group]
    order_col = "rows" if spec["sort"]["by"] == "label" else spec["sort"]["by"]
    reverse = spec["sort"]["dir"] != "asc"
    people.sort(key=lambda item: item.get(order_col) if item.get(order_col) is not None else -1,
                reverse=reverse)
    people = people[: spec["limit"]]
    label = {"pick": "拣货组", "check": "复核组", "receive": "收货组", "flexible": "机动组"}
    series = []
    for metric in spec["metrics"]:
        values = []
        for item in people:
            value = item.get(metric)
            if METRIC_META.get(metric, {}).get("kind") == "money":
                # 人员 payload 的金额已是万元
                value = round(float(value or 0), 2) if with_amount else None
            values.append(value)
        series.append({"name": METRIC_META[metric]["label"], "values": values, "metric": metric})
    return {
        "kind": "series", "dataset": "labor_summary_person", "dimension": "person",
        "categories": ["%s · %s" % (label.get(item.get("group"), item.get("group")), item.get("person"))
                       for item in people],
        "series": series, "spec": spec, "with_amount": bool(with_amount),
    }


def _summary_series(conn, biz_date, user_id, spec, context, with_amount):
    dataset = spec["dataset"]
    if dataset == "labor_summary_period":
        return _summary_period_series(conn, biz_date, user_id, spec, context, with_amount)
    if dataset == "labor_summary_daily":
        return _summary_daily_series(conn, biz_date, user_id, spec, context, with_amount)
    if dataset == "labor_summary_person":
        return _summary_person_series(conn, biz_date, user_id, spec, context, with_amount)
    return {
        "kind": "series", "dataset": dataset, "dimension": None,
        "categories": [], "series": [], "spec": spec, "with_amount": bool(with_amount),
    }


def _erp_detail_payload(conn, biz_date, user_id, spec):
    status = (spec.get("filter") or {}).get("erp_status") or "failed"
    status = "missing" if status == "missing" else "failed"
    data = rules.erp_detail(conn, biz_date, user_id, status, True, limit=spec.get("limit") or 300)
    zmap = _zone_names(conn)
    for row in data.get("rows") or []:
        if isinstance(row, dict):
            row["zone"] = _zone_value(row.get("zone"), zmap)
    registered = conn.execute(
        "SELECT COUNT(*) AS c FROM wave_registry WHERE biz_date=? AND deleted_at IS NULL", (biz_date,)
    ).fetchone()["c"]
    if data.get("total"):
        empty_text = ""
    elif not registered:
        empty_text = "业务日期 %s 尚未登记波次，登记后这里显示回传明细" % biz_date
    elif status == "missing":
        empty_text = "今天没有未回传的订单组"
    else:
        empty_text = "今天没有回传失败的订单组"
    columns = [
        {"key": "seq", "label": "序号"},
        {"key": "group_no", "label": "订单组号"},
        {"key": "dealer", "label": "经销商"},
        {"key": "lines", "label": "行数", "align": "right"},
        {"key": "amount", "label": "金额(元)", "format": "yuan", "align": "right"},
        {"key": "zone", "label": "库区"},
        {"key": "doc_type", "label": "单据类型"},
        {"key": "freight_free", "label": "免运费"},
        {"key": "region", "label": "区域"},
        {"key": "route", "label": "承运商"},
        {"key": "wave_no", "label": "波次号"},
        {"key": "tms_status", "label": "清洗"},
        {"key": "assignee", "label": "指派"},
        {"key": "erp_status", "label": "ERP状态"},
        {"key": "erp_lines", "label": "异常行数", "align": "right"},
        {"key": "erp_message", "label": "回传信息"},
        {"key": "erp_time", "label": "回传时间"},
    ]
    return {
        "kind": "rows",
        "dataset": "erp_detail",
        "dimension": None,
        "rows": data["rows"],
        "total": data.get("total"),
        "columns": columns,
        "spec": None,
        "with_amount": True,
        "status": status,
        "filter_status": status,
        "empty_text": empty_text,
    }


def _alerts_payload(conn, biz_date, user_id, with_amount):
    data = rules.progress(conn, biz_date, user_id, with_amount)
    rows = []
    for item in data["alerts"][:ALERT_LIMIT]:
        rows.append(
            {
                "group_no": item["group_no"],
                "wave_no": item["wave_no"],
                "dealer": item["dealer"],
                "route": item["route"],
                "remaining": item["remaining"],
                "lines": item["lines"],
                "amount": item["amount"],
                "tms_status": item["tms_status"] or "未匹配",
            }
        )
    return {
        "kind": "rows", "dataset": "alerts", "dimension": None, "rows": rows,
        "columns": [
            {"key": "group_no", "label": "订单组号"},
            {"key": "dealer", "label": "经销商"},
            {"key": "route", "label": "线路"},
            {"key": "remaining", "label": "未复核行", "align": "right"},
            {"key": "lines", "label": "总行数", "align": "right"},
            {"key": "amount", "label": "金额(万)", "align": "right"},
            {"key": "tms_status", "label": "运输单"},
        ],
        "spec": None,
        "with_amount": with_amount,
    }


def _overdue_payload(conn, biz_date, user_id, with_amount=True):
    """超过预警中心截止时间且复核未完成的订单组。"""
    try:
        states = alerts.status_now(conn, biz_date)
    except Exception:  # noqa: BLE001
        states = []
    deadlines = {
        str(item.get("route") or "未映射"): item
        for item in states if item.get("state") == "overdue"
    }
    if not deadlines:
        return {"kind": "rows", "dataset": "overdue", "dimension": None, "rows": [],
                "columns": _overdue_columns(), "total": 0, "spec": None, "with_amount": with_amount}
    gsql, gp = rules.groups_sql(conn, biz_date, user_id)
    routes = list(deadlines)
    marks = ",".join("?" * len(routes))
    rows = conn.execute(
        "SELECT group_no, wave_no, dealer_short, route, zone, lines, checked, amount, tms_status "
        "FROM (%s) g WHERE COALESCE(route, '未映射') IN (%s) AND checked < lines "
        "ORDER BY (lines - checked) DESC LIMIT 200" % (gsql, marks),
        list(gp) + routes,
    ).fetchall()
    result = []
    zmap = _zone_names(conn)
    for r in rows:
        item = dict(r)
        item["dealer"] = item.get("dealer_short")
        item["zone"] = _zone_value(item.get("zone"), zmap)
        item["remaining"] = max(0, int(item.get("lines") or 0) - int(item.get("checked") or 0))
        item["deadline"] = (deadlines.get(str(item.get("route") or "未映射")) or {}).get("deadline", "")
        item["amount"] = round((item.get("amount") or 0) / 10000.0, 2) if with_amount else None
        item["tms_status"] = item.get("tms_status") or "未匹配"
        item["incomplete"] = True
        item["overdue"] = True
        result.append(item)
    return {"kind": "rows", "dataset": "overdue", "dimension": None, "rows": result,
            "columns": _overdue_columns(), "total": len(result), "spec": None,
            "with_amount": with_amount}


def _overdue_columns():
    return [
        {"key": "group_no", "label": "订单组号"},
        {"key": "wave_no", "label": "波次号"},
        {"key": "dealer", "label": "经销商"},
        {"key": "route", "label": "线路"},
        {"key": "zone", "label": "库区"},
        {"key": "lines", "label": "总行数", "align": "right"},
        {"key": "checked", "label": "已复核", "align": "right"},
        {"key": "remaining", "label": "未复核", "align": "right"},
        {"key": "amount", "label": "金额(万)", "align": "right"},
        {"key": "deadline", "label": "截止时间"},
        {"key": "tms_status", "label": "运输单"},
    ]


def _battery_payload(conn, biz_date, with_amount=True):
    data = battery.rows(conn, "", "", "", "confirmed", 1, 5000, with_amount,
                        reg_from=biz_date, reg_to=biz_date)
    rows = data.get("rows") or []
    zmap = _zone_names(conn)
    for row in rows:
        if isinstance(row, dict):
            row["zone"] = _zone_value(row.get("zone"), zmap)
    columns = [
        {"key": "order_date", "label": "订单日期"},
        {"key": "reg_date", "label": "登记日期"},
        {"key": "group_no", "label": "订单组号"},
        {"key": "dealer_short", "label": "经销商"},
        {"key": "part_code", "label": "备件编码"},
        {"key": "part_name", "label": "备件名称"},
        {"key": "lines", "label": "行数", "align": "right"},
        {"key": "qty", "label": "数量", "align": "right"},
        {"key": "amount", "label": "金额(元)", "format": "yuan", "align": "right"},
        {"key": "region", "label": "区域"},
        {"key": "dest_city", "label": "送达城市"},
        {"key": "picked", "label": "拣货行数", "align": "right"},
        {"key": "checked", "label": "复核行数", "align": "right"},
        {"key": "address", "label": "地址"},
    ]
    summary = {
        "lines": sum(int(r.get("lines") or 0) for r in rows),
        "qty": round(sum(float(r.get("qty") or 0) for r in rows), 4),
        "amount": round(sum(float(r.get("amount") or 0) for r in rows), 2) if with_amount else None,
        "picked": sum(int(r.get("picked") or 0) for r in rows),
        "checked": sum(int(r.get("checked") or 0) for r in rows),
    }
    return {"kind": "rows", "dataset": "battery", "dimension": None, "rows": rows,
            "columns": columns, "total": len(rows), "summary": summary,
            "with_amount": with_amount, "spec": None}


# ---------------------------------------------------------------- 对外入口
def _visible_columns(columns, spec):
    """按组件配置裁剪表格列。

    column_order 决定顺序（缺失时按后端原顺序），fields 非空且能命中列时作为
    白名单，hidden_columns 最后剔除。旧布局可能只存了 hidden_columns；而
    alerts 等组件的 fields 是 label/metrics、和固定列对不上，这时不能当白名单
    用，否则会把整个表格清空。
    """
    columns = [c for c in (columns or []) if isinstance(c, dict) and c.get("key")]
    if not columns:
        return []
    by_key = {str(c["key"]): c for c in columns}
    fields = {str(k) for k in (spec.get("fields") or [])}
    keys = [str(k) for k in (spec.get("column_order") or []) if str(k) in by_key]
    if not keys:
        keys = [str(c["key"]) for c in columns]
    if fields & set(by_key):
        keys = [k for k in keys if k in fields]
        keys += [k for k in by_key if k in fields and k not in keys]
    hidden = {str(k) for k in (spec.get("hidden_columns") or [])}
    return [by_key[k] for k in keys if k not in hidden]


def run(conn, biz_date, user_id, spec, with_amount=True, archive=False, context=None, scope=None):
    """执行组件取数，返回统一结构（带缓存，按仓库范围/账号隔离，按 TTL 刷新）。"""
    spec = normalize_spec(spec)
    key = _cache_key("run", biz_date, user_id, spec, with_amount, archive,
                     None, context, scope=scope)

    def _exec(c):
        data = _run_uncached(c, biz_date, user_id, spec, with_amount, archive, context)
        if data.get("kind") == "rows":
            data["columns"] = _visible_columns(data.get("columns"), spec)
        return data

    db_file = _db_file_of(conn)
    bg_scope = scope
    if db_file and bg_scope is None:
        codes = _scope_warehouse_codes(conn)
        bg_scope = "all" if codes is None else ("codes:" + ",".join(sorted(codes)))
    bg_compute = (
        (lambda: _run_in_bg_conn(db_file, bg_scope, user_id, _exec))
        if db_file else None
    )
    use_l2 = bool(db_file) and scope is not None and not archive
    return _cache_compute(
        key, lambda: _exec(conn), bg_compute=bg_compute, use_l2=use_l2,
        version=_data_version_of(conn),
    )


#: 本地拦截分析图表共用的整页聚合：3 张图同源，按「库版本 + 数据日 + 采集时间」缓存，
#: 避免一次页面加载重复算三遍（单次约 1s，视图全扫）。
_METRICS_ESCAPE_CACHE = {}  # type: dict


def _metrics_escape_data(conn):
    from backend.collect import pms_ingest
    from backend.domain import metrics as metrics_domain

    codes = _scope_warehouse_codes(conn)
    scope_key = "all" if codes is None else ("none" if not codes else ",".join(sorted(codes)))
    loaded = pms_ingest.meta(conn, "loaded_at")
    if codes and len(codes) == 1:
        loaded = pms_ingest.meta(conn, "loaded_at:" + codes[0]) or (
            loaded if codes[0] == pms_ingest.DEFAULT_WAREHOUSE else ""
        )
    # 去掉全局 db.get_version(conn)：DM 增量推进版本与 PMS 无关，避免误杀本地拦截缓存。
    key = (
        scope_key,
        metrics_domain.data_date(conn, warehouse_codes=codes),
        loaded,
    )
    cached = _METRICS_ESCAPE_CACHE.get(key)
    if cached is None:
        cached = metrics_domain.escape_analysis(conn, warehouse_codes=codes)
        if len(_METRICS_ESCAPE_CACHE) >= 16:
            _METRICS_ESCAPE_CACHE.clear()
        _METRICS_ESCAPE_CACHE[key] = cached
    return cached


def _metrics_series(conn, spec, dataset):
    """本地拦截分析图表数据源（与指标监控同口径）。"""
    data = _metrics_escape_data(conn)
    base_spec = dict(spec)
    empty = {"kind": "series", "dataset": dataset, "dimension": None,
             "categories": [], "series": [], "spec": base_spec, "with_amount": False}
    if dataset in ("metrics_nonnew_daily", "metrics_new_daily", "metrics_bo_daily"):
        daily = data.get("daily") or []
        categories = [str(item.get("date"))[5:] for item in daily]
        if dataset == "metrics_new_daily":
            values = [None if item.get("new_rate") is None else round(float(item["new_rate"]) * 100, 1)
                      for item in daily]
            name, target = "新品拦截率", data.get("target_new")
            default_metric = "new_rate"
        elif dataset == "metrics_bo_daily":
            values = [None if item.get("bo_rate") is None else round(float(item["bo_rate"]) * 100, 1)
                      for item in daily]
            name, target = "BO 订单七天满足率", data.get("target_bo")
            default_metric = "bo_rate"
        else:
            values = [None if item.get("rate") is None else round(float(item["rate"]) * 100, 1)
                      for item in daily]
            name, target = "非新品拦截率", data.get("target_regular")
            default_metric = "nonnew_rate"
        series = [{"name": name, "values": values, "metric": (spec["metrics"] or [default_metric])[0]}]
        if base_spec.get("target") is None and target is not None:
            base_spec["target"] = round(float(target) * 100, 1)
        return {"kind": "series", "dataset": dataset, "dimension": "date",
                "categories": categories, "series": series, "spec": base_spec, "with_amount": False}
    if dataset == "metrics_escape_modes":
        rows = list(data.get("escape_modes") or [])
        return {"kind": "series", "dataset": dataset, "dimension": "mode",
                "categories": [r.get("mode") or "(空)" for r in rows],
                "series": [{"name": "未拦截行",
                            "values": [int(r.get("rows") or 0) for r in rows],
                            "metric": "miss_rows"}],
                "spec": base_spec, "with_amount": False}
    if dataset == "metrics_escape_buckets":
        rows = data.get("buckets") or []
        return {"kind": "series", "dataset": dataset, "dimension": "bucket",
                "categories": [r.get("label") for r in rows],
                "series": [
                    {"name": "涉及 SKU", "values": [int(r.get("skus") or 0) for r in rows], "metric": "miss_sku"},
                    {"name": "未拦截行", "values": [int(r.get("rows") or 0) for r in rows], "metric": "miss_rows"},
                ],
                "spec": base_spec, "with_amount": False}
    if dataset == "metrics_escape_top":
        limit = int(spec.get("limit") or 12)
        rows = list((data.get("top") or [])[:limit])
        def _top_label(r):
            name = (r.get("name") or "").strip()
            code = (r.get("code") or "").strip()
            if name and name != code:
                return code + "  " + name
            return code
        return {"kind": "series", "dataset": dataset, "dimension": "part_code",
                "categories": [_top_label(r) for r in rows],
                "series": [{"name": "未拦截行",
                            "values": [int(r.get("rows") or 0) for r in rows],
                            "metric": "miss_rows"}],
                "spec": base_spec, "with_amount": False}
    return empty


def _run_uncached(conn, biz_date, user_id, spec, with_amount=True, archive=False, context=None):
    dataset = spec["dataset"]

    if dataset.startswith("metrics_"):
        return _metrics_series(conn, spec, dataset)
    if dataset == "trend":
        data = _trend_series(conn, spec, with_amount, user_id=user_id)
        data["spec"] = spec
        return data
    if dataset == "alerts":
        data = _alerts_payload(conn, biz_date, user_id, with_amount)
        data["spec"] = spec
        return data
    if dataset == "coverage":
        data = _coverage_series(conn, biz_date, user_id, spec)
        data["spec"] = spec
        return data
    if dataset == "labor":
        data = _labor_series(conn, biz_date, user_id, spec, archive, with_amount)
        data["spec"] = spec
        return data
    if dataset == "labor_hour":
        data = _labor_hour_series(conn, biz_date, user_id, spec, archive)
        data["spec"] = spec
        return data
    if dataset in ("labor_summary", "labor_summary_period", "labor_summary_daily",
                   "labor_summary_person"):
        data = _summary_series(conn, biz_date, user_id, spec, context, with_amount)
        data["spec"] = spec
        return data
    if dataset == "erp_detail":
        data = _erp_detail_payload(conn, biz_date, user_id, spec)
        data["spec"] = spec
        return data
    if dataset == "battery":
        data = _battery_payload(conn, biz_date, with_amount)
        data["spec"] = spec
        return data
    if dataset == "overdue":
        data = _overdue_payload(conn, biz_date, user_id, with_amount)
        data["spec"] = spec
        return data

    sql, params, metrics = _aggregate_sql(conn, biz_date, user_id, spec, with_amount)
    rows = conn.execute(sql, params).fetchall()

    categories = [str(r["label"]) if r["label"] is not None else "未映射" for r in rows]
    if spec["dimension"] == "zone":
        zmap = _zone_names(conn)
        categories = [_zone_value(item, zmap) for item in categories]
    series = []
    for m in metrics:
        values = [_format_value(m, r[m]) for r in rows]
        series.append({"name": METRIC_META[m]["label"], "values": values, "metric": m})

    return {
        "kind": "series",
        "dataset": dataset,
        "dimension": spec["dimension"],
        "categories": categories,
        "series": series,
        "spec": spec,
        "with_amount": with_amount,
    }


def single_value(conn, biz_date, user_id, spec, with_amount=True, archive=False, context=None,
                 scope=None):
    """KPI 组件：单一聚合值（带缓存，按仓库范围/账号隔离，按 TTL 刷新）。"""
    spec = normalize_spec(spec)
    key = _cache_key("kpi", biz_date, user_id, spec, with_amount, archive,
                     None, context, scope=scope)
    db_file = _db_file_of(conn)
    bg_scope = scope
    if db_file and bg_scope is None:
        codes = _scope_warehouse_codes(conn)
        bg_scope = "all" if codes is None else ("codes:" + ",".join(sorted(codes)))
    bg_compute = (
        (lambda: _run_in_bg_conn(
            db_file, bg_scope, user_id,
            lambda c: _single_value_uncached(c, biz_date, user_id, spec, with_amount, archive, context),
        ))
        if db_file else None
    )
    use_l2 = bool(db_file) and scope is not None and not archive
    return _cache_compute(
        key,
        lambda: _single_value_uncached(conn, biz_date, user_id, spec, with_amount, archive, context),
        bg_compute=bg_compute,
        use_l2=use_l2,
        version=_data_version_of(conn),
    )


def _single_value_uncached(conn, biz_date, user_id, spec, with_amount=True, archive=False,
                           context=None):
    dataset = spec["dataset"]
    metric = spec["metrics"][0]
    unit = METRIC_META.get(metric, {}).get("unit", "")
    if with_amount:
        pass
    elif METRIC_META.get(metric, {}).get("kind") == "money":
        allowed = [m for m in spec["metrics"] if METRIC_META.get(m, {}).get("kind") != "money"]
        metric = allowed[0] if allowed else "rows"

    if dataset == "alerts":
        data = rules.progress(conn, biz_date, user_id, with_amount)
        return {"value": len(data["alerts"]), "metric": "alerts", "label": "预警订单组", "unit": "个"}
    if dataset == "erp_detail":
        detail = rules.erp_detail(conn, biz_date, user_id,
                                  (spec.get("filter") or {}).get("erp_status") or "failed", True, limit=1)
        return {"value": detail.get("total", 0), "metric": "erp_groups", "label": "订单组数", "unit": "组"}
    if dataset == "trend":
        data = _trend_series(conn, dict(spec, metrics=[metric]), with_amount, user_id=user_id)
        series = data["series"][0]["values"] if data["series"] else [0]
        return {"value": series[-1] if series else 0, "metric": metric,
                "label": METRIC_META[metric]["label"], "unit": METRIC_META[metric].get("unit", "")}
    if dataset == "coverage":
        cov = rules.coverage(conn, biz_date, user_id)
        values = {
            "rows": cov["today"]["lines"],
            "amount": cov["today"]["amount"],
            # 今日“已登记”只算当天已登记波次，不能把其它日期的已登记行算进来
            "registered_lines": cov["registered_today"]["lines"],
            "registered_amount": cov["registered_today"]["amount"],
            "unregistered_lines": cov["unregistered"]["lines"],
            "unregistered_amount": cov["unregistered"]["amount"],
            "coverage_rate": cov["coverage_rate"],
        }
        return {"value": _format_value(metric, values.get(metric, 0)), "metric": metric,
                "label": METRIC_META[metric]["label"], "unit": METRIC_META[metric].get("unit", "")}
    if dataset == "labor":
        data = _labor_payload(conn, biz_date, user_id, archive)
        totals = data["totals"]
        values = {
            "workers": totals.get("people"),
            "rows": totals.get("rows"),
            "pick_people": totals.get("pick_people"),
            "check_people": totals.get("check_people"),
            "pick_rows": totals.get("pick_rows"),
            "check_rows": totals.get("check_rows"),
            "pick_hours": totals.get("pick_hours"),
            "check_hours": totals.get("check_hours"),
            "receive_people": totals.get("receive_people"),
            "putaway_people": totals.get("putaway_people"),
            "receive_rows": totals.get("receive_rows"),
            "putaway_rows": totals.get("putaway_rows"),
            "receive_hours": totals.get("receive_hours"),
            "putaway_hours": totals.get("putaway_hours"),
            "receive_rate": totals.get("receive_rate"),
            "putaway_rate": totals.get("putaway_rate"),
            "hours": totals.get("hours_total"),
            "pick_rate": totals.get("pick_rate"),
            "check_rate": totals.get("check_rate"),
            "pick_amount": totals.get("pick_amount"),
            "check_amount": totals.get("check_amount"),
            "receive_amount": totals.get("receive_amount"),
            "putaway_amount": totals.get("putaway_amount"),
            "pick_check_amount": totals.get("pick_check_amount"),
            "amount": totals.get("amount"),
        }
        if METRIC_META.get(metric, {}).get("kind") == "money" and not with_amount:
            values[metric] = None
        return {"value": values.get(metric), "metric": metric,
                "label": METRIC_META[metric]["label"], "unit": METRIC_META[metric].get("unit", "")}
    if dataset == "labor_summary":
        data = _summary_payload(conn, biz_date, user_id, context, with_amount)
        value = _summary_group_value(data, metric, with_amount) if data.get("configured") else None
        prev_value = (
            _summary_prev_group_value(data, metric, with_amount)
            if data.get("configured") else None
        )
        return {"value": value, "prev_value": prev_value, "metric": metric,
                "label": METRIC_META[metric]["label"],
                "unit": METRIC_META[metric].get("unit", "")}
    if dataset == "labor_hour":
        rows = _labor_payload(conn, biz_date, user_id, archive).get("hourly") or []
        total = sum(int(row.get(metric) or 0) for row in rows)
        return {"value": total, "metric": metric, "label": METRIC_META[metric]["label"], "unit": METRIC_META[metric].get("unit", "")}

    if dataset == "lines":
        if not archive:
            from backend.domain import rollup

            fast_value = rollup.ship_line_total(conn, biz_date, metric, spec["filter"])
            if fast_value is not None:
                return {"value": _format_value(metric, fast_value), "metric": metric,
                        "label": METRIC_META[metric]["label"],
                        "unit": METRIC_META[metric].get("unit", "")}
        base, params = rules.lines_sql(conn, biz_date, user_id, spec["filter"])
        expr = _line_metric_sql(metric)
    else:
        base, params = rules.groups_sql(conn, biz_date, user_id, spec["filter"])
        expr = _group_metric_sql(metric)
    row = conn.execute("SELECT COALESCE(%s,0) AS v FROM (%s) f" % (expr, base), params).fetchone()
    value = row["v"] if row else 0
    data = {"value": _format_value(metric, value), "metric": metric,
            "label": METRIC_META[metric]["label"], "unit": METRIC_META[metric].get("unit", "")}
    if dataset == "orders" and metric in ("picked_rate", "checked_rate"):
        eta = rules.completion_eta(
            conn, biz_date, user_id,
            "pick" if metric == "picked_rate" else "check",
            spec.get("filter"),
        )
        if eta:
            data["eta"] = eta["eta"]
            data["eta_remaining"] = eta["remaining"]
    return data
