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
import re
from backend.domain import rules
from backend.archives import outbound_archive
from backend.archives import outbound_ship
from backend.archives import source_archive
import traceback

from api.runtime import CONFIG, HUB, ApiError, log_line
import time

# shell 元信息（版本/日期/站点标题/区域名…）每次导航都拉一遍，且要跑十几条
# 小查询。按「库版本 + 业务日 + 用户权限 + 仓库范围」缓存 10 秒：数据一变版本就变，
# 跨零点时业务日变化也会自然失效。
_META_CACHE = {}  # type: dict
# 元信息里的重查询部分（biz_dates / data_range 全表扫、outbound_updated_at 取
# MAX(updated_at)、归档日期、区域名）按「库版本 + 业务日 + 仓库范围」另行缓存 30 秒，
# 同一分公司/总部的多个账号共享同一份，避免每个页面加载都重算。
_META_DATA_CACHE = {}  # type: dict
_META_DATA_TTL = 30.0


def _meta_scope_key(conn, user, perms_set):
    """元信息缓存用的仓库范围键：总部=("hq",)，普通账号=("branch", 可见仓编码元组)。"""
    if "action.users.manage" in perms_set:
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
    best = ""
    for code in scope_key[1]:
        value = db.get_meta(conn, "ship_applied_at:" + code, "") or ""
        if value > best:
            best = value
    return best


def _meta_data(conn, version, today, scope_key):
    """按「库版本 + 业务日 + 仓库范围」缓存的元信息重查询部分。"""
    key = (version, today, scope_key)
    cached = _META_DATA_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < _META_DATA_TTL:
        return cached[1]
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
    _META_DATA_CACHE.clear()
    _META_DATA_CACHE[key] = (time.monotonic(), data)
    return data


class CoreMixin:

    def api_meta(self, _match, _query):
        # 只要拥有任一页面权限，就能加载 shell 元信息；避免只授权单页的账号被 403。
        self.require(*[code for code in perms.PERM_CODES if code.startswith("page.")])
        version = db.get_version(self.conn)
        today = db.today_str()
        scope_key = _meta_scope_key(self.conn, self.user, self.perms)
        key = (version, today, tuple(sorted(self.perms)), scope_key)
        cached = _META_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < 10:
            return self.json_out(cached[1])
        payload = dict(_meta_data(self.conn, version, today, scope_key))
        payload.update({
            "site_title": CONFIG.get("site_title"),
            "cutoff": CONFIG.get("cutoff_time", "16:00"),
            "last_scan": db.get_meta(self.conn, "last_scan_at", ""),
            "source_dirs": ingest.resolve_dirs(CONFIG),
            "scan_sec": CONFIG.get("scan_sec", 60),
            "permissions": sorted(self.perms),
        })
        _META_CACHE.clear()
        _META_CACHE[key] = (time.monotonic(), payload)
        return self.json_out(payload)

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
        with db.transaction(self.conn):
            for zone, name in cleaned:
                if name:
                    self.conn.execute(
                        "INSERT INTO zone_names(zone, display_name, updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(zone) DO UPDATE SET display_name=excluded.display_name, "
                        "updated_at=excluded.updated_at",
                        (zone, name, db.now_str()),
                    )
                else:
                    self.conn.execute("DELETE FROM zone_names WHERE zone=?", (zone,))
        db.bump_version(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "zone_names",
                 "", json.dumps({z: n for z, n in cleaned}, ensure_ascii=False))
        self.json_out({"ok": True, "saved": len(cleaned)})

    def api_sources(self, _match, query):
        self.require("page.sources")
        try:
            file_page = max(1, int((query.get("file_page") or ["1"])[0]))
        except ValueError:
            file_page = 1
        try:
            file_page_size = max(1, min(50, int((query.get("file_page_size") or ["10"])[0])))
        except ValueError:
            file_page_size = 10
        group_files = (query.get("file_group") or ["0"])[0] == "1"
        all_files = []
        for r in self.conn.execute("SELECT * FROM source_files ORDER BY imported_at DESC, id DESC"):
            item = {
                "id": r["id"],
                "name": r["name"],
                "kind": r["kind"],
                "rows": r["rows"],
                "status": r["status"],
                "error": r["error"],
                "imported_at": r["imported_at"],
                "size": r["size"],
                "biz_dates": (r["biz_dates"] or "").strip(),
                "exists": os.path.isfile(r["path"] or ""),
                "logical_key": source_archive.logical_file_key(r["name"] or ""),
            }
            rdate = re.search(r"(\d{4}-\d{2}-\d{2})", item["name"] or "")
            item["content_date_mismatch"] = bool(
                rdate and item["biz_dates"] and rdate.group(1) not in
                [x.strip() for x in item["biz_dates"].split(",") if x.strip()]
            )
            all_files.append(item)
        if group_files:
            grouped = {}
            for item in all_files:
                key = item["logical_key"]
                if key not in grouped:
                    grouped[key] = dict(item, versions=1)
                else:
                    grouped[key]["versions"] = grouped[key].get("versions", 1) + 1
            file_total = len(grouped)
            files = list(grouped.values())
        else:
            file_total = len(all_files)
            files = all_files
        file_pages = max(1, (file_total + file_page_size - 1) // file_page_size)
        file_page = min(file_page, file_pages)
        start = (file_page - 1) * file_page_size
        files = files[start : start + file_page_size]
        dirs = ingest.resolve_dirs(CONFIG)
        unmapped = self._unmapped_dealers()
        self.json_out(
            {
                "dirs": [{"path": d, "ok": os.path.isdir(d)} for d in dirs],
                "files": files,
                "file_total": file_total,
                "file_pages": file_pages,
                "file_page": file_page,
                "file_page_size": file_page_size,
                "last_scan": db.get_meta(self.conn, "last_scan_at", ""),
                "last_scan_error": db.get_meta(self.conn, "last_scan_error", ""),
                "scan_sec": CONFIG.get("scan_sec", 60),
                "unmapped": unmapped[:200],
                "unmapped_count": len(unmapped),
                "data_range": rules.data_range(self.conn),
                "archived_dates": archive.list_dates(self.conn),
            }
        )

    def api_scan(self, _match, _query):
        self.require("action.scan")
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
