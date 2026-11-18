# -*- coding: utf-8 -*-
"""批量导入用户：解析 CSV/XLSX 行、逐行校验并创建账号。

文件格式（表头大小写/空格不敏感）：
    账号,姓名,初始密码,角色,用户组,状态

- 账号必填，3-32 位字母数字下划线点横线。
- 密码留空时生成临时密码；用户首次登录强制改密。
- 角色为空默认 viewer；用户组为空不加入任何组，未知组只提示不阻塞。
- 单文件最多 1000 行；行级错误跳过该行，其余行继续。
"""
import re

from backend.core import auth

MAX_ROWS = 1000
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

ALIASES = {
    "username": ("账号", "用户名", "登录名", "username", "account"),
    "display_name": ("姓名", "显示名", "显示名称", "name", "display_name"),
    "password": ("初始密码", "密码", "password"),
    "role": ("角色", "初始角色", "role"),
    "groups": ("用户组", "所属用户组", "组", "groups", "group"),
    "status": ("状态", "status"),
}

ROLE_MAP = {
    "admin": "admin",
    "管理员": "admin",
    "editor": "editor",
    "登记员": "editor",
    "编辑": "editor",
    "viewer": "viewer",
    "只读": "viewer",
    "查看": "viewer",
}

STATUS_MAP = {
    "active": "active",
    "启用": "active",
    "正常": "active",
    "disabled": "disabled",
    "停用": "disabled",
    "禁用": "disabled",
}


def _norm(value):
    text = str(value or "").strip().lower()
    return re.sub(r"[\s_\-（）()]+", "", text)


def _cell(row, mapping, key):
    index = mapping.get(key)
    if index is None or index >= len(row):
        return ""
    return str(row[index] if row[index] is not None else "").strip()


def _find_header(rows):
    """在前 5 行内找到包含「账号」列的表头，返回 (行下标, 字段->列下标)。"""
    wanted = {key: {_norm(alias) for alias in values} for key, values in ALIASES.items()}
    for index, row in enumerate(rows[:5]):
        mapping = {}
        for col, cell in enumerate(row):
            label = _norm(cell)
            if not label:
                continue
            for key, aliases in wanted.items():
                if key not in mapping and label in aliases:
                    mapping[key] = col
                    break
        if "username" in mapping:
            return index, mapping
    raise ValueError("缺少「账号」列，请使用模板表头：账号,姓名,初始密码,角色,用户组,状态")


def _split_groups(value):
    names = []
    for item in re.split(r"[,，、;；]+", value or ""):
        name = item.strip()
        if name and name not in names:
            names.append(name)
    return names


def import_users(conn, rows):
    """rows 为二维表（含表头）。返回 created/errors/warnings/total。"""
    rows = [list(row) for row in (rows or []) if any(str(cell or "").strip() for cell in row)]
    if not rows:
        raise ValueError("文件为空")
    header_index, mapping = _find_header(rows)
    data = rows[header_index + 1:]
    if len(data) > MAX_ROWS:
        raise ValueError("单次最多导入 %d 行，当前 %d 行" % (MAX_ROWS, len(data)))

    groups = {
        row["name"]: row["id"]
        for row in conn.execute("SELECT id, name FROM groups")
    }
    created, errors, warnings = [], [], []
    seen = set()
    valid = []
    total = 0

    for offset, row in enumerate(data, start=header_index + 1):
        if not any(str(cell or "").strip() for cell in row):
            continue
        total += 1
        row_no = offset + 1
        username = _cell(row, mapping, "username")
        display_name = _cell(row, mapping, "display_name") or username
        password = _cell(row, mapping, "password")
        role_text = _cell(row, mapping, "role")
        status_text = _cell(row, mapping, "status")
        group_names = _split_groups(_cell(row, mapping, "groups"))

        if not USERNAME_RE.match(username):
            errors.append({"row": row_no, "username": username, "message": "账号需为 3-32 位字母/数字/下划线/点/横线"})
            continue
        if username in seen:
            errors.append({"row": row_no, "username": username, "message": "文件中账号重复"})
            continue
        seen.add(username)
        if auth.get_user_by_username(conn, username):
            errors.append({"row": row_no, "username": username, "message": "账号已存在"})
            continue

        role = ROLE_MAP.get(_norm(role_text) or "viewer")
        if role is None:
            errors.append({"row": row_no, "username": username, "message": "角色只能是 管理员/登记员/只读"})
            continue
        status = STATUS_MAP.get(_norm(status_text) or "active")
        if status is None:
            errors.append({"row": row_no, "username": username, "message": "状态只能是 启用/停用"})
            continue

        if password:
            problem = auth.password_problem(password)
            if problem:
                errors.append({"row": row_no, "username": username, "message": problem})
                continue
        else:
            password = auth.random_password()

        row_groups = []
        for name in group_names:
            if name in groups:
                row_groups.append(name)
            else:
                warnings.append({"row": row_no, "message": "用户组「%s」不存在，已跳过" % name})

        valid.append({
            "row": row_no,
            "username": username,
            "display_name": display_name,
            "password": password,
            "role": role,
            "status": status,
            "groups": row_groups,
        })

    conn.execute("SAVEPOINT user_import")
    try:
        for item in valid:
            uid = auth.create_user(
                conn, item["username"], item["display_name"], item["password"],
                role=item["role"], must_change=1,
            )
            for name in item["groups"]:
                conn.execute(
                    "INSERT OR IGNORE INTO group_members(group_id, user_id) VALUES(?,?)",
                    (groups[name], uid),
                )
            if item["status"] == "disabled":
                conn.execute("UPDATE users SET status='disabled' WHERE id=?", (uid,))
            created.append({
                "row": item["row"],
                "username": item["username"],
                "display_name": item["display_name"],
                "role": item["role"],
                "groups": item["groups"],
                "password": item["password"],
            })
        conn.execute("RELEASE user_import")
    except Exception:
        conn.execute("ROLLBACK TO user_import")
        conn.execute("RELEASE user_import")
        raise

    return {
        "created": created,
        "errors": errors,
        "warnings": warnings,
        "total": total,
    }
