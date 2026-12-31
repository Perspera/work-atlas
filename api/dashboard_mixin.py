# -*- coding: utf-8 -*-
"""看板总台、页面布局、组件取数、大屏"""

from backend.domain import alerts
from backend.core import auth
from backend.core import db
from backend.core import warehouses
import json
import re
import time
from backend.domain import rules
from backend.core import templates
from backend.domain import screen_config
from backend.domain import widgets

from api.boards_init import (
    PAGE_TEMPLATES,
    ensure_default_dashboards,
    ensure_page_dashboards,
    ensure_user_dashboards,
)
from api.runtime import CONFIG, HUB, ApiError, log_line


# ---------------------------------------------------------------- 布局 / 外观校验
# 布局会渲染给所有有权限的人，appearance 里的颜色会进内联样式，
# 因此和前端一样做一次白名单收敛：非法值直接丢弃，不整单报错。
_APPEARANCE_VARIANTS = ("card", "plain", "accent", "soft", "stripe", "tint")
_APPEARANCE_ALIGNS = ("center", "left")
_APPEARANCE_SIZES = {
    "baseSize": (9, 24), "titleSize": (10, 28), "valueSize": (16, 72),
    "subSize": (8, 24), "etaSize": (8, 24),
}
_APPEARANCE_COLORS = (
    "titleColor", "textColor", "valueColor", "subColor", "etaColor", "background", "accent",
)
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_WIDGET_TYPES = (
    "kpi", "bar", "line", "pie", "funnel", "table", "detail", "alert", "progress", "text",
    "cards", "inbound",
)
_INBOUND_BLOCKS = {item["block"]: item for item in templates.INBOUND_BLOCKS}


def _clean_appearance(raw):
    """只保留已知键 + 合法颜色/字号；后端不认的键一律丢弃。"""
    if not isinstance(raw, dict):
        return None
    clean = {}
    variant = str(raw.get("variant") or "").strip().lower()
    if variant in _APPEARANCE_VARIANTS and variant != "card":
        clean["variant"] = variant
    align = str(raw.get("align") or "").strip().lower()
    if align in _APPEARANCE_ALIGNS:
        clean["align"] = align
    for key, (low, high) in _APPEARANCE_SIZES.items():
        value = raw.get(key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            px = int(value)
        except (TypeError, ValueError):
            continue
        if low <= px <= high:
            clean[key] = px
    for key in _APPEARANCE_COLORS:
        value = str(raw.get(key) or "").strip()
        if _HEX_COLOR.match(value):
            clean[key] = value.lower()
    if raw.get("hideHead") is True:
        clean["hideHead"] = True
    return clean or None


class DashboardMixin:

    def _dash_wh(self, explicit=None):
        """当前看板/大屏操作对应的仓库：显式参数 > 已选仓库 > 唯一可见仓 > 默认仓。"""
        code = str(explicit or "").strip()
        if not code and isinstance(self.user, dict):
            code = str(self.user.get("selected_warehouse") or "").strip()
        if code:
            return code
        try:
            codes = warehouses.effective_warehouse_codes(self.conn, self.user)
        except Exception:  # noqa: BLE001 - 极简测试库可能没有仓库配置表
            codes = []
        if codes:
            return codes[0]
        return "WMWHSE1"

    def api_dashboards(self, _match, _query):
        self.require("page.dashboard")
        wh = self._dash_wh()
        ensure_default_dashboards(self.conn, wh)
        ensure_user_dashboards(self.conn, self.user["id"], wh)
        rows = self.conn.execute(
            "SELECT * FROM dashboards WHERE page_key IS NULL AND warehouse_code=? "
            "AND (owner_user_id IS NULL OR owner_user_id=?) "
            "ORDER BY (owner_user_id IS NULL) ASC, id",
            (wh, self.user["id"]),
        ).fetchall()
        self.json_out(
            {
                "rows": [
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "owner_user_id": r["owner_user_id"],
                        "visibility": r["visibility"],
                        "is_default": r["is_default"],
                        "version": r["version"],
                        "updated_at": r["updated_at"],
                        "layout": json.loads(r["layout_json"] or '{"widgets":[]}'),
                        "editable": r["owner_user_id"] == self.user["id"],
                    }
                    for r in rows
                ]
            }
        )

    def api_dashboard_create(self, _match, _query):
        self.require("action.dashboard.edit")
        body = self.read_json()
        name = (body.get("name") or "我的看板").strip()[:40]
        # 新建时也要走同一套校验/清洗，别让未清洗的 appearance 直接落库
        layout = self._validate_layout(body.get("layout") or {"widgets": []}, limit=60)
        wh = self._dash_wh(body.get("warehouse_code"))
        cur = self.conn.execute(
            "INSERT INTO dashboards(name, owner_user_id, visibility, is_default, layout_json, "
            "version, updated_at, warehouse_code) VALUES(?,?,'private',0,?,1,?,?)",
            (name, self.user["id"], json.dumps(layout, ensure_ascii=False), db.now_str(), wh),
        )
        db.audit(self.conn, self.user, self.client_ip(), "dashboard.create", name, "wh=%s" % wh)
        self.json_out({"ok": True, "id": cur.lastrowid})

    def api_dashboard_update(self, match, _query):
        self.require("action.dashboard.edit")
        did = int(match.group(1))
        row = self.conn.execute("SELECT * FROM dashboards WHERE id=?", (did,)).fetchone()
        if not row:
            raise ApiError(404, "看板不存在")
        if row["owner_user_id"] != self.user["id"]:
            raise ApiError(403, "只能修改自己的看板")
        if not warehouses.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权修改其他仓库的看板")
        body = self.read_json()
        layout = body.get("layout")
        if layout is not None:
            layout = self._validate_layout(layout, limit=60)
            layout_json = json.dumps(layout, ensure_ascii=False)
            self.conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, name=?, updated_at=? WHERE id=?",
                (layout_json, (body.get("name") or row["name"])[:40], db.now_str(), did),
            )
        elif body.get("name"):
            self.conn.execute(
                "UPDATE dashboards SET name=?, version=version+1, updated_at=? WHERE id=?",
                (body["name"][:40], db.now_str(), did),
            )
        db.audit(self.conn, self.user, self.client_ip(), "dashboard.update", row["name"], "")
        self.json_out({"ok": True})

    def api_dashboard_publish(self, match, _query):
        self.require("action.dashboard.publish")
        did = int(match.group(1))
        row = self.conn.execute("SELECT * FROM dashboards WHERE id=?", (did,)).fetchone()
        if not row:
            raise ApiError(404, "看板不存在")
        if row["owner_user_id"] != self.user["id"] and not auth.is_admin(self.conn, self.user["id"]):
            raise ApiError(403, "只能发布自己的看板")
        if not warehouses.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权发布其他仓库的看板")
        wh = row["warehouse_code"] or "WMWHSE1"
        exists = self.conn.execute(
            "SELECT id FROM dashboards WHERE owner_user_id IS NULL AND name=? AND warehouse_code=?",
            (row["name"], wh),
        ).fetchone()
        if exists:
            self.conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (row["layout_json"], db.now_str(), exists["id"]),
            )
            target = exists["id"]
        else:
            cur = self.conn.execute(
                "INSERT INTO dashboards(name, owner_user_id, visibility, is_default, layout_json, "
                "version, updated_at, warehouse_code) VALUES(?,NULL,'shared',0,?,1,?,?)",
                (row["name"] + "（公共）", row["layout_json"], db.now_str(), wh),
            )
            target = cur.lastrowid
        db.audit(self.conn, self.user, self.client_ip(), "dashboard.publish", row["name"], "->%s" % target)
        self.json_out({"ok": True, "id": target})

    def api_dashboard_delete(self, match, _query):
        self.require("action.dashboard.edit")
        did = int(match.group(1))
        row = self.conn.execute("SELECT * FROM dashboards WHERE id=?", (did,)).fetchone()
        if not row:
            raise ApiError(404, "看板不存在")
        if row["owner_user_id"] != self.user["id"]:
            raise ApiError(403, "只能删除自己的看板")
        if not warehouses.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权删除其他仓库的看板")
        count = self.conn.execute(
            "SELECT COUNT(*) AS c FROM dashboards WHERE owner_user_id=? AND page_key IS NULL "
            "AND warehouse_code=?",
            (self.user["id"], row["warehouse_code"] or "WMWHSE1"),
        ).fetchone()["c"]
        if (count or 0) <= 1:
            raise ApiError(400, "至少保留一个看板")
        self.conn.execute("DELETE FROM dashboards WHERE id=?", (did,))
        db.audit(self.conn, self.user, self.client_ip(), "dashboard.delete", row["name"], "")
        self.json_out({"ok": True})

    def api_dashboard_get(self, match, _query):
        self.require("page.dashboard")
        did = int(match.group(1))
        row = self.conn.execute("SELECT * FROM dashboards WHERE id=?", (did,)).fetchone()
        if not row:
            raise ApiError(404, "看板不存在")
        if row["owner_user_id"] not in (None, self.user["id"]):
            raise ApiError(403, "无权查看该看板")
        if not warehouses.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权查看该仓库的看板")
        self.json_out(
            {
                "id": row["id"],
                "name": row["name"],
                "owner_user_id": row["owner_user_id"],
                "visibility": row["visibility"],
                "version": row["version"],
                "updated_at": row["updated_at"],
                "layout": self._layout_of(row),
                "editable": row["owner_user_id"] == self.user["id"],
                "can_publish": "action.dashboard.publish" in self.perms,
            }
        )

    def api_pages(self, _match, _query):
        self.require("page.overview", "page.volume", "page.labor", "page.inbound", "page.dashboard")
        wh = self._dash_wh()
        ensure_page_dashboards(self.conn, wh)
        rows = []
        for item in templates.PAGE_TEMPLATES:
            if templates.page_perm(item["key"]) not in self.perms:
                continue
            public = self._page_row(item["key"], warehouse_code=wh)
            personal = self._page_row(item["key"], self.user["id"], warehouse_code=wh)
            rows.append(
                {
                    "key": item["key"],
                    "name": item["name"],
                    "public_version": public["version"] if public else 0,
                    "public_updated_at": public["updated_at"] if public else None,
                    "personal_version": personal["version"] if personal else 0,
                    "personal_updated_at": personal["updated_at"] if personal else None,
                    "source": "personal" if personal else "public",
                }
            )
        self.json_out({"rows": rows})

    def api_page_get(self, match, _query):
        return self.json_out(self._page_payload(match.group(1)))

    def _page_payload(self, key):
        if key not in PAGE_TEMPLATES:
            raise ApiError(404, "页面不存在")
        self.require(templates.page_perm(key))
        wh = self._dash_wh()
        ensure_page_dashboards(self.conn, wh)
        public = self._page_row(key, warehouse_code=wh)
        personal = self._page_row(key, self.user["id"], warehouse_code=wh)
        source = personal or public
        if not source:
            raise ApiError(404, "该页面还没有默认看板")
        try:
            layout = json.loads(source["layout_json"] or '{"widgets":[]}')
        except ValueError:
            layout = {"widgets": []}
        return {
            "key": key,
            "name": source["name"],
            "layout": layout,
            "source": "personal" if personal else "public",
            "public_version": public["version"] if public else 0,
            "public_updated_at": public["updated_at"] if public else None,
            "public_name": public["name"] if public else None,
            "personal_version": personal["version"] if personal else 0,
            "personal_updated_at": personal["updated_at"] if personal else None,
            "can_edit": "action.dashboard.edit" in self.perms,
            "can_publish": "action.dashboard.publish" in self.perms,
        }

    def api_page_save(self, match, _query):
        key = match.group(1)
        if key not in PAGE_TEMPLATES:
            raise ApiError(404, "页面不存在")
        self.require("action.dashboard.edit")
        body = self.read_json()
        target = (body.get("target") or "personal").lower()
        layout = self._validate_layout(body.get("layout") or {})
        layout_json = json.dumps(layout, ensure_ascii=False)
        wh = self._dash_wh(body.get("warehouse_code"))
        personal_synced = False
        if target == "public":
            if "action.dashboard.publish" not in self.perms:
                raise ApiError(403, "没有发布公共默认的权限")
            row = self._page_row(key, warehouse_code=wh)
            if not row:
                raise ApiError(404, "公共默认不存在")
            name = (body.get("name") or row["name"])[:40]
            self.conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, name=?, updated_at=? WHERE id=?",
                (layout_json, name, db.now_str(), row["id"]),
            )
            # 发布者自己若已有一份「我的布局」，它也优先于公共版；
            # 不同步的话，发布者会一直看到旧界面，误以为「发布没生效」。
            if body.get("sync_personal", True) is not False:
                personal = self._page_row(key, self.user["id"], warehouse_code=wh)
                if personal:
                    self.conn.execute(
                        "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                        (layout_json, db.now_str(), personal["id"]),
                    )
                else:
                    self.conn.execute(
                        "INSERT INTO dashboards(name, owner_user_id, visibility, is_default, layout_json, "
                        "version, updated_at, page_key, warehouse_code) VALUES(?,?,'private',0,?,1,?,?,?)",
                        (name, self.user["id"], layout_json, db.now_str(), key, wh),
                    )
                personal_synced = True
            db.audit(self.conn, self.user, self.client_ip(), "page.publish", key,
                     "v%d wh=%s" % (row["version"] + 1, wh))
        else:
            personal = self._page_row(key, self.user["id"], warehouse_code=wh)
            if personal:
                self.conn.execute(
                    "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                    (layout_json, db.now_str(), personal["id"]),
                )
            else:
                public = self._page_row(key, warehouse_code=wh)
                self.conn.execute(
                    "INSERT INTO dashboards(name, owner_user_id, visibility, is_default, layout_json, "
                    "version, updated_at, page_key, warehouse_code) VALUES(?,?,'private',0,?,1,?,?,?)",
                    ((public["name"] if public else key), self.user["id"], layout_json,
                     db.now_str(), key, wh),
                )
            db.audit(self.conn, self.user, self.client_ip(), "page.save", key, "wh=%s" % wh)
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "target": target, "personal_synced": personal_synced})

    def api_page_reset(self, match, _query):
        key = match.group(1)
        if key not in PAGE_TEMPLATES:
            raise ApiError(404, "页面不存在")
        self.require("action.dashboard.edit")
        wh = self._dash_wh()
        self.conn.execute(
            "DELETE FROM dashboards WHERE page_key=? AND owner_user_id=? AND warehouse_code=?",
            (key, self.user["id"], wh),
        )
        db.audit(self.conn, self.user, self.client_ip(), "page.reset", key, "wh=%s" % wh)
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_boards(self, _match, _query):
        self.require("page.dashboard")
        wh = self._dash_wh()
        ensure_page_dashboards(self.conn, wh)
        pages = []
        for item in templates.PAGE_TEMPLATES:
            if templates.page_perm(item["key"]) not in self.perms:
                continue
            public = self._page_row(item["key"], warehouse_code=wh)
            personal = self._page_row(item["key"], self.user["id"], warehouse_code=wh)
            effective = personal or public
            layout = self._layout_of(effective) if effective else {"widgets": []}
            pages.append(
                {
                    "kind": "page",
                    "key": item["key"],
                    "name": item["name"],
                    "source": "personal" if personal else "public",
                    "public_version": public["version"] if public else 0,
                    "public_updated_at": public["updated_at"] if public else None,
                    "personal_version": personal["version"] if personal else 0,
                    "personal_updated_at": personal["updated_at"] if personal else None,
                    "widgets": len(layout.get("widgets") or []),
                    "layout": layout,
                    "can_edit": "action.dashboard.edit" in self.perms,
                    "can_publish": "action.dashboard.publish" in self.perms,
                }
            )

        dash_rows = self.conn.execute(
            "SELECT d.*, u.username AS owner_name FROM dashboards d "
            "LEFT JOIN users u ON u.id = d.owner_user_id "
            "WHERE d.page_key IS NULL AND d.warehouse_code=? "
            "AND (d.owner_user_id IS NULL OR d.owner_user_id=?) "
            "ORDER BY (d.owner_user_id IS NULL) ASC, d.id",
            (wh, self.user["id"]),
        ).fetchall()
        dashboards = []
        for row in dash_rows:
            layout = self._layout_of(row)
            dashboards.append(
                {
                    "kind": "dashboard",
                    "id": row["id"],
                    "name": row["name"],
                    "owner_user_id": row["owner_user_id"],
                    "owner_name": row["owner_name"],
                    "visibility": row["visibility"],
                    "version": row["version"],
                    "updated_at": row["updated_at"],
                    "widgets": len(layout.get("widgets") or []),
                    "layout": layout,
                    "editable": row["owner_user_id"] == self.user["id"],
                    "is_public": row["owner_user_id"] is None,
                }
            )

        orphans = []
        if "action.users.manage" in self.perms:
            orphans = [
                dict(r)
                for r in self.conn.execute(
                    "SELECT d.id, d.name, d.owner_user_id, d.updated_at FROM dashboards d "
                    "WHERE d.owner_user_id IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM users u WHERE u.id = d.owner_user_id) ORDER BY d.id"
                )
            ]

        screen_catalog, _screen_by_id = self._screen_catalog(wh)
        self.json_out(
            {
                "pages": pages,
                "dashboards": dashboards,
                "orphans": orphans,
                "screen": self._screen_config(wh),
                "screen_catalog": screen_catalog,
                "warehouse_code": wh,
                "can_screen": "action.screen.config" in self.perms,
                "can_create": "action.dashboard.edit" in self.perms,
                "can_publish": "action.dashboard.publish" in self.perms,
            }
        )

    def api_boards_from_page(self, _match, _query):
        self.require("action.dashboard.edit")
        body = self.read_json()
        key = (body.get("key") or "").strip()
        if key not in PAGE_TEMPLATES:
            raise ApiError(404, "页面不存在")
        self.require(templates.page_perm(key))
        wh = self._dash_wh(body.get("warehouse_code"))
        public = self._page_row(key, warehouse_code=wh)
        personal = self._page_row(key, self.user["id"], warehouse_code=wh)
        source = personal or public
        if not source:
            raise ApiError(404, "该页面还没有布局")
        layout = self._layout_of(source)
        name = (body.get("name") or (source["name"] + " 副本")).strip()[:40]
        cur = self.conn.execute(
            "INSERT INTO dashboards(name, owner_user_id, visibility, is_default, layout_json, "
            "version, updated_at, warehouse_code) VALUES(?,?,'private',0,?,1,?,?)",
            (name, self.user["id"], json.dumps(layout, ensure_ascii=False), db.now_str(), wh),
        )
        db.audit(self.conn, self.user, self.client_ip(), "board.copy_from_page", key, name)
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "id": cur.lastrowid, "name": name})

    def api_boards_cleanup(self, _match, _query):
        self.require("action.users.manage")
        rows = self.conn.execute(
            "SELECT d.id FROM dashboards d WHERE d.owner_user_id IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM users u WHERE u.id = d.owner_user_id)"
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            self.conn.execute(
                "DELETE FROM dashboards WHERE id IN (%s)" % ",".join("?" * len(ids)), ids
            )
        db.audit(self.conn, self.user, self.client_ip(), "board.cleanup", "孤儿看板", str(len(ids)))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "deleted": ids})

    def api_screen(self, _match, query):
        self.require("page.screen")
        wh = self._dash_wh((query.get("warehouse_code") or [""])[0] if isinstance(query, dict) else None)
        catalog, _by_id = self._screen_catalog(wh)
        self.json_out(
            {
                "config": self._screen_config(wh),
                "available": [{"id": e["id"], "title": e["title"]} for e in catalog],
                "catalog": catalog,
                "warehouse_code": wh,
                "can_config": "action.screen.config" in self.perms,
                "title": db.get_meta(self.conn, "site_title", "单量与作业进度看板"),
            }
        )

    def api_screen_save(self, _match, _query):
        self.require("action.screen.config")
        body = self.read_json()
        wh = self._dash_wh((body or {}).get("warehouse_code"))
        catalog, by_id = self._screen_catalog(wh)
        config = screen_config.sanitize_save(
            body,
            self._screen_config(wh),
            {item_id: entry["layout"] for item_id, entry in by_id.items()},
            known_ids=set(by_id),
        )
        db.set_meta(self.conn, screen_config.meta_key(wh), json.dumps(config, ensure_ascii=False))
        hidden_total = sum(len(item["hidden"]) for item in config["items"])
        detail = "仓库=%s %d 页 / 隐藏 %d 个组件 / 声音=%s / 刷新 %ds" % (
            wh, len(config["items"]), hidden_total, config["audio"]["mode"],
            config["refresh_seconds"],
        )
        db.audit(self.conn, self.user, self.client_ip(), "screen.config", "大屏", detail)
        self.json_out({"ok": True, "config": config, "catalog": catalog, "warehouse_code": wh})

    def api_screen_data(self, _match, query):
        self.require("page.screen")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            today = db.today_str()
            registered_today = self.conn.execute(
                "SELECT 1 FROM wave_registry WHERE biz_date=? AND deleted_at IS NULL LIMIT 1", (today,)
            ).fetchone()
            dates = rules.biz_dates(self.conn)
            date = today if registered_today or not dates else dates[0]["biz_date"]
        wh = self._dash_wh((query.get("warehouse_code") or [""])[0] if isinstance(query, dict) else None)
        config = self._screen_config(wh)
        _catalog, by_id = self._screen_catalog(wh)
        items = []
        for entry in config["items"]:
            found = by_id.get(entry["id"])
            if not found:
                continue
            items.append(
                {
                    "id": entry["id"],
                    "title": found["title"],
                    "dwell": entry["dwell"],
                    "hidden": list(entry["hidden"]),
                    "period": entry["period"],
                    "offset": entry["offset"],
                    "layout": screen_config.filter_layout(found["layout"], entry["hidden"]),
                }
            )
        audio = config["audio"]
        self.json_out(
            {
                "items": items,
                "interval": config["interval"],
                "refresh_seconds": config["refresh_seconds"],
                "show_title": config["show_title"],
                "show_clock": config["show_clock"],
                "show_banner": config["show_banner"],
                "audio": audio,
                "sound": audio["mode"] != "off",
                "date": date,
                "state": alerts.screen_state(self.conn, date),
                "unread": alerts.unread_count(self.conn, self.user["id"]),
            }
        )

    def api_widget_catalog(self, _match, _query):
        self.require("page.dashboard", "page.overview", "page.volume", "page.labor", "page.inbound")
        layout_by_block = {
            str(item.get("spec", {}).get("block")): item for item in templates.PAGE_INBOUND
        }
        inbound_presets = []
        for block in templates.INBOUND_BLOCKS:
            widget = layout_by_block.get(block["block"]) or {}
            inbound_presets.append({
                "key": "inbound-%s" % block["block"],
                "group": "入库总览",
                "title": block["title"],
                "desc": block["desc"],
                "type": "inbound",
                "spec": {"block": block["block"]},
                "w": int(widget.get("w") or (3 if block.get("kpi") else 6)),
                "h": int(widget.get("h") or (3 if block.get("kpi") else 6)),
            })
        self.json_out(
            {
                "datasets": [
                    {"key": key, "title": value["title"], "dims": value["dims"]}
                    for key, value in widgets.DATASETS.items()
                ],
                "dataset_metrics": {
                    key: list(metrics) for key, metrics in widgets.DATASET_METRICS.items()
                },
                "dim_labels": rules.DIM_LABEL,
                "metric_meta": widgets.METRIC_META,
                "dataset_ui": widgets.DATASET_UI,
                "presets": list(widgets.PRESETS) + inbound_presets,
                "filters": list(rules.FILTERABLE),
                "widget_permissions": sorted(p for p in self.perms if p.startswith("widget.")),
                "with_amount": self.with_amount(),
                "cutoff": CONFIG.get("cutoff_time", "16:00"),
            }
        )

    def _widget_cache_scope(self):
        """当前请求可共享的组件缓存范围；失败时返回 None（退回按账号隔离）。"""
        try:
            return warehouses.cache_scope_key(self.conn, self.user)
        except Exception:  # noqa: BLE001 - 范围指纹失败不能影响取数本身
            return None

    def _widget_calc(self, body, memo=None):
        """计算单个组件数据（POST /api/widget 与 /api/widgets/batch 共用）。"""
        widget_type = body.get("widget_type") or "bar"
        if widget_type == "inbound":
            self.require("page.inbound")
            spec = body.get("spec") or {}
            block = str(spec.get("block") or "").strip() if isinstance(spec, dict) else ""
            if block not in _INBOUND_BLOCKS:
                raise ApiError(400, "未知入库组件")
            return {"kind": "inbound", "block": block}
        if widget_type not in (
            "kpi", "bar", "line", "pie", "funnel", "table", "detail", "alert", "progress", "text", "cards"
        ):
            raise ApiError(400, "未知组件类型")
        self.require("widget." + ("table" if widget_type == "cards" else widget_type))
        date = body.get("date") or rules.default_biz_date(self.conn)
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(date)):
            date = rules.default_biz_date(self.conn)
        spec = self.form_amount_guard(body.get("spec") or {})
        dataset = spec.get("dataset")
        context = None
        if dataset in ("labor_summary", "labor_summary_period",
                       "labor_summary_daily", "labor_summary_person"):
            period = str(body.get("period") or "week").strip().lower()
            if period not in ("week", "month", "quarter"):
                period = "week"
            try:
                offset = int(body.get("offset") or 0)
            except (TypeError, ValueError):
                offset = 0
            context = {"period": period, "offset": max(-520, min(0, offset))}

        if widget_type == "text":
            return {"kind": "text", "text": body.get("text") or ""}
        archive_mode = (body.get("mode") or "live") == "archive"
        # 归档表仅在只读路径装了范围视图；archive 模式沿用逐账号缓存，不跨账号共享。
        cache_scope = None if archive_mode else self._widget_cache_scope()
        if widget_type in ("kpi", "progress"):
            data = widgets.single_value(
                self.conn, date, self.user["id"], spec, self.with_amount(),
                archive=archive_mode, context=context, scope=cache_scope,
            )
            if spec.get("compare"):
                if context:
                    if "prev_value" in data:
                        data["prev_date"] = "上期同期"
                    else:
                        prev = widgets.single_value(
                            self.conn, date, self.user["id"], spec, self.with_amount(),
                            context={"period": context["period"], "offset": context["offset"] - 1},
                            scope=cache_scope,
                        )
                        data["prev_value"] = prev.get("value")
                        data["prev_date"] = "上期同期"
                else:
                    if dataset in ("labor", "labor_hour"):
                        mkey = ("prev_labor", date)
                        if memo is not None and mkey in memo:
                            prev_date = memo[mkey]
                        else:
                            prev_date = rules.previous_labor_date(self.conn, date)
                            if memo is not None:
                                memo[mkey] = prev_date
                    else:
                        mkey = ("prev_biz", date)
                        if memo is not None and mkey in memo:
                            prev_date = memo[mkey]
                        else:
                            prev_date = rules.previous_biz_date(self.conn, date)
                            if memo is not None:
                                memo[mkey] = prev_date
                    if prev_date:
                        prev = widgets.single_value(
                            self.conn, prev_date, self.user["id"], spec, self.with_amount(),
                            scope=cache_scope,
                        )
                        data["prev_value"] = prev.get("value")
                        data["prev_date"] = prev_date
                current = data.get("value")
                before = data.get("prev_value")
                if isinstance(current, (int, float)) and isinstance(before, (int, float)) and before:
                    data["delta"] = (current - before) / before
            return {"kind": "value", **data, "spec": widgets.normalize_spec(spec)}
        if widget_type in ("funnel",):
            wa = self.with_amount()
            mkey = ("overview", date, wa)
            if memo is not None and mkey in memo:
                overview = memo[mkey]
            else:
                overview = rules.overview(self.conn, date, self.user["id"], wa)
                if memo is not None:
                    memo[mkey] = overview
            return {"kind": "funnel", "items": overview["funnel"], "biz_date": date}
        data = widgets.run(
            self.conn, date, self.user["id"], spec, self.with_amount(),
            archive=archive_mode, context=context, scope=cache_scope,
        )
        data["biz_date"] = date
        return data

    def api_widget(self, _match, _query):
        self.json_out(self._widget_calc(self.read_json()))

    def api_widgets_batch(self, _match, _query):
        """一屏组件批量取数：按提交顺序返回，批内共享上一日/overview 备忘并记录慢组件。"""
        started = time.perf_counter()
        body = self.read_json()
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise ApiError(400, "items 必须是非空数组")
        if len(items) > 40:
            raise ApiError(400, "单次最多 40 个组件")
        out = []
        memo = {}
        timings = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                out.append({"index": index, "error": "组件参数必须是对象"})
                continue
            t0 = time.perf_counter()
            try:
                data = self._widget_calc(item, memo=memo)
                out.append({"index": index, "data": data})
            except ApiError as exc:
                out.append({"index": index, "error": exc.message})
            except Exception:  # noqa: BLE001 - 单组件异常不影响整屏
                out.append({"index": index, "error": "组件计算失败"})
            finally:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
                timings.append((
                    elapsed_ms,
                    index,
                    item.get("widget_type") or "",
                    spec.get("dataset") or "",
                    spec.get("dimension") or "",
                    ",".join(spec.get("metrics") or []) if isinstance(spec.get("metrics"), list) else "",
                    bool(spec.get("compare")),
                ))
        total_ms = (time.perf_counter() - started) * 1000.0
        if total_ms >= 1000.0 and timings:
            timings.sort(key=lambda x: -x[0])
            top = ", ".join(
                "#%d %s/%s(%s:%s%s)=%.0fms"
                % (idx, wt, ds, dim, met, "+cmp" if cmp_ else "", ms)
                for ms, idx, wt, ds, dim, met, cmp_ in timings[:5]
            )
            log_line("慢批处理 widgets/batch (%d项 %.0fms) Top5: %s" % (len(items), total_ms, top))
        self.json_out({"items": out})

    def api_pending_detail(self, _match, query):
        """待组波明细：所选订单日期中波次号为空的行。"""
        self.require("page.overview", "page.dashboard")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = rules.default_biz_date(self.conn)
        try:
            page = int((query.get("page") or ["1"])[0])
        except ValueError:
            page = 1
        try:
            page_size = int((query.get("page_size") or ["50"])[0])
        except ValueError:
            page_size = 50
        data = rules.pending_detail(
            self.conn, date, self.user["id"], page=page, page_size=page_size
        )
        if not self.with_amount():
            data["amount"] = None
            for row in data.get("rows") or []:
                row["amount"] = None
        self.json_out(data)

    def _page_row(self, key, user_id=None, warehouse_code=None):
        wh = warehouse_code or self._dash_wh()
        if user_id is None:
            return self.conn.execute(
                "SELECT * FROM dashboards WHERE page_key=? AND owner_user_id IS NULL "
                "AND warehouse_code=?",
                (key, wh),
            ).fetchone()
        return self.conn.execute(
            "SELECT * FROM dashboards WHERE page_key=? AND owner_user_id=? AND warehouse_code=?",
            (key, user_id, wh),
        ).fetchone()

    def _validate_layout(self, layout, limit=80):
        if not isinstance(layout, dict) or not isinstance(layout.get("widgets"), list):
            raise ApiError(400, "布局格式不正确")
        if len(layout["widgets"]) > limit:
            raise ApiError(400, "组件数量超过上限")
        for widget in layout["widgets"]:
            if not isinstance(widget, dict) or widget.get("type") not in _WIDGET_TYPES:
                raise ApiError(400, "未知组件类型")
            if "appearance" in widget:
                cleaned = _clean_appearance(widget.get("appearance"))
                if cleaned:
                    widget["appearance"] = cleaned
                else:
                    widget.pop("appearance", None)
        return layout

    @staticmethod
    def _layout_of(row):
        try:
            return json.loads(row["layout_json"] or "{}")
        except (ValueError, TypeError):
            return {"widgets": []}

    def _screen_config(self, warehouse_code=None):
        return screen_config.load(self.conn, warehouse_code or self._dash_wh())

    def _screen_catalog(self, warehouse_code=None):
        """大屏可播放清单：公共页面看板 + 公共专题看板（按仓库），附带每页的组件清单。

        返回 (catalog, by_id)：
          catalog 只带 id/title/kind/widgets，可直接下发给配置界面；
          by_id 额外带 layout（完整布局），供保存时裁剪 hidden、下发给大屏。
        """
        wh = warehouse_code or self._dash_wh()
        titles = {item["key"]: item["name"] for item in templates.PAGE_TEMPLATES}
        rows = self.conn.execute(
            "SELECT id, name, page_key, layout_json FROM dashboards "
            "WHERE owner_user_id IS NULL AND warehouse_code=? "
            "ORDER BY (page_key IS NULL) ASC, id",
            (wh,),
        ).fetchall()
        catalog = []
        by_id = {}
        for row in rows:
            layout = self._layout_of(row)
            if row["page_key"]:
                item_id = str(row["page_key"])
                title = titles.get(item_id) or row["name"]
                kind = "page"
            else:
                item_id = "dash:%d" % row["id"]
                title = row["name"]
                kind = "dashboard"
            if item_id in by_id:
                continue
            widgets_info = [
                {
                    "id": str(w.get("id")),
                    "title": str(w.get("title") or w.get("id")),
                    "type": str(w.get("type") or ""),
                }
                for w in (layout.get("widgets") or [])
                if isinstance(w, dict) and w.get("id")
            ]
            by_id[item_id] = {
                "id": item_id, "title": title, "kind": kind, "layout": layout,
            }
            catalog.append(
                {
                    "id": item_id, "title": title, "kind": kind,
                    "widgets": widgets_info,
                }
            )
        return catalog, by_id
