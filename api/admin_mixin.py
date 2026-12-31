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

    def _is_hq_admin(self):
        return wh.is_hq_user(self.conn, self.user["id"])

    def _require_hq_admin(self, msg="仅总部管理员可执行此操作"):
        self.require("action.users.manage")
        if not self._is_hq_admin():
            raise ApiError(403, msg)

    def _caller_branch_id(self):
        bid = wh.get_user_branch_id(self.conn, self.user["id"])
        if bid is None:
            raise ApiError(403, "当前分公司管理员未绑定所属分公司")
        return int(bid)

    def _check_branch_manageable(self, target_branch_id, target_uid=None):
        if self._is_hq_admin():
            return
        my_bid = self._caller_branch_id()
        if target_uid is not None and wh.is_hq_user(self.conn, target_uid):
            raise ApiError(403, "无权管理总部管理员账号")
        if target_branch_id is None or int(target_branch_id) != my_bid:
            raise ApiError(403, "仅可管理本分公司账号")

    def _check_no_hq_escalation(self, role=None, allow=None, group_ids=None):
        if self._is_hq_admin():
            return
        if role == "admin":
            raise ApiError(403, "分公司管理员不能创建总部管理员角色")
        if allow and "scope.all_warehouses" in set(allow):
            raise ApiError(403, "无权授予全部仓库（总部）权限")
        for gid in group_ids or []:
            has_hq = self.conn.execute(
                "SELECT 1 FROM group_permissions WHERE group_id=? AND perm_code='scope.all_warehouses' AND effect='allow' LIMIT 1",
                (int(gid),),
            ).fetchone()
            if has_hq:
                raise ApiError(403, "无权将用户加入含总部全国视野权限的用户组")

    def api_users(self, _match, query):
        self.require("action.users.manage")
        if self._is_hq_admin():
            rows = self.conn.execute(
                "SELECT u.*, b.name AS branch_name FROM users u "
                "LEFT JOIN wh_branch b ON b.id=u.branch_id ORDER BY u.id"
            ).fetchall()
        else:
            my_bid = self._caller_branch_id()
            rows = self.conn.execute(
                "SELECT u.*, b.name AS branch_name FROM users u "
                "LEFT JOIN wh_branch b ON b.id=u.branch_id WHERE u.branch_id=? ORDER BY u.id",
                (my_bid,),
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
        # 服务端筛选/分页（账号数量大时前端不再一次渲染全部）；普通用户与组弹窗仍可拿全量简表。
        query = query or {}
        q = (query.get("q") or [""])[0].strip().lower()
        status = (query.get("status") or [""])[0].strip()
        branch_raw = (query.get("branch_id") or [""])[0].strip()
        group_raw = (query.get("group_id") or [""])[0].strip()
        must_change = (query.get("must_change") or [""])[0] == "1"
        sort = (query.get("sort") or ["id"])[0].strip()
        order = (query.get("order") or ["asc"])[0].strip().lower()

        def matches(item):
            if status and item["status"] != status:
                return False
            if must_change and not item["must_change_pwd"]:
                return False
            if branch_raw:
                if branch_raw == "none":
                    if item["branch_id"] is not None:
                        return False
                elif str(item["branch_id"] or "") != branch_raw:
                    return False
            if group_raw:
                try:
                    gid = int(group_raw)
                except ValueError:
                    return False
                if not any(g["id"] == gid for g in item["groups"]):
                    return False
            if q:
                hay = " ".join([
                    item["username"] or "",
                    item["display_name"] or "",
                    item["branch_name"] or "",
                    " ".join(g["name"] for g in item["groups"]),
                ]).lower()
                if q not in hay:
                    return False
            return True

        all_rows = [item for item in result if matches(item)]
        sort_keys = {
            "id": lambda x: x["id"],
            "username": lambda x: (x["username"] or "").lower(),
            "display_name": lambda x: (x["display_name"] or "").lower(),
            "last_login_at": lambda x: x["last_login_at"] or "",
            "status": lambda x: x["status"] or "",
        }
        key_fn = sort_keys.get(sort, sort_keys["id"])
        all_rows.sort(key=key_fn, reverse=(order == "desc"))

        try:
            page = max(1, int((query.get("page") or ["1"])[0]))
        except ValueError:
            page = 1
        explicit_size = "page_size" in query and bool((query.get("page_size") or [""])[0])
        try:
            size = int((query.get("page_size") or ["50"])[0])
        except ValueError:
            size = 50
        size = max(1, min(200, size))
        total = len(all_rows)
        # 兼容旧调用（不带分页参数时返回全量，smoke_test 等脚本依赖）
        if not explicit_size and "page" not in query:
            size = max(1, total)
            page = 1
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        start = (page - 1) * size
        paged = all_rows[start : start + size]
        self.json_out({
            "rows": paged,
            "total": total,
            "page": page,
            "size": size,
            "pages": pages,
            "all_total": len(result),
            "all_users": [
                {"id": item["id"], "username": item["username"], "display_name": item["display_name"],
                 "status": item["status"]}
                for item in result
            ],
            "all_active": sum(1 for item in result if item["status"] == "active"),
            "all_must_change": sum(1 for item in result if item["must_change_pwd"]),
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
        self._check_no_hq_escalation(role=role, allow=body.get("allow"), group_ids=body.get("groups"))
        branch_id = None
        if not self._is_hq_admin():
            my_bid = self._caller_branch_id()
            if body.get("branch_id") not in (None, "") and int(body.get("branch_id")) != my_bid:
                raise ApiError(403, "仅可为本分公司创建账号")
            branch_id = my_bid
        elif body.get("branch_id") not in (None, ""):
            if not wh.get_branch(self.conn, body.get("branch_id")):
                raise ApiError(400, "所属分公司不存在")
            branch_id = int(body.get("branch_id"))
        uid = auth.create_user(
            self.conn, username, (body.get("display_name") or username).strip(),
            password, role=role, must_change=1,
        )
        if branch_id is not None:
            wh.set_user_branch(self.conn, uid, branch_id)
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
            if not self._is_hq_admin():
                self.conn.execute(
                    "INSERT OR REPLACE INTO user_permissions(user_id, perm_code, effect) VALUES(?,'scope.all_warehouses','deny')",
                    (uid,),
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
        self._check_branch_manageable(user["branch_id"], target_uid=uid)
        body = self.read_json()
        self._check_no_hq_escalation(allow=body.get("allow"), group_ids=body.get("groups"))
        if not self._is_hq_admin() and "branch_id" in body:
            my_bid = self._caller_branch_id()
            if body.get("branch_id") in (None, "") or int(body.get("branch_id")) != my_bid:
                raise ApiError(403, "分公司管理员不能更改账号所属分公司")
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
            if not self._is_hq_admin():
                self.conn.execute(
                    "INSERT OR REPLACE INTO user_permissions(user_id, perm_code, effect) VALUES(?,'scope.all_warehouses','deny')",
                    (uid,),
                )
        if "branch_id" in body:
            branch_value = body.get("branch_id")
            if branch_value not in (None, ""):
                if not wh.get_branch(self.conn, branch_value):
                    raise ApiError(400, "所属分公司不存在")
                branch_value = int(branch_value)
            else:
                branch_value = None
            wh.set_user_branch(self.conn, uid, branch_value)
        db.bump_version(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "user.update", user["username"],
                 json.dumps(body, ensure_ascii=False))
        self.json_out({"ok": True})

    def api_users_batch(self, _match, _query):
        """批量改分公司/启停/加入或移出用户组。"""
        self._require_hq_admin("仅总部管理员可批量变更用户")
        body = self.read_json()
        ids = []
        for raw in body.get("ids") or []:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                continue
        ids = sorted(set(ids))
        if not ids:
            raise ApiError(400, "请选择至少一个用户")
        action = (body.get("action") or "").strip()
        marks = ",".join("?" * len(ids))
        existing = {
            row["id"]: row["username"]
            for row in self.conn.execute(
                "SELECT id, username FROM users WHERE id IN (%s)" % marks, ids
            )
        }
        if not existing:
            raise ApiError(404, "用户不存在")
        updated = 0
        if action == "branch":
            branch_value = body.get("branch_id")
            if branch_value not in (None, ""):
                if not wh.get_branch(self.conn, branch_value):
                    raise ApiError(400, "所属分公司不存在")
                branch_value = int(branch_value)
            else:
                branch_value = None
            for uid in existing:
                wh.set_user_branch(self.conn, uid, branch_value)
                updated += 1
            audit_detail = "branch_id=%s" % branch_value
        elif action == "status":
            status = body.get("status")
            if status not in ("active", "disabled"):
                raise ApiError(400, "状态只能是 active 或 disabled")
            for uid in existing:
                if uid == self.user["id"] and status == "disabled":
                    raise ApiError(400, "不能停用自己")
            for uid in existing:
                self.conn.execute("UPDATE users SET status=? WHERE id=?", (status, uid))
                updated += 1
            audit_detail = "status=%s" % status
        elif action in ("add_group", "remove_group"):
            try:
                gid = int(body.get("group_id"))
            except (TypeError, ValueError):
                raise ApiError(400, "缺少 group_id")
            if not self.conn.execute("SELECT 1 FROM groups WHERE id=?", (gid,)).fetchone():
                raise ApiError(404, "用户组不存在")
            for uid in existing:
                if action == "add_group":
                    self.conn.execute(
                        "INSERT OR IGNORE INTO group_members(group_id, user_id) VALUES(?,?)", (gid, uid)
                    )
                else:
                    self.conn.execute(
                        "DELETE FROM group_members WHERE group_id=? AND user_id=?", (gid, uid)
                    )
                updated += 1
            audit_detail = "group_id=%s" % gid
        else:
            raise ApiError(400, "不支持的批量操作")
        db.bump_version(self.conn)
        db.audit(
            self.conn, self.user, self.client_ip(), "user.batch", ",".join(existing.values()),
            "%s %s updated=%d by=%s" % (action, audit_detail, updated, self.user["username"]),
        )
        self.json_out({"ok": True, "updated": updated})

    def api_user_reset(self, match, _query):
        self.require("action.users.resetpwd")
        uid = int(match.group(1))
        user = auth.get_user(self.conn, uid)
        if not user:
            raise ApiError(404, "用户不存在")
        self._check_branch_manageable(user["branch_id"], target_uid=uid)
        body = self.read_json()
        password = body.get("password") or ""
        problem = auth.password_problem(password)
        if problem:
            raise ApiError(400, problem)
        auth.set_password(self.conn, uid, password, must_change=1)
        db.audit(self.conn, self.user, self.client_ip(), "user.resetpwd", user["username"], "")
        self.json_out({"ok": True, "temp_password": password})

    def api_users_import(self, _match, _query):
        self._require_hq_admin("仅总部管理员可批量导入用户")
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
        self._require_hq_admin("仅总部管理员可创建全局用户组")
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
        gid = cur.lastrowid
        for uid in body.get("members") or []:
            self.conn.execute(
                "INSERT OR IGNORE INTO group_members(group_id, user_id) VALUES(?,?)", (gid, int(uid))
            )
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
        db.audit(self.conn, self.user, self.client_ip(), "group.create", name, "")
        self.json_out({"ok": True, "id": gid})

    def api_group_update(self, match, _query):
        self._require_hq_admin("仅总部管理员可修改全局用户组")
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
        self._require_hq_admin("仅总部管理员可删除全局用户组")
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
                    for r in (
                        self.conn.execute("SELECT * FROM users ORDER BY id")
                        if self._is_hq_admin()
                        else self.conn.execute(
                            "SELECT * FROM users WHERE branch_id=? ORDER BY id",
                            (self._caller_branch_id(),),
                        )
                    )
                ],
            }
        )

    def api_permission_group(self, match, _query):
        self._require_hq_admin("仅总部管理员可修改全局用户组权限")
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
        if not self._is_hq_admin():
            clauses.append(
                "COALESCE(user_id, -1) IN (SELECT id FROM users WHERE branch_id=?)"
            )
            params.append(self._caller_branch_id())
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
        if self._is_hq_admin():
            users = [r["username"] for r in self.conn.execute(
                "SELECT DISTINCT username FROM audit_log WHERE COALESCE(username,'')<>'' ORDER BY username"
            )]
        else:
            users = [r["username"] for r in self.conn.execute(
                "SELECT DISTINCT username FROM audit_log WHERE COALESCE(username,'')<>'' "
                "AND COALESCE(user_id, -1) IN (SELECT id FROM users WHERE branch_id=?) "
                "ORDER BY username",
                (self._caller_branch_id(),),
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
        if not self._is_hq_admin():
            clauses.append(
                "COALESCE(user_id, -1) IN (SELECT id FROM users WHERE branch_id=?)"
            )
            params.append(self._caller_branch_id())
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
