# -*- coding: utf-8 -*-
"""人工作业量、工时设置与校正"""

from backend.core import db
from backend.archives import labor_archive
import re
from backend.domain import rules
from backend.domain import widgets

from api.runtime import HUB, ApiError
from api.data_mixin import _resolve_target_warehouse


class LaborMixin:

    def api_labor(self, _match, query):
        self.require("page.labor")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = rules.default_biz_date(self.conn)
        mode = "archive" if (query.get("mode") or ["live"])[0] == "archive" else "live"
        if mode == "archive":
            data = rules.labor_archive_stats(self.conn, date)
        else:
            data = rules.labor_stats(self.conn, date, self.user["id"])
            data["mode"] = "live"
        adjustments = {
            "%s|%s" % (r["person"], r["role"]): {
                "hours": r["hours"], "note": r["note"], "updated_at": r["updated_at"],
            }
            for r in self.conn.execute(
                "SELECT person, role, hours, note, updated_at FROM labor_adjust WHERE biz_date=?",
                (date,),
            )
        }
        archive_dates = rules.labor_archive_dates(self.conn)
        meta = [m for m in archive_dates if m["biz_date"] == date]
        self.json_out(
            {
                **data,
                "date": date,
                "adjustments": adjustments,
                "archived": bool(meta),
                "archived_at": meta[0]["archived_at"] if meta else None,
                "archived_rows": meta[0]["rows"] if meta else 0,
                "archive_dates": archive_dates,
                "can_adjust": "action.labor.adjust" in self.perms,
                "can_archive": "action.labor.archive" in self.perms,
                "can_settings": "action.labor.settings" in self.perms,
                "can_groups": "action.labor.groups" in self.perms,
                "gap_minutes": rules.labor_gap_minutes(self.conn),
                "break_count": self.conn.execute(
                    "SELECT COUNT(*) AS c FROM work_breaks WHERE enabled=1"
                ).fetchone()["c"],
            }
        )

    def api_labor_summary(self, _match, query):
        self.require("page.labor")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = rules.default_biz_date(self.conn)
        period = (query.get("period") or ["week"])[0].strip()
        try:
            offset = int((query.get("offset") or ["0"])[0])
        except (TypeError, ValueError):
            offset = 0
        data = rules.labor_summary(
            self.conn, date, period, offset, self.user["id"], self.with_amount()
        )
        widgets.prime_summary_cache(
            self.conn, date, self.user["id"],
            {"period": period, "offset": offset}, self.with_amount(), data,
        )
        self.json_out(data)

    def api_labor_groups(self, _match, _query):
        self.require("page.labor")
        mapping, configured = rules.labor_roster_map(self.conn)
        added = {
            row["person"]: row["created_at"]
            for row in self.conn.execute(
                "SELECT person, created_at FROM labor_group_members"
            )
        }
        payload = {group: [] for group in rules.LABOR_GROUPS}
        payload["candidates"] = rules.labor_person_candidates(self.conn)
        for person, group in mapping.items():
            payload[group].append({"person": person, "added_at": added.get(person) or ""})
        payload["configured"] = configured
        payload["can_edit"] = "action.labor.groups" in self.perms
        self.json_out(payload)

    def api_labor_groups_save(self, _match, _query):
        self.require("action.labor.groups")
        body = self.read_json()
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        try:
            counts = rules.labor_roster_update(
                self.conn, body, self.user["id"], warehouse_code=target_wh
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        db.audit(
            self.conn, self.user, self.client_ip(), "labor.groups", "",
            "warehouse=%s %s" % (
                target_wh,
                " / ".join("%s=%s" % (group, counts[group]) for group in rules.LABOR_GROUPS),
            ),
        )
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, **counts})

    def api_labor_archive(self, _match, _query):
        self.require("action.labor.archive")
        body = self.read_json()
        date = (body.get("date") or db.today_str()).strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            raise ApiError(400, "日期格式不正确")
        force = bool(body.get("force"))
        result = labor_archive.snapshot(self.conn, date, self.user, force=force)
        db.audit(self.conn, self.user, self.client_ip(), "labor.archive", date,
                 "force=%s count=%s" % (force, result.get("count")))
        HUB.broadcast(db.get_version(self.conn))
        self.json_out(result)

    def api_labor_archive_dates(self, _match, _query):
        self.require("page.labor")
        self.json_out(
            {
                "rows": rules.labor_archive_dates(self.conn),
                "can_archive": "action.labor.archive" in self.perms,
            }
        )

    def api_labor_settings(self, _match, _query):
        self.require("page.labor")
        data = self._labor_settings_payload()
        data["can_edit"] = "action.labor.settings" in self.perms
        self.json_out(data)

    def api_labor_settings_save(self, _match, _query):
        self.require("action.labor.settings")
        body = self.read_json()
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        gap = body.get("gap_minutes")
        if gap is not None:
            try:
                gap = int(gap)
            except (TypeError, ValueError):
                raise ApiError(400, "间隔阈值必须是整数分钟")
            if gap < 1 or gap > 240:
                raise ApiError(400, "间隔阈值应在 1~240 分钟之间")
            db.set_meta(self.conn, "labor_gap_minutes:" + target_wh, str(gap))
        breaks = body.get("breaks")
        if isinstance(breaks, list):
            cleaned = []
            for item in breaks[:20]:
                start = str(item.get("start") or "").strip()
                end = str(item.get("end") or "").strip()
                pattern = r"^([01]\d|2[0-3]):[0-5]\d$"
                if not re.match(pattern, start) or not re.match(pattern, end):
                    raise ApiError(400, "休息时段格式应为 HH:MM")
                if end <= start:
                    raise ApiError(400, "休息结束时间必须晚于开始时间")
                cleaned.append(
                    (start, end, 1 if item.get("enabled", True) else 0,
                     (item.get("note") or "")[:60])
                )
            with db.transaction(self.conn):
                self.conn.execute(
                    "DELETE FROM work_breaks WHERE warehouse_code=?", (target_wh,)
                )
                for row in cleaned:
                    self.conn.execute(
                        "INSERT INTO work_breaks(warehouse_code, start_time, end_time, enabled, "
                        "note, updated_at) VALUES(?,?,?,?,?,?)",
                        (target_wh, row[0], row[1], row[2], row[3], db.now_str()),
                    )
        db.audit(self.conn, self.user, self.client_ip(), "labor.settings", "",
                 "warehouse=%s gap=%s" % (target_wh, gap))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        payload = self._labor_settings_payload()
        payload["ok"] = True
        self.json_out(payload)

    def api_labor_rearchive(self, _match, _query):
        self.require("action.labor.archive")
        dates = [
            r["biz_date"]
            for r in self.conn.execute(
                "SELECT DISTINCT biz_date FROM labor_archive ORDER BY biz_date"
            )
        ]
        done = []
        for biz_date in dates:
            result = labor_archive.snapshot(self.conn, biz_date, self.user, force=True)
            if result.get("ok"):
                done.append(biz_date)
        db.audit(self.conn, self.user, self.client_ip(), "labor.rearchive", "全部", ",".join(done))
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "dates": done})

    def api_labor_adjust(self, _match, _query):
        self.require("action.labor.adjust")
        body = self.read_json()
        date = (body.get("date") or db.today_str()).strip()
        person = (body.get("person") or "").strip()
        role = (body.get("role") or "all").strip()
        if role not in ("pick", "check", "receive", "putaway", "all"):
            role = "all"
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date) or not person:
            raise ApiError(400, "参数不完整")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        hours = body.get("hours")
        if hours in (None, ""):
            self.conn.execute(
                "DELETE FROM labor_adjust WHERE biz_date=? AND person=? AND role=? "
                "AND warehouse_code=?",
                (date, person, role, target_wh),
            )
            action = "labor.adjust.clear"
        else:
            try:
                hours = float(hours)
            except (TypeError, ValueError):
                raise ApiError(400, "工时必须是数字")
            if hours < 0 or hours > 24:
                raise ApiError(400, "工时应在 0~24 小时之间")
            self.conn.execute(
                "INSERT INTO labor_adjust(biz_date, person, role, hours, note, updated_by, "
                "updated_at, warehouse_code) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(biz_date, person, role, warehouse_code) DO UPDATE SET "
                "hours=excluded.hours, note=excluded.note, updated_by=excluded.updated_by, "
                "updated_at=excluded.updated_at",
                (date, person, role, hours, (body.get("note") or "")[:200],
                 self.user["id"], db.now_str(), target_wh),
            )
            action = "labor.adjust"
        db.audit(self.conn, self.user, self.client_ip(), action,
                 "%s %s/%s" % (date, person, role), "warehouse=%s hours=%s" % (target_wh, hours))
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_labor_detail(self, _match, query):
        """人员明细与工时：名单内全部人员（含当天无作业的人）+ 校正 + 备注。"""
        self.require("page.labor")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = rules.default_biz_date(self.conn)
        data = rules.labor_stats(self.conn, date, self.user["id"], include_all=True)
        if not self.with_amount():
            amount_keys = (
                "amount", "pick_amount", "check_amount", "receive_amount",
                "putaway_amount", "pick_check_amount",
            )
            for item in data.get("rows") or []:
                for key in amount_keys:
                    if key in item:
                        item[key] = None
            for key in amount_keys:
                if key in (data.get("totals") or {}):
                    data["totals"][key] = None
            ungrouped = data.get("ungrouped") or {}
            for kind in ("receive", "putaway"):
                if isinstance(ungrouped.get(kind), dict):
                    ungrouped[kind]["amount"] = None
            data["with_amount"] = False
        order = {group: index for index, group in enumerate(rules.LABOR_GROUPS)}
        data["rows"].sort(
            key=lambda item: (
                order.get(item.get("group"), len(order)),
                -int(item.get("rows_total") or 0),
                str(item.get("person") or ""),
            )
        )
        adjustments = {
            "%s|%s" % (r["person"], r["role"]): {
                "hours": r["hours"], "note": r["note"], "updated_at": r["updated_at"],
            }
            for r in self.conn.execute(
                "SELECT person, role, hours, note, updated_at FROM labor_adjust WHERE biz_date=?",
                (date,),
            )
        }
        self.json_out(
            {
                **data,
                "date": date,
                "adjustments": adjustments,
                "remarks": rules.labor_remarks_map(self.conn, date),
                "can_adjust": "action.labor.adjust" in self.perms,
                "can_remark": "action.labor.remark" in self.perms,
                "can_groups": "action.labor.groups" in self.perms,
                "gap_minutes": rules.labor_gap_minutes(self.conn),
            }
        )

    def api_labor_remark(self, _match, _query):
        self.require("action.labor.remark")
        body = self.read_json()
        date = (body.get("date") or db.today_str()).strip()
        person = (body.get("person") or "").strip()
        note = (body.get("note") or "").strip()[:200]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date) or not person:
            raise ApiError(400, "参数不完整")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        saved = rules.labor_remark_set(
            self.conn, date, person, note, self.user["id"], warehouse_code=target_wh
        )
        db.audit(
            self.conn, self.user, self.client_ip(), "labor.remark",
            "%s %s" % (date, person),
            ("warehouse=%s " % target_wh) + ("已保存" if saved else "已清空"),
        )
        self.json_out({"ok": True, "note": note if saved else ""})

    def _labor_settings_payload(self):
        breaks = [
            {
                "id": r["id"],
                "start": r["start_time"],
                "end": r["end_time"],
                "enabled": bool(r["enabled"]),
                "note": r["note"] or "",
            }
            for r in self.conn.execute(
                "SELECT id, start_time, end_time, enabled, note FROM work_breaks ORDER BY start_time"
            )
        ]
        return {"gap_minutes": rules.labor_gap_minutes(self.conn), "breaks": breaks}
