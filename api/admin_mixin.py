# -*- coding: utf-8 -*-
"""用户、用户组、权限、数据范围与审计"""

from backend.core import audit_actions
from backend.core import auth
from backend.core import db
from backend import exporting
from backend.collect import ingest
from backend.domain import user_import
import json
import os
from backend.core import perms
from backend.core import warehouses as wh
import re
import tempfile
import urllib.parse

from api.runtime import ApiError


class AdminMixin:

    def api_users(self, _match, query):
        self.require("action.users.manage")
        rows = self.conn.execute(
            "SELECT u.*, b.name AS branch_name FROM users u "
            "LEFT JOIN wh_branch b ON b.id=u.branch_id ORDER BY u.id"
        ).fetchall()
        groups = {}
        for r in self.conn.execute(
            "SELECT gm.user_id, g.id, g.name FROM group_members gm JOIN groups g ON g.id=gm.group_id"
        ):
            groups.setdefault(r["user_id"], []).append({"id": r["id"], "name": r["name"]})
        direct = {}
        for r in self.conn.execute("SELECT user_id, perm_code, effect FROM user_permissions"):
            item = direct.setdefault(r["user_id"], {"allow": [], "deny": []})
            item["allow" if r["effect"] == "allow" else "deny"].append(r["perm_code"])
        by_group = {}
        for r in self.conn.execute(
            "SELECT gm.user_id, gp.perm_code, gp.effect FROM group_members gm "
            "JOIN group_permissions gp ON gp.group_id = gm.group_id"
        ):
            item = by_group.setdefault(r["user_id"], {"allow": [], "deny": []})
            item["allow" if r["effect"] == "allow" else "deny"].append(r["perm_code"])
        result = []
        for r in rows:
            own = direct.get(r["id"], {"allow": [], "deny": []})
            via_group = by_group.get(r["id"], {"allow": [], "deny": []})
            effective = auth.merge_permissions(
                via_group["allow"], via_group["deny"], own["allow"], own["deny"]
            )
            result.append(
                {
                    "id": r["id"],
                    "username": r["username"],
                    "display_name": r["display_name"],
                    "status": r["status"],
                    "must_change_pwd": bool(r["must_change_pwd"]),
                    "last_login_at": r["last_login_at"],
                    "created_at": r["created_at"],
                    "branch_id": r["branch_id"],
                    "branch_name": r["branch_name"],
                    "groups": groups.get(r["id"], []),
                    "permissions": sorted(effective),
                    "group_allow": sorted(set(via_group["allow"])),
                    "group_deny": sorted(set(via_group["deny"])),
                    "allow": sorted(own["allow"]),
                    "deny": sorted(own["deny"]),
                }
            )
        self.json_out({
            "rows": result,
            "groups": self._groups_payload(),
            "branches": wh.list_branches(self.conn),
        })

    def api_user_create(self, _match, _query):
        self.require("action.users.manage")
        body = self.read_json()
        username = (body.get("username") or "").strip()
        if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
            raise ApiError(400, "用户名 3-32 位，仅字母数字下划线")
        if auth.get_user_by_username(self.conn, username):
            raise ApiError(400, "用户名已存在")
        password = body.get("password") or ""
        problem = auth.password_problem(password)
        if problem:
            raise ApiError(400, problem)
        role = body.get("role") or "viewer"
        if role not in perms.ROLE_TITLES:
            raise ApiError(400, "角色不存在")
        uid = auth.create_user(
            self.conn, username, (body.get("display_name") or username).strip(),
            password, role=role, must_change=1,
        )
        if body.get("allow") is not None or body.get("deny") is not None:
            self.conn.execute("DELETE FROM user_permissions WHERE user_id=?", (uid,))
            for code in body.get("allow") or []:
                if code in perms.PERM_CODES:
                    self.conn.execute(
                        "INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(?,?,'allow')",
                        (uid, code),
                    )
            for code in body.get("deny") or []:
                if code in perms.PERM_CODES:
                    self.conn.execute(
                        "INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(?,?,'deny')",
                        (uid, code),
                    )
        for gid in body.get("groups") or []:
            self.conn.execute(
                "INSERT OR IGNORE INTO group_members(group_id, user_id) VALUES(?,?)", (int(gid), uid)
            )
        db.audit(self.conn, self.user, self.client_ip(), "user.create", username, "role=" + role)
        self.json_out({"ok": True, "id": uid})

    def api_user_update(self, match, _query):
        self.require("action.users.manage")
        uid = int(match.group(1))
        user = auth.get_user(self.conn, uid)
        if not user:
            raise ApiError(404, "用户不存在")
        body = self.read_json()
        if body.get("display_name") is not None:
            self.conn.execute(
                "UPDATE users SET display_name=? WHERE id=?",
                ((body["display_name"] or "").strip() or user["username"], uid),
            )
        if body.get("status") in ("active", "disabled"):
            if uid == self.user["id"] and body["status"] == "disabled":
                raise ApiError(400, "不能停用自己")
            self.conn.execute("UPDATE users SET status=? WHERE id=?", (body["status"], uid))
        if body.get("groups") is not None:
            self.conn.execute("DELETE FROM group_members WHERE user_id=?", (uid,))
            for gid in body["groups"]:
                self.conn.execute(
                    "INSERT OR IGNORE INTO group_members(group_id, user_id) VALUES(?,?)", (int(gid), uid)
                )
        if body.get("allow") is not None or body.get("deny") is not None:
            self.conn.execute("DELETE FROM user_permissions WHERE user_id=?", (uid,))
            for code in body.get("allow") or []:
                if code in perms.PERM_CODES:
                    self.conn.execute(
                        "INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(?,?,'allow')",
                        (uid, code),
                    )
            for code in body.get("deny") or []:
                if code in perms.PERM_CODES:
                    self.conn.execute(
                        "INSERT INTO user_permissions(user_id, perm_code, effect) VALUES(?,?,'deny')",
                        (uid, code),
                    )
        db.bump_version(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "user.update", user["username"],
                 json.dumps(body, ensure_ascii=False))
        self.json_out({"ok": True})

    def api_user_reset(self, match, _query):
        self.require("action.users.resetpwd")
        uid = int(match.group(1))
        user = auth.get_user(self.conn, uid)
        if not user:
            raise ApiError(404, "用户不存在")
        body = self.read_json()
        password = body.get("password") or ""
        problem = auth.password_problem(password)
        if problem:
            raise ApiError(400, problem)
        auth.set_password(self.conn, uid, password, must_change=1)
        db.audit(self.conn, self.user, self.client_ip(), "user.resetpwd", user["username"], "")
        self.json_out({"ok": True, "temp_password": password})

    def api_users_import(self, _match, _query):
        self.require("action.users.manage")
        raw = self.read_body()
        if not raw:
            raise ApiError(400, "请选择 CSV 或 XLSX 文件")
        suffix = ".xlsx" if raw[:4] == b"PK\x03\x04" else ".csv"
        path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as fh:
                fh.write(raw)
                path = fh.name
            sheets = ingest.read_any(path)
            rows = next((rows for _name, rows in sheets if rows), None)
            if not rows:
                raise ApiError(400, "文件中没有可导入的数据")
            result = user_import.import_users(self.conn, rows)
        except ApiError:
            raise
        except ValueError as exc:
            raise ApiError(400, str(exc))
        except Exception as exc:
            raise ApiError(400, "文件解析失败：%s" % exc)
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        db.bump_version(self.conn)
        db.audit(
            self.conn, self.user, self.client_ip(), "user.import", "",
            "ok=%d fail=%d total=%d" % (len(result["created"]), len(result["errors"]), result["total"]),
        )
        self.json_out(result)

    def api_groups(self, _match, _query):
        self.require("action.users.manage")
        self.json_out({"rows": self._groups_payload()})

    def api_group_create(self, _match, _query):
        self.require("action.users.manage")
        body = self.read_json()
        name = (body.get("name") or "").strip()
        if not name:
            raise ApiError(400, "组名不能为空")
        try:
            cur = self.conn.execute(
                "INSERT INTO groups(name, description) VALUES(?,?)",
                (name, (body.get("description") or "").strip() or None),
            )
        except Exception:
            raise ApiError(400, "组名已存在")
        db.audit(self.conn, self.user, self.client_ip(), "group.create", name, "")
        self.json_out({"ok": True, "id": cur.lastrowid})

    def api_group_update(self, match, _query):
        self.require("action.users.manage")
        gid = int(match.group(1))
        row = self.conn.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
        if not row:
            raise ApiError(404, "组不存在")
        body = self.read_json()
        if body.get("name") is not None:
            self.conn.execute(
                "UPDATE groups SET name=?, description=? WHERE id=?",
                ((body["name"] or row["name"]).strip(), (body.get("description") or row["description"]), gid),
            )
        if body.get("members") is not None:
            self.conn.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
            for uid in body["members"]:
                self.conn.execute(
                    "INSERT OR IGNORE INTO group_members(group_id, user_id) VALUES(?,?)", (gid, int(uid))
                )
        if body.get("allow") is not None or body.get("deny") is not None:
            self.conn.execute("DELETE FROM group_permissions WHERE group_id=?", (gid,))
            for code in body.get("allow") or []:
                if code in perms.PERM_CODES:
                    self.conn.execute(
                        "INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(?,?,'allow')",
                        (gid, code),
                    )
            for code in body.get("deny") or []:
                if code in perms.PERM_CODES:
                    self.conn.execute(
                        "INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(?,?,'deny')",
                        (gid, code),
                    )
        db.bump_version(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "group.update", row["name"], json.dumps(body, ensure_ascii=False))
        self.json_out({"ok": True})

    def api_group_delete(self, match, _query):
        self.require("action.users.manage")
        gid = int(match.group(1))
        row = self.conn.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
        if not row:
            raise ApiError(404, "组不存在")
        self.conn.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
        self.conn.execute("DELETE FROM group_permissions WHERE group_id=?", (gid,))
        self.conn.execute("DELETE FROM groups WHERE id=?", (gid,))
        db.audit(self.conn, self.user, self.client_ip(), "group.delete", row["name"], "")
        self.json_out({"ok": True})

    def api_permissions(self, _match, _query):
        self.require("action.users.manage")
        self.json_out(
            {
                "permissions": [
                    {"code": code, "group": group, "title": title, "description": description}
                    for code, group, title, description in perms.PERMISSIONS
                ],
                "presets": {role: sorted(codes) for role, codes in perms.PRESETS.items()},
                "roles": perms.ROLE_TITLES,
                "groups": self._groups_payload(),
                "users": [
                    {
                        "id": r["id"],
                        "display_name": r["display_name"],
                        "username": r["username"],
                        "allow": [
                            x["perm_code"]
                            for x in self.conn.execute(
                                "SELECT perm_code FROM user_permissions WHERE user_id=? AND effect='allow'",
                                (r["id"],),
                            )
                        ],
                        "deny": [
                            x["perm_code"]
                            for x in self.conn.execute(
                                "SELECT perm_code FROM user_permissions WHERE user_id=? AND effect='deny'",
                                (r["id"],),
                            )
                        ],
                    }
                    for r in self.conn.execute("SELECT * FROM users ORDER BY id")
                ],
            }
        )

    def api_permission_group(self, match, _query):
        self.require("action.users.manage")
        gid = int(match.group(1))
        body = self.read_json()
        self.conn.execute("DELETE FROM group_permissions WHERE group_id=?", (gid,))
        for code in body.get("allow") or []:
            if code in perms.PERM_CODES:
                self.conn.execute(
                    "INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(?,?,'allow')", (gid, code)
                )
        for code in body.get("deny") or []:
            if code in perms.PERM_CODES:
                self.conn.execute(
                    "INSERT INTO group_permissions(group_id, perm_code, effect) VALUES(?,?,'deny')", (gid, code)
                )
        db.audit(self.conn, self.user, self.client_ip(), "perm.group", str(gid), json.dumps(body, ensure_ascii=False))
        self.json_out({"ok": True})

    def api_audit(self, _match, query):
        self.require("action.audit.view")
        query = query or {}

        def arg(name, default=""):
            return (query.get(name) or [default])[0]

        user = arg("user").strip()
        action = arg("action").strip()
        target = arg("target").strip()
        date_from = arg("date_from").strip()
        date_to = arg("date_to").strip()
        only_error = arg("only_error") in ("1", "true", "yes")
        try:
            page = max(1, int(arg("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(arg("page_size", "50") or 50)
        except ValueError:
            size = 50
        size = max(1, min(200, size))

        clauses = ["1=1"]
        params = []
        if user:
            clauses.append("LOWER(COALESCE(username,'')) LIKE ?")
            params.append("%" + user.lower() + "%")
        if action:
            matched = audit_actions.match_codes(action)
            clause = "LOWER(COALESCE(action,'')) LIKE ?"
            params.append("%" + action.lower() + "%")
            if matched:
                clause = "(" + clause + " OR action IN (" + ",".join("?" for _ in matched) + "))"
                params.extend(matched)
            clauses.append(clause)
        if target:
            clauses.append("LOWER(COALESCE(target,'')) LIKE ?")
            params.append("%" + target.lower() + "%")
        if date_from:
            clauses.append("substr(COALESCE(ts,''),1,10) >= ?")
            params.append(date_from[:10])
        if date_to:
            clauses.append("substr(COALESCE(ts,''),1,10) <= ?")
            params.append(date_to[:10])
        where = " AND ".join(clauses)
        error_clause = (
            "(LOWER(COALESCE(action,'')) LIKE '%fail%' "
            "OR LOWER(COALESCE(action,'')) LIKE '%error%' "
            "OR LOWER(COALESCE(action,'')) LIKE '%deny%')"
        )
        if only_error:
            where += " AND " + error_clause
        total = self.conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE " + where, params
        ).fetchone()["c"]
        user_total = self.conn.execute(
            "SELECT COUNT(DISTINCT COALESCE(username,'—')) AS c FROM audit_log WHERE " + where, params
        ).fetchone()["c"]
        error_total = self.conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE " + where + " AND " + error_clause, params
        ).fetchone()["c"]
        pages = max(1, (int(total) + size - 1) // size)
        page = min(page, pages)
        rows = self.conn.execute(
            "SELECT * FROM audit_log WHERE " + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
        actions = [r["action"] for r in self.conn.execute(
            "SELECT DISTINCT action FROM audit_log WHERE COALESCE(action,'')<>'' ORDER BY action"
        )]
        users = [r["username"] for r in self.conn.execute(
            "SELECT DISTINCT username FROM audit_log WHERE COALESCE(username,'')<>'' ORDER BY username"
        )]
        self.json_out(
            {
                "total": total,
                "page": page,
                "size": size,
                "pages": pages,
                "user_total": user_total,
                "error_total": error_total,
                "actions": actions,
                "action_labels": {
                    code: audit_actions.label_for(code)
                    for code in actions
                },
                "users": users,
                "filters": {
                    "user": user,
                    "action": action,
                    "target": target,
                    "date_from": date_from,
                    "date_to": date_to,
                    "only_error": only_error,
                },
                "rows": [
                    {
                        "id": r["id"],
                        "ts": r["ts"],
                        "username": r["username"],
                        "ip": r["ip"],
                        "action": r["action"],
                        "action_label": audit_actions.label_for(r["action"]),
                        "target": r["target"],
                        "detail": r["detail"],
                    }
                    for r in rows
                ],
            }
        )

    def api_audit_export(self, _match, query):
        self.require("action.audit.view")
        query = query or {}

        def arg(name, default=""):
            return (query.get(name) or [default])[0]

        user = arg("user").strip()
        action = arg("action").strip()
        target = arg("target").strip()
        date_from = arg("date_from").strip()
        date_to = arg("date_to").strip()
        only_error = arg("only_error") in ("1", "true", "yes")
        clauses = ["1=1"]
        params = []
        if user:
            clauses.append("LOWER(COALESCE(username,'')) LIKE ?")
            params.append("%" + user.lower() + "%")
        if action:
            matched = audit_actions.match_codes(action)
            clause = "LOWER(COALESCE(action,'')) LIKE ?"
            params.append("%" + action.lower() + "%")
            if matched:
                clause = "(" + clause + " OR action IN (" + ",".join("?" for _ in matched) + "))"
                params.extend(matched)
            clauses.append(clause)
        if target:
            clauses.append("LOWER(COALESCE(target,'')) LIKE ?")
            params.append("%" + target.lower() + "%")
        if date_from:
            clauses.append("substr(COALESCE(ts,''),1,10) >= ?")
            params.append(date_from[:10])
        if date_to:
            clauses.append("substr(COALESCE(ts,''),1,10) <= ?")
            params.append(date_to[:10])
        if only_error:
            clauses.append(
                "(LOWER(COALESCE(action,'')) LIKE '%fail%' "
                "OR LOWER(COALESCE(action,'')) LIKE '%error%' "
                "OR LOWER(COALESCE(action,'')) LIKE '%deny%')"
            )
        rows = self.conn.execute(
            "SELECT ts, username, ip, action, target, detail FROM audit_log WHERE "
            + " AND ".join(clauses)
            + " ORDER BY id DESC LIMIT 50000",
            params,
        ).fetchall()
        table = [["时间", "用户", "IP", "动作", "动作编码", "对象", "详情"]]
        for row in rows:
            table.append([
                row["ts"], row["username"] or "", row["ip"] or "",
                audit_actions.label_for(row["action"]), row["action"] or "",
                row["target"] or "", row["detail"] or "",
            ])
        body = exporting.csv_bytes(table)
        stamp = db.now_str().replace("-", "").replace(":", "").replace(" ", "_")
        filename = "审计日志_%s.csv" % stamp
        self._send(
            200, body, "text/csv; charset=utf-8",
            {"Content-Disposition": "attachment; filename*=UTF-8''%s" % urllib.parse.quote(filename)},
        )

    def _groups_payload(self):
        result = []
        for g in self.conn.execute("SELECT * FROM groups ORDER BY id"):
            members = [
                r["user_id"]
                for r in self.conn.execute("SELECT user_id FROM group_members WHERE group_id=?", (g["id"],))
            ]
            allow = [
                r["perm_code"]
                for r in self.conn.execute(
                    "SELECT perm_code FROM group_permissions WHERE group_id=? AND effect='allow'", (g["id"],)
                )
            ]
            deny = [
                r["perm_code"]
                for r in self.conn.execute(
                    "SELECT perm_code FROM group_permissions WHERE group_id=? AND effect='deny'", (g["id"],)
                )
            ]
            result.append(
                {
                    "id": g["id"],
                    "name": g["name"],
                    "description": g["description"],
                    "members": members,
                    "allow": allow,
                    "deny": deny,
                }
            )
        return result
