# -*- coding: utf-8 -*-
"""线路超时预警"""

from backend.domain import alerts
from backend.core import db
from backend.core import warehouses as wh
import re
from backend.domain import rules

from api.runtime import HUB, ApiError
from api.data_mixin import _resolve_target_warehouse


class AlertsMixin:

    def api_alerts(self, _match, query):
        self.require("page.alerts")
        unread_only = (query.get("unread") or ["0"])[0] == "1"
        all_users = (query.get("all") or ["0"])[0] == "1"
        if all_users and not ("action.alerts.manage" in self.perms or "page.users" in self.perms):
            raise ApiError(403, "没有查看全部预警的权限")
        try:
            limit = int((query.get("limit") or ["100"])[0] or 100)
        except ValueError:
            limit = 100
        date = (query.get("date") or [""])[0].strip()
        if date and not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            raise ApiError(400, "date 需为 YYYY-MM-DD")
        rows = alerts.list_notifications(
            self.conn, self.user["id"], unread_only=unread_only,
            limit=min(500, max(1, limit)), all_users=all_users, biz_date=date or None,
        )
        payload = {"rows": rows, "unread": alerts.unread_count(self.conn, self.user["id"])}
        if date:
            payload["unread_today"] = alerts.unread_count(self.conn, self.user["id"], biz_date=date)
        self.json_out(payload)

    def api_alerts_read(self, _match, _query):
        self.require("page.alerts")
        body = self.read_json()
        selected = str(self.user.get("selected_warehouse") or "").strip()
        if wh.is_hq_user(self.conn, self.user["id"]) and not selected:
            codes = None
        else:
            codes = wh.effective_warehouse_codes(self.conn, self.user)
        count = alerts.mark_read(
            self.conn, self.user["id"], ids=body.get("ids") or [], all_users=bool(body.get("all")),
            warehouse_codes=codes,
        )
        self.json_out(
            {"ok": True, "count": count, "unread": alerts.unread_count(self.conn, self.user["id"])}
        )

    def api_alert_routes(self, _match, query):
        self.require("page.alerts")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = rules.default_biz_date(self.conn)
        state = alerts.status_now(self.conn, date)
        alerts.ensure_settings(self.conn, [i["route"] for i in state])
        conf = alerts.settings(self.conn)
        state_by_route = {i["route"]: i for i in state}
        # 当天没有作业数据时 status_now 不返回该线路；仍按仓库下班时间 + 模板给出
        # 预警时间/模板，避免配置了模板却在列表里显示“-”。
        defaults = alerts.route_defaults(self.conn, date)
        rows = []
        for item in conf:
            current = state_by_route.get(item["route"]) or defaults.get(item["route"]) or {}
            rows.append(
                dict(
                    item,
                    deadline=current.get("off_time") or item.get("deadline"),
                    lines=current.get("lines", 0),
                    checked=current.get("checked", 0),
                    remaining=current.get("remaining", 0),
                    rate=current.get("rate", 0.0),
                    done=current.get("done", False),
                    state=current.get("state", "no_data"),
                    remaining_minutes=current.get("remaining_minutes"),
                    warehouse=current.get("warehouse"),
                    off_time=current.get("off_time") or alerts.DEFAULT_OFF_TIME,
                    warn_at=current.get("warn_at"),
                    template_id=current.get("template_id"),
                    template_name=current.get("template_name") or "",
                )
            )
        rows.sort(
            key=lambda x: (
                x["state"] not in ("overdue", "due_soon"),
                -(x.get("remaining") or 0),
                x.get("route") or "",
            )
        )
        users = []
        if "action.alerts.manage" in self.perms:
            if wh.is_hq_user(self.conn, self.user["id"]):
                user_rows = self.conn.execute(
                    "SELECT id, username, display_name FROM users WHERE status='active' ORDER BY id"
                ).fetchall()
            else:
                bid = wh.get_user_branch_id(self.conn, self.user["id"])
                user_rows = self.conn.execute(
                    "SELECT id, username, display_name FROM users "
                    "WHERE status='active' AND branch_id=? ORDER BY id",
                    (bid,),
                ).fetchall()
            users = [
                {"id": r["id"], "username": r["username"], "display_name": r["display_name"]}
                for r in user_rows
            ]
        self.json_out(
            {
                "date": date,
                "rows": rows,
                "users": users,
                "can_manage": "action.alerts.manage" in self.perms,
                "repeat_minutes": int(db.get_meta(self.conn, "alert_repeat_minutes") or 15),
                "default_off_time": alerts.DEFAULT_OFF_TIME,
                "default_template_id": alerts.default_template_id(self.conn),
                "warehouses": alerts.warehouse_rows(self.conn, date),
                "templates": alerts.templates(self.conn),
                "unread": alerts.unread_count(self.conn, self.user["id"]),
            }
        )

    def api_alert_shift_save(self, _match, _query):
        self.require("action.alerts.manage")
        body = self.read_json()
        date = (body.get("date") or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            raise ApiError(400, "date 需为 YYYY-MM-DD")
        warehouse = (body.get("warehouse") or "").strip()
        if not warehouse:
            raise ApiError(400, "缺少仓库")
        req_wh = str(body.get("warehouse_code") or "").strip()
        if req_wh:
            target_wh = _resolve_target_warehouse(self.conn, self.user, requested=req_wh)
        else:
            rows = self.conn.execute(
                "SELECT DISTINCT warehouse_code FROM ship_lines WHERE warehouse=? "
                "AND warehouse_code IS NOT NULL AND warehouse_code<>''",
                (warehouse,),
            ).fetchall()
            codes = [
                r["warehouse_code"] for r in rows
                if wh.user_can_access_warehouse(self.conn, self.user, r["warehouse_code"])
            ]
            if len(codes) == 1:
                target_wh = codes[0]
            else:
                target_wh = _resolve_target_warehouse(self.conn, self.user, requested=None)
        mapped = self.conn.execute(
            "SELECT 1 FROM ship_lines WHERE warehouse=? AND warehouse_code=? LIMIT 1",
            (warehouse, target_wh),
        ).fetchone()
        target_info = wh.get_warehouse(self.conn, target_wh) or {}
        if not mapped and target_info.get("name") != warehouse:
            raise ApiError(403, "无权配置该仓库的排班")
        off_time = (body.get("off_time") or "").strip()
        if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", off_time):
            raise ApiError(400, "下班时间格式应为 HH:MM")
        template_id = body.get("template_id")
        if template_id not in (None, ""):
            try:
                template_id = int(template_id)
            except (TypeError, ValueError):
                raise ApiError(400, "模板不正确")
            if not self.conn.execute(
                "SELECT 1 FROM alert_templates WHERE id=? AND warehouse_code=?",
                (template_id, target_wh),
            ).fetchone():
                raise ApiError(400, "模板不存在")
        else:
            template_id = None
        alerts.save_shift(
            self.conn, date, warehouse, off_time, template_id, warehouse_code=target_wh
        )
        db.audit(self.conn, self.user, self.client_ip(), "alerts.shift.save", warehouse,
                 "%s %s %s wh=%s" % (date, off_time, template_id or "", target_wh))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "warehouse_code": target_wh})

    def api_alert_template_save(self, _match, _query):
        self.require("action.alerts.manage")
        body = self.read_json()
        name = (body.get("name") or "").strip()
        if not name or len(name) > 40:
            raise ApiError(400, "模板名称需为 1-40 个字符")
        lines = body.get("lines")
        if lines is None:
            lines = []
        if not isinstance(lines, list):
            raise ApiError(400, "lines 需为数组")
        cleaned = []
        seen = set()
        for line in lines:
            if not isinstance(line, dict):
                continue
            route = str(line.get("route") or "").strip()
            if route in seen:
                raise ApiError(400, "线路重复：%s" % (route or "兜底"))
            seen.add(route)
            warn_time = str(line.get("warn_time") or "").strip()
            if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", warn_time):
                raise ApiError(400, "预警时间格式应为 HH:MM")
            cleaned.append({"route": route, "warn_time": warn_time})
        if "" not in seen:
            cleaned.append({"route": "", "warn_time": alerts.DEFAULT_WARN_TIME})
        req_wh = str(body.get("warehouse_code") or "").strip()
        if req_wh:
            target_wh = _resolve_target_warehouse(self.conn, self.user, requested=req_wh)
        elif body.get("id"):
            row = self.conn.execute(
                "SELECT warehouse_code FROM alert_templates WHERE id=?",
                (int(body.get("id")),),
            ).fetchone()
            if not row:
                raise ApiError(400, "模板不存在")
            target_wh = row["warehouse_code"] or "WMWHSE1"
            if not wh.user_can_access_warehouse(self.conn, self.user, target_wh):
                raise ApiError(403, "无权修改该仓库的预警模板")
        else:
            target_wh = _resolve_target_warehouse(self.conn, self.user, requested=None)
        try:
            tid = alerts.save_template(self.conn, {
                "id": body.get("id"),
                "name": name,
                "is_default": bool(body.get("is_default")),
                "lines": cleaned,
            }, warehouse_code=target_wh)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        except Exception as exc:  # sqlite UNIQUE 等
            if "UNIQUE" in str(exc).upper():
                raise ApiError(400, "模板名称已存在")
            raise
        db.audit(self.conn, self.user, self.client_ip(), "alerts.template.save", str(tid),
                 "%s wh=%s" % (name, target_wh))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "id": tid})

    def api_alert_template_delete(self, match, _query):
        self.require("action.alerts.manage")
        template_id = int(match.group(1))
        row = self.conn.execute(
            "SELECT warehouse_code FROM alert_templates WHERE id=?", (template_id,)
        ).fetchone()
        target_wh = None
        if row:
            target_wh = row["warehouse_code"] or "WMWHSE1"
            if not wh.user_can_access_warehouse(self.conn, self.user, target_wh):
                raise ApiError(403, "无权删除该仓库的预警模板")
        ok, message = alerts.delete_template(self.conn, template_id, warehouse_code=target_wh)
        if not ok:
            raise ApiError(400, message)
        db.audit(self.conn, self.user, self.client_ip(), "alerts.template.delete", str(template_id))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_alert_routes_save(self, _match, _query):
        self.require("action.alerts.manage")
        body = self.read_json()
        route = (body.get("route") or "").strip()
        if not route:
            raise ApiError(400, "缺少线路")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        enabled = 1 if body.get("enabled", True) else 0
        # 截止时间已改由「仓库下班时间 − 提前分钟」派生；这里只保留启用与负责人
        self.conn.execute(
            "INSERT INTO route_settings(warehouse_code, route, deadline, enabled, updated_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(warehouse_code, route) DO UPDATE SET enabled=excluded.enabled, "
            "updated_at=excluded.updated_at",
            (target_wh, route, alerts.default_deadline(route), enabled, db.now_str()),
        )
        if isinstance(body.get("owners"), list):
            owner_ids = []
            for user_id in body["owners"]:
                try:
                    owner_ids.append(int(user_id))
                except (TypeError, ValueError):
                    continue
            if not wh.is_hq_user(self.conn, self.user["id"]):
                bid = wh.get_user_branch_id(self.conn, self.user["id"])
                allowed_ids = {
                    r["id"]
                    for r in self.conn.execute(
                        "SELECT id FROM users WHERE branch_id=?", (bid,)
                    )
                }
                if any(uid not in allowed_ids for uid in owner_ids):
                    raise ApiError(403, "只能指派本分公司账号为预警负责人")
            self.conn.execute(
                "DELETE FROM route_owners WHERE warehouse_code=? AND route=?",
                (target_wh, route),
            )
            for user_id in owner_ids:
                self.conn.execute(
                    "INSERT OR IGNORE INTO route_owners(warehouse_code, route, user_id) "
                    "VALUES(?,?,?)",
                    (target_wh, route, user_id),
                )
        db.audit(self.conn, self.user, self.client_ip(), "alerts.route.save", route,
                 "enabled=%d wh=%s" % (enabled, target_wh))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_alert_state(self, _match, _query):
        self.require("page.alerts", "page.screen")
        self.json_out(alerts.screen_state(self.conn))
