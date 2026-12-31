# -*- coding: utf-8 -*-
"""核心看板：元信息、总览、单量、订单组查询、数据源与扫描"""

from backend.archives import archive
from backend.archives import archive_refresh
from backend.core import db
from backend.core import perms
from backend.core import warehouses
from backend.collect import ingest
import json
import os
from backend.domain import rules
from backend.archives import outbound_archive
from backend.archives import outbound_ship
from backend.archives import source_archive
import traceback
from collections import OrderedDict
import threading

from api.runtime import CONFIG, HUB, ApiError, log_line
import time

# shell 元信息（版本/日期/站点标题/区域名…）每次导航都拉一遍，且要跑十几条
# 小查询。按「业务日 + 用户权限 + 仓库范围」缓存 30 秒：真实版本号每次仍从库里
# 现取并覆盖返回，versions 也在缓存外现算；不再因后台落账推进全局版本就整体失效。
# 元信息里的重查询部分（biz_dates / data_range 全表扫、outbound_updated_at 取
# MAX(updated_at)、归档日期、区域名）按「业务日 + 仓库范围」另行缓存 30 秒，
# 同一分公司/总部的多个账号共享同一份，避免每个页面加载都重算。
_META_DATA_TTL = 30.0
_META_TTL = 30.0
# 多 scope 各留一份，不同分公司/选中仓/权限组合不再互相清空；容量有界，
# 超出按 LRU 淘汰最久未使用的条目，避免多仓长期运行后无界增长。
_META_CACHE_MAX = 256
_META_DATA_CACHE_MAX = 128
_META_CACHE = OrderedDict()  # type: OrderedDict
_META_DATA_CACHE = OrderedDict()  # type: OrderedDict
_META_CACHE_LOCK = threading.Lock()
_META_DATA_CACHE_LOCK = threading.Lock()


def _meta_cache_get(cache, lock, key, ttl):
    """读取未过期条目并标记为最近使用；过期条目顺带删除。"""
    now = time.monotonic()
    with lock:
        cached = cache.get(key)
        if not cached:
            return None
        if now - cached[0] >= ttl:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return cached[1]


def _meta_cache_put(cache, lock, key, value, max_entries):
    """写入并标记为最近使用；超出容量淘汰最久未使用的条目（LRU）。"""
    with lock:
        cache.pop(key, None)
        cache[key] = (time.monotonic(), value)
        while len(cache) > max_entries:
            cache.popitem(last=False)


def _meta_scope_key(conn, user, perms_set):
    """元信息缓存用的仓库范围键：总部=("hq",)，普通账号=("branch", 可见仓编码元组)。"""
    selected = str((user or {}).get("selected_warehouse") or "").strip() if isinstance(user, dict) else ""
    if selected:
        return ("warehouse", selected)
    uid = user.get("id") if isinstance(user, dict) else None
    if uid is not None:
        if warehouses.is_hq_user(conn, uid):
            return ("hq",)
    elif "scope.all_warehouses" in perms_set or "action.users.manage" in perms_set:
        return ("hq",)
    try:
        codes = warehouses.effective_warehouse_codes(conn, user)
    except Exception:  # noqa: BLE001 - 范围算不出来时按无仓处理（fail closed）
        codes = []
    return ("branch", tuple(sorted(codes)))


def _ship_applied_at(conn, scope_key):
    """最近一次发运批次落账时间（apply 时写 meta；无变化批次也推进），按仓库范围取最大。"""
    if scope_key[0] == "hq":
        return db.get_meta(conn, "ship_applied_at", "") or ""
    codes = (scope_key[1],) if scope_key[0] == "warehouse" else scope_key[1]
    best = ""
    for code in codes:
        value = db.get_meta(conn, "ship_applied_at:" + code, "") or ""
        if value > best:
            best = value
    return best


def _meta_data(conn, version, today, scope_key):
    """按「业务日 + 仓库范围」缓存的元信息重查询部分（版本在响应层覆盖）。"""
    key = (today, scope_key)
    cached = _meta_cache_get(_META_DATA_CACHE, _META_DATA_CACHE_LOCK, key, _META_DATA_TTL)
    if cached is not None:
        return cached
    rows = conn.execute("SELECT COUNT(*) AS c FROM source_files").fetchone()
    ship_time = outbound_ship.latest_updated(conn) or ""
    applied = _ship_applied_at(conn, scope_key)
    if applied > ship_time:
        ship_time = applied
    data = {
        "version": version,
        "biz_dates": rules.biz_dates(conn),
        "default_biz_date": rules.default_biz_date(conn),
        "today": today,
        # 侧栏「出库数据更新」：优先取发运账本最近一次落账时间（含无变化批次的核对）；
        # 尚未接入 DM 发运数据时回退到旧出库归档时间。
        "outbound_updated_at": ship_time or outbound_archive.latest_updated(conn),
        "data_range": rules.data_range(conn),
        "archived_dates": [x["biz_date"] for x in archive.list_dates(conn)],
        "zone_names": rules.zone_name_map(conn),
        "files": rows["c"] or 0,
    }
    _meta_cache_put(_META_DATA_CACHE, _META_DATA_CACHE_LOCK, key, data, _META_DATA_CACHE_MAX)
    return data


class CoreMixin:

    def api_meta(self, _match, _query):
        return self.json_out(self._meta_payload())

    def _meta_payload(self):
        # 只要拥有任一页面权限，就能加载 shell 元信息；避免只授权单页的账号被 403。
        self.require(*[code for code in perms.PERM_CODES if code.startswith("page.")])
        version = db.get_version(self.conn)
        today = db.today_str()
        scope_key = _meta_scope_key(self.conn, self.user, self.perms)
        key = (today, tuple(sorted(self.perms)), scope_key)
        cached = _meta_cache_get(_META_CACHE, _META_CACHE_LOCK, key, _META_TTL)
        if cached is not None:
            return cached
        payload = dict(_meta_data(self.conn, version, today, scope_key))
        payload["version"] = version
        try:
            if scope_key[0] == "hq":
                codes = [row["code"] for row in warehouses.list_warehouses(self.conn)]
            elif scope_key[0] == "warehouse":
                # 选项仍要给出当前账号可见的全部启用仓，只是数据已收窄到所选仓。
                base_user = {k: v for k, v in self.user.items() if k != "selected_warehouse"}
                codes = warehouses.effective_warehouse_codes(self.conn, base_user)
            else:
                codes = list(scope_key[1])
            payload["versions"] = db.warehouse_versions(self.conn, codes)
        except Exception:  # noqa: BLE001 - 元信息不因版本表缺失而失败
            payload["versions"] = {}
        try:
            # 前端"按仓库切换"的选项来源：只返回当前账号可见的仓（总部=全部；普通账号=所属分公司启用仓）
            visible = set(codes)
            payload["warehouses"] = [
                {"code": item["code"], "name": item.get("name") or item["code"],
                 "enabled": bool(item.get("enabled"))}
                for item in warehouses.list_warehouses(self.conn)
                if item["code"] in visible
            ]
        except Exception:  # noqa: BLE001 - 元信息不因仓库表缺失而失败
            payload["warehouses"] = []
        payload.update({
            "site_title": CONFIG.get("site_title"),
            "cutoff": CONFIG.get("cutoff_time", "16:00"),
            "last_scan": db.get_meta(self.conn, "last_scan_at", ""),
            "source_dirs": ingest.resolve_dirs(CONFIG),
            "scan_sec": CONFIG.get("scan_sec", 60),
            "permissions": sorted(self.perms),
        })
        _meta_cache_put(_META_CACHE, _META_CACHE_LOCK, key, payload, _META_CACHE_MAX)
        return payload

    def api_overview(self, _match, query):
        self.require("page.overview")
        date = self.biz_date(query)
        self.json_out(rules.overview(self.conn, date, self.user["id"], self.with_amount()))

    def api_volume(self, _match, query):
        self.require("page.volume")
        date = self.biz_date(query)
        period = (query.get("period") or ["today"])[0].strip()
        self.json_out(rules.volume_period(self.conn, date, period, self.user["id"], self.with_amount()))

    def api_orders(self, _match, query):
        self.require("page.volume")
        date = self.biz_date(query)
        self.json_out(
            rules.orders_page(
                self.conn, date, self.user["id"], self.with_amount(),
                q=(query.get("q") or [""])[0],
                route=(query.get("route") or [""])[0],
                zone=(query.get("zone") or [""])[0],
                page=(query.get("page") or ["1"])[0],
                size=(query.get("size") or ["50"])[0],
            )
        )

    def api_summary(self, _match, query):
        """单量表同口径交叉表：承运商/线路 × 库区。"""
        self.require("page.volume")
        self.require("action.export")
        date = self.biz_date(query)
        self.json_out(rules.summary_matrix(self.conn, date, self.user["id"], self.with_amount()))

    def api_zones(self, _match, _query):
        self.require("page.sources")
        mapping = rules.zone_name_map(self.conn)
        rows = self.conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(zone),''),'') AS zone, COUNT(*) AS rows "
            "FROM ship_lines GROUP BY COALESCE(NULLIF(TRIM(zone),''),'') "
            "ORDER BY rows DESC"
        ).fetchall()
        zones = [
            {"zone": row["zone"], "rows": row["rows"], "name": mapping.get(row["zone"], "")}
            for row in rows if row["zone"]
        ]
        known = {item["zone"] for item in zones}
        for zone, name in mapping.items():
            if zone not in known:
                zones.append({"zone": zone, "rows": 0, "name": name})
        zones.sort(key=lambda item: (-item["rows"], item["zone"]))
        self.json_out({
            "zones": zones,
            "can_edit": "action.dealers.manage" in self.perms,
        })

    def api_zones_save(self, _match, _query):
        self.require("action.dealers.manage")
        body = self.read_json()
        items = body.get("zones")
        if isinstance(items, dict):
            items = [{"zone": key, "name": value} for key, value in items.items()]
        if not isinstance(items, list):
            raise ApiError(400, "库区名称格式不正确")
        cleaned = []
        for item in items:
            if not isinstance(item, dict):
                continue
            zone = str(item.get("zone") or "").strip()
            name = str(item.get("name") or "").strip()
            if not zone or len(zone) > 20 or len(name) > 30:
                continue
            cleaned.append((zone, name))
        from api.data_mixin import _resolve_target_warehouse

        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=body.get("warehouse_code")
        )
        with db.transaction(self.conn):
            for zone, name in cleaned:
                if name:
                    self.conn.execute(
                        "INSERT INTO zone_names(warehouse_code, zone, display_name, updated_at) "
                        "VALUES(?,?,?,?) "
                        "ON CONFLICT(warehouse_code, zone) DO UPDATE SET "
                        "display_name=excluded.display_name, updated_at=excluded.updated_at",
                        (target_wh, zone, name, db.now_str()),
                    )
                else:
                    self.conn.execute(
                        "DELETE FROM zone_names WHERE warehouse_code=? AND zone=?",
                        (target_wh, zone),
                    )
        db.bump_version(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "zone_names",
                 "", json.dumps({"warehouse_code": target_wh,
                                 "zones": {z: n for z, n in cleaned}}, ensure_ascii=False))
        self.json_out({"ok": True, "saved": len(cleaned), "warehouse_code": target_wh})

    def api_sources(self, _match, _query):
        self.require("page.sources")
        dirs = ingest.resolve_dirs(CONFIG)
        self.json_out(
            {
                "dirs": [{"path": d, "ok": os.path.isdir(d)} for d in dirs],
                # 文件台账已下线（2026-12-26）；保留空字段兼容尚未重新构建的旧前端。
                "files": [],
                "file_total": 0,
                "file_pages": 1,
                "file_page": 1,
                "file_page_size": 10,
                "last_scan": db.get_meta(self.conn, "last_scan_at", ""),
                "last_scan_error": db.get_meta(self.conn, "last_scan_error", ""),
                "scan_sec": CONFIG.get("scan_sec", 60),
                "data_range": rules.data_range(self.conn),
                # 兼容旧前端构建产物（重新构建部署前仍会读取 archived_dates.length）；
                # 前端重新构建上线后可删除本字段。
                "archived_dates": archive.list_dates(self.conn),
            }
        )

    def api_scan(self, _match, _query):
        self._wh_require_admin()
        before = db.get_version(self.conn)
        try:
            report = ingest.scan(self.conn, CONFIG, force=True, wait=True)
        except Exception as exc:  # noqa: BLE001
            db.set_meta(self.conn, "last_scan_error", "%s %s" % (db.now_str(), exc))
            log_line("手动扫描失败\n%s" % traceback.format_exc())
            raise ApiError(500, "扫描失败：%s" % exc)
        if report.get("busy"):
            self.json_out({"ok": False, "busy": True, "error": "已有一轮扫描正在进行，请稍后再试"})
            return
        db.set_meta(self.conn, "last_scan_at", db.now_str())
        db.set_meta(self.conn, "last_scan_error", "；".join(report.get("errors") or []) or "")
        try:
            report["archived"] = archive_refresh.refresh(self.conn, report, self.user)
        except Exception:  # noqa: BLE001
            log_line("自动归档失败\n%s" % traceback.format_exc())
            report["archived"] = {"orders": [], "labor": [], "orders_filled": [], "labor_filled": []}
        try:
            report["archive_cleanup"] = source_archive.cleanup(self.conn)
        except Exception:  # noqa: BLE001
            log_line("归档清理失败\n%s" % traceback.format_exc())
        report["archives"] = source_archive.summary(self.conn)
        after = db.get_version(self.conn)
        if after != before:
            HUB.broadcast(after)
        db.audit(self.conn, self.user, self.client_ip(), "scan", "", json.dumps(report, ensure_ascii=False))
        self.json_out(report)
