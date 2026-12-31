# -*- coding: utf-8 -*-
"""分公司 / 仓库配置与账号归属（M3）。"""
import json
import re
import sqlite3

from backend.core import db
from backend.core import warehouses as wh

from api.runtime import ApiError


def _bad(exc):
    return ApiError(400, str(exc))


def _int_or_none(value, label):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ApiError(400, "%s 必须是整数" % label)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "%s 必须是整数" % label)


class WarehouseMixin:
    """配置页 API。所有写操作仅管理员/总部可用（action.users.manage）。"""

    def _wh_require_admin(self):
        self.require("action.users.manage")
        if not wh.is_hq_user(self.conn, self.user["id"]):
            raise ApiError(403, "仅总部管理员可维护组织、仓库与全局调度")

    def _wh_row(self, wid):
        row = self.conn.execute(
            "SELECT w.*, b.name AS branch_name FROM wh_warehouse w "
            "LEFT JOIN wh_branch b ON b.id=w.branch_id WHERE w.id=?",
            (int(wid),),
        ).fetchone()
        if not row:
            raise ApiError(404, "仓库不存在")
        item = dict(row)
        try:
            item["default_window_days"] = json.loads(item.get("default_window_days") or "{}")
        except (TypeError, ValueError):
            item["default_window_days"] = {}
        return item

    def _wh_has_history(self, code):
        for table in ("ship_lines", "inbound_lines"):
            try:
                if self.conn.execute(
                    "SELECT 1 FROM %s WHERE warehouse_code=? LIMIT 1" % table, (code,)
                ).fetchone():
                    return True
            except sqlite3.OperationalError:
                pass
        try:
            if self.conn.execute(
                "SELECT 1 FROM dm_sync_batches WHERE warehouse_code=? LIMIT 1", (code,)
            ).fetchone():
                return True
        except sqlite3.OperationalError:
            pass
        return False

    def _wh_validate_branch(self, value):
        if value in (None, ""):
            return None
        bid = _int_or_none(value, "所属分公司")
        if not self.conn.execute("SELECT 1 FROM wh_branch WHERE id=?", (bid,)).fetchone():
            raise ApiError(400, "所属分公司不存在")
        return bid

    def _wh_validate_windows(self, value):
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise ApiError(400, "default_window_days 必须是对象")
        out = {}
        for key, days in value.items():
            if key not in ("ship_tracking", "receipt_putaway"):
                raise ApiError(400, "未知的回溯天数键：%s" % key)
            if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 90:
                raise ApiError(400, "回溯天数必须是 1-90 的整数")
            out[key] = days
        return out

    # ------------------------------------------------------------ 配置读取
    def api_wh_config(self, _match, _query):
        self._wh_require_admin()
        counts = {}
        for table, key in (("ship_lines", "ship_rows"), ("inbound_lines", "inbound_rows")):
            try:
                for row in self.conn.execute(
                    "SELECT warehouse_code AS code, COUNT(*) AS n FROM %s GROUP BY warehouse_code" % table
                ):
                    counts.setdefault(row["code"], {})[key] = int(row["n"])
            except sqlite3.OperationalError:
                pass
        warehouses = []
        for item in wh.list_warehouses(self.conn):
            item["row_counts"] = counts.get(item["code"], {"ship_rows": 0, "inbound_rows": 0})
            item["has_history"] = self._wh_has_history(item["code"])
            warehouses.append(item)
        branches = wh.list_branches(self.conn)
        for branch in branches:
            branch["warehouse_count"] = sum(1 for w in warehouses if w.get("branch_id") == branch["id"])
        users = []
        for row in self.conn.execute(
            "SELECT u.id, u.username, u.display_name, u.status, u.branch_id, b.name AS branch_name "
            "FROM users u LEFT JOIN wh_branch b ON b.id=u.branch_id ORDER BY u.id"
        ):
            users.append(dict(row))
        for branch in branches:
            members = [u for u in users if u.get("branch_id") == branch["id"]]
            branch["account_count"] = len(members)
            branch["accounts"] = [
                {"id": u["id"], "username": u["username"], "display_name": u["display_name"]}
                for u in members
            ]
        dm_state = []
        try:
            dm_state = [dict(row) for row in self.conn.execute(
                "SELECT query_code, warehouse_code, last_attempt_at, last_success_at, last_error, "
                "consecutive_failures, last_run_id, updated_at FROM dm_sync_state "
                "ORDER BY query_code, warehouse_code"
            )]
        except sqlite3.OperationalError:
            pass
        from backend.dm_sync import scheduler_config as scheduler_cfg
        try:
            dm_scheduler = scheduler_cfg.get_config(self.conn)
        except scheduler_cfg.SchedulerConfigError as exc:
            raise ApiError(exc.status, exc.message)
        self.json_out({
            "branches": branches,
            "warehouses": warehouses,
            "users": users,
            "dm_state": dm_state,
            "server_now": db.now_str(),
            "scope": wh.user_scope(self.conn, self.user),
            "queries": self._wh_query_catalog(),
            "dm_scheduler": dm_scheduler,
        })

    def _wh_query_catalog(self):
        try:
            from tools.dm_sync import registry
            out = []
            for q in registry.discover_queries():
                m = q["manifest"]
                raw_days = m.get("max_window_days", m.get("window_days"))
                try:
                    max_window_days = int(raw_days) if raw_days is not None else 10
                except (TypeError, ValueError):
                    max_window_days = 10
                out.append({
                    "code": m.get("code"),
                    "title": m.get("title"),
                    "mode": m.get("mode"),
                    "target_table": m.get("target_table"),
                    "max_rows": m.get("max_rows"),
                    "window_days": raw_days,
                    "max_window_days": max_window_days,
                    "columns": len(m.get("columns") or []),
                    "key_fields": m.get("key_fields") or [],
                    "source": q.get("source"),
                })
            return out
        except Exception as exc:  # registry errors should not break config page
            return [{"error": str(exc)}]

    # ------------------------------------------------------------ 分公司
    def api_wh_branch_create(self, _match, _query):
        self._wh_require_admin()
        body = self.read_json()
        name = (body.get("name") or "").strip()
        if not name or len(name) > 60:
            raise ApiError(400, "分公司名称不能为空且不超过 60 字")
        code = (body.get("code") or "").strip() or None
        note = (body.get("note") or "").strip() or None
        now = db.now_str()
        try:
            cur = self.conn.execute(
                "INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                (name, code, note, now, now),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "分公司名称或编码已存在")
        db.audit(self.conn, self.user, self.client_ip(), "wh.branch_create", name, "")
        db.bump_version(self.conn)
        self.json_out({"ok": True, "id": cur.lastrowid})

    def api_wh_branch_update(self, match, _query):
        self._wh_require_admin()
        bid = int(match.group(1))
        row = self.conn.execute("SELECT * FROM wh_branch WHERE id=?", (bid,)).fetchone()
        if not row:
            raise ApiError(404, "分公司不存在")
        body = self.read_json()
        name = (body.get("name") if "name" in body else row["name"] or "").strip()
        if not name or len(name) > 60:
            raise ApiError(400, "分公司名称不能为空且不超过 60 字")
        code = (body.get("code") if "code" in body else row["code"])
        code = (code or "").strip() or None
        note = (body.get("note") if "note" in body else row["note"])
        note = (note or "").strip() or None
        try:
            self.conn.execute(
                "UPDATE wh_branch SET name=?,code=?,note=?,updated_at=? WHERE id=?",
                (name, code, note, db.now_str(), bid),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "分公司名称或编码已存在")
        db.audit(self.conn, self.user, self.client_ip(), "wh.branch_update", name, "")
        db.bump_version(self.conn)
        self.json_out({"ok": True})

    def api_wh_branch_delete(self, match, _query):
        self._wh_require_admin()
        bid = int(match.group(1))
        row = self.conn.execute("SELECT * FROM wh_branch WHERE id=?", (bid,)).fetchone()
        if not row:
            raise ApiError(404, "分公司不存在")
        if self.conn.execute("SELECT 1 FROM wh_warehouse WHERE branch_id=? LIMIT 1", (bid,)).fetchone():
            raise ApiError(409, "该分公司下仍有仓库，先解绑或改绑后再删除")
        if self.conn.execute("SELECT 1 FROM users WHERE branch_id=? LIMIT 1", (bid,)).fetchone():
            raise ApiError(409, "该分公司仍绑定账号，先调整账号归属后再删除")
        self.conn.execute("DELETE FROM wh_branch WHERE id=?", (bid,))
        db.audit(self.conn, self.user, self.client_ip(), "wh.branch_delete", row["name"], "")
        db.bump_version(self.conn)
        self.json_out({"ok": True})

    # ------------------------------------------------------------ 仓库
    def api_wh_warehouse_create(self, _match, _query):
        self._wh_require_admin()
        body = self.read_json()
        code = (body.get("code") or "").strip().upper()
        name = (body.get("name") or "").strip()
        schema_name = (body.get("schema_name") or "").strip().lower()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{2,31}", code):
            raise ApiError(400, "仓库编码须以大写字母开头，仅大写字母、数字、下划线")
        if not name or len(name) > 60:
            raise ApiError(400, "仓库名称不能为空且不超过 60 字")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", schema_name):
            raise ApiError(400, "schema 名称须小写字母开头，仅小写字母、数字、下划线")
        ds_id = _int_or_none(body.get("ds_id", 5), "数据源 ds_id")
        if ds_id is None or ds_id <= 0:
            raise ApiError(400, "ds_id 必须是正整数")
        if self.conn.execute("SELECT 1 FROM wh_warehouse WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "仓库编码已存在")
        if self.conn.execute(
            "SELECT 1 FROM wh_warehouse WHERE schema_name=? AND ds_id=?", (schema_name, ds_id)
        ).fetchone():
            raise ApiError(409, "该数据源下 schema 已被其他仓库使用")
        branch_id = self._wh_validate_branch(body.get("branch_id"))
        priority = _int_or_none(body.get("priority"), "优先级")
        legacy_wh_no = (str(body.get("legacy_wh_no") or "").strip() or None)
        note = (str(body.get("note") or "").strip() or None)
        windows = json.dumps(self._wh_validate_windows(body.get("default_window_days")), ensure_ascii=False)
        now = db.now_str()
        # 新增仓一律默认停用；连接/试运行通过后由管理员显式启用。
        cur = self.conn.execute(
            "INSERT INTO wh_warehouse(code,name,schema_name,ds_id,branch_id,enabled,priority,"
            "legacy_wh_no,default_window_days,note,created_at,updated_at) VALUES(?,?,?,?,?,0,?,?,?,?,?,?)",
            (code, name, schema_name, ds_id, branch_id, priority, legacy_wh_no, windows, note, now, now),
        )
        db.audit(self.conn, self.user, self.client_ip(), "wh.warehouse_create", code, "默认停用")
        db.bump_version(self.conn)
        self.json_out({"ok": True, "id": cur.lastrowid, "enabled": 0})

    def api_wh_warehouse_update(self, match, _query):
        self._wh_require_admin()
        wid = int(match.group(1))
        row = self._wh_row(wid)
        body = self.read_json()
        if "code" in body and (body.get("code") or "").strip().upper() != row["code"]:
            raise ApiError(400, "仓库编码创建后不可修改")
        updates = {}
        if "name" in body:
            name = (body.get("name") or "").strip()
            if not name or len(name) > 60:
                raise ApiError(400, "仓库名称不能为空且不超过 60 字")
            updates["name"] = name
        if "branch_id" in body:
            updates["branch_id"] = self._wh_validate_branch(body.get("branch_id"))
        if "priority" in body:
            updates["priority"] = _int_or_none(body.get("priority"), "优先级")
        if "legacy_wh_no" in body:
            updates["legacy_wh_no"] = (str(body.get("legacy_wh_no") or "").strip() or None)
        if "note" in body:
            updates["note"] = (str(body.get("note") or "").strip() or None)
        if "default_window_days" in body:
            updates["default_window_days"] = json.dumps(
                self._wh_validate_windows(body.get("default_window_days")), ensure_ascii=False
            )
        schema_changed = "schema_name" in body and (body.get("schema_name") or "").strip().lower() != row["schema_name"]
        ds_changed = "ds_id" in body and _int_or_none(body.get("ds_id"), "ds_id") != row["ds_id"]
        if schema_changed or ds_changed:
            if self._wh_has_history(row["code"]):
                raise ApiError(409, "该仓库已有历史数据或同步批次，禁止修改 schema_name / ds_id")
            new_schema = (body.get("schema_name") if schema_changed else row["schema_name"])
            new_schema = (new_schema or "").strip().lower()
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", new_schema or ""):
                raise ApiError(400, "schema 名称须小写字母开头，仅小写字母、数字、下划线")
            new_ds = _int_or_none(body.get("ds_id", row["ds_id"]), "ds_id")
            if new_ds is None or new_ds <= 0:
                raise ApiError(400, "ds_id 必须是正整数")
            if self.conn.execute(
                "SELECT 1 FROM wh_warehouse WHERE schema_name=? AND ds_id=? AND id<>?",
                (new_schema, new_ds, wid),
            ).fetchone():
                raise ApiError(409, "该数据源下 schema 已被其他仓库使用")
            updates["schema_name"] = new_schema
            updates["ds_id"] = new_ds
        if "enabled" in body:
            new_enabled = 1 if body.get("enabled") in (1, True, "1", "true") else 0
            if row["enabled"] and not new_enabled:
                from backend.dm_sync import scheduler_config as scheduler_cfg
                if scheduler_cfg.references_warehouse(self.conn, row["code"]):
                    raise ApiError(409, "该仓库被 DM 定时同步配置引用，请先在组织与仓库更换目标仓库或停用 DM 定时同步")
            updates["enabled"] = new_enabled
        if not updates:
            raise ApiError(400, "没有可修改的字段")
        updates["updated_at"] = db.now_str()
        cols = ",".join("%s=?" % k for k in updates)
        try:
            self.conn.execute("UPDATE wh_warehouse SET %s WHERE id=?" % cols, list(updates.values()) + [wid])
        except sqlite3.IntegrityError:
            raise ApiError(409, "仓库编码或 schema 冲突")
        db.audit(self.conn, self.user, self.client_ip(), "wh.warehouse_update", row["code"],
                 json.dumps({k: v for k, v in updates.items() if k != "updated_at"}, ensure_ascii=False, default=str))
        db.bump_version(self.conn)
        self.json_out({"ok": True, "id": wid})

    def api_wh_warehouse_delete(self, match, _query):
        self._wh_require_admin()
        wid = int(match.group(1))
        row = self._wh_row(wid)
        if row["enabled"]:
            raise ApiError(409, "请先停用仓库；有历史数据的仓库不允许物理删除")
        from backend.dm_sync import scheduler_config as scheduler_cfg
        if scheduler_cfg.references_warehouse(self.conn, row["code"]):
            raise ApiError(409, "该仓库被 DM 定时同步配置引用，请先更换目标仓库或取消引用")
        if self._wh_has_history(row["code"]):
            raise ApiError(409, "该仓库已有历史数据或同步批次，只能停用，不能删除")
        self.conn.execute("DELETE FROM wh_warehouse WHERE id=?", (wid,))
        db.audit(self.conn, self.user, self.client_ip(), "wh.warehouse_delete", row["code"], "")
        db.bump_version(self.conn)
        self.json_out({"ok": True})

    # ------------------------------------------------------------ 账号归属
    def api_user_branch(self, match, _query):
        self._wh_require_admin()
        uid = int(match.group(1))
        user = self.conn.execute("SELECT id,username FROM users WHERE id=?", (uid,)).fetchone()
        if not user:
            raise ApiError(404, "用户不存在")
        body = self.read_json()
        if "branch_id" not in body:
            raise ApiError(400, "缺少 branch_id")
        try:
            wh.set_user_branch(self.conn, uid, body.get("branch_id") if body.get("branch_id") not in ("", None) else None)
        except wh.WarehouseError as exc:
            raise _bad(exc)
        db.audit(self.conn, self.user, self.client_ip(), "user.branch_update", user["username"],
                 str(body.get("branch_id")))
        db.bump_version(self.conn)
        self.json_out({"ok": True})
