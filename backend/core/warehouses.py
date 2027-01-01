# -*- coding: utf-8 -*-
"""分公司 / 仓库维度与数据范围（M2）。

- `wh_branch`、`wh_warehouse`、`users.branch_id` 是 M3 配置页的数据底座。
- 初始种子只读 `tools/dm_sync/warehouses.json` 的仓库元数据，不预设分公司归属；
  试点前由管理员创建分公司并把仓库/账号绑定过去。
- 统一权限口径：管理员/总部看全国；普通账号只看本分公司下属且启用的仓；
  未分配分公司的普通账号看不到任何仓库数据。
"""
import json
import os
import re

from backend import paths
from backend.core import db

BASE_DIR = paths.BASE_DIR
WAREHOUSES_FILE = os.path.join(BASE_DIR, "tools", "dm_sync", "warehouses.json")
_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_WINDOW_KEYS = ("ship_tracking", "receipt_putaway")
SCOPE_TABLES = ("ship_lines", "inbound_lines")
ARCHIVE_TABLES = ("daily_archive", "labor_archive", "battery_daily_archive", "outbound_archive_snapshots")
# 波次登记/候选备注也已带 warehouse_code：只读请求自动挂 TEMP VIEW 过滤；
# 写接口不走视图（否则会拒绝写入），由 API 层显式校验并写入当前可见仓。
# 注意：order_overrides / dealer_lookup 不挂 TEMP VIEW —— 它们被 BASE_LINES 等
# 复杂查询 LEFT JOIN 且外层带 GROUP BY 时，SQLite 会把带 WHERE 的 TEMP VIEW
# 物化成子查询并对每一行做全表扫描（SCAN SUBQUERY，O(行数×映射数)），实测把
# /api/waves、/api/widgets/batch、/api/order-groups/filters 拖慢到几十秒至数分钟。
# 这两张表的所有读写 SQL 都已显式带 warehouse_code 条件（BASE_LINES、BASE_WORK_TMPL、
# rollup、API 写接口与未映射经销商统计），不依赖 TEMP VIEW 做隔离。
WAVE_SCOPE_TABLES = ("wave_registry", "wave_candidate_notes")
# 按仓库隔离的业务配置表：只读请求自动挂 TEMP VIEW 过滤；写接口显式写入目标仓库。
CONFIG_SCOPE_TABLES = (
    "dealer_map", "zone_names",
    "battery_dealer_map", "battery_sales_history",
    "labor_group_members", "work_breaks", "labor_adjust", "labor_remarks",
    "route_settings", "route_owners", "alert_templates", "warehouse_shifts", "notifications",
    "dashboards",
)
READ_SCOPE_TABLES = SCOPE_TABLES + ARCHIVE_TABLES + WAVE_SCOPE_TABLES + CONFIG_SCOPE_TABLES


class WarehouseError(ValueError):
    pass


def _now():
    return db.now_str()


def load_seed_warehouses(path=None):
    """读取迁移期种子文件（warehouses.json）；文件缺失/非法时明确报错。"""
    source = path or WAREHOUSES_FILE
    try:
        with open(source, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        raise WarehouseError("读取仓库种子失败：%s" % exc) from exc
    items = payload.get("warehouses") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        raise WarehouseError("仓库种子为空或格式错误")
    return items


def seed_warehouses(conn, path=None):
    """幂等种入 16 仓。只插入缺失仓，不覆盖管理员后续修改；branch_id 留空。"""
    items = load_seed_warehouses(path)
    now = _now()
    added = 0
    for item in items:
        if not isinstance(item, dict):
            raise WarehouseError("仓库种子条目必须是对象")
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        schema_name = str(item.get("schema") or item.get("schema_name") or "").strip()
        if not _CODE_RE.match(code) or not name or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", schema_name):
            raise WarehouseError("仓库种子字段非法：%s" % item)
        existing = conn.execute("SELECT id FROM wh_warehouse WHERE code=?", (code,)).fetchone()
        if existing:
            continue
        window_days = item.get("default_window_days") or {}
        if not isinstance(window_days, dict):
            raise WarehouseError("仓库 %s default_window_days 必须是对象" % code)
        for qcode, days in window_days.items():
            if (
                qcode not in _WINDOW_KEYS
                or isinstance(days, bool)
                or not isinstance(days, int)
                or days < 1
                or days > 90
            ):
                raise WarehouseError("仓库 %s 的 default_window_days 非法" % code)
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, ds_id, branch_id, enabled, priority, "
            "legacy_code, legacy_wh_no, default_window_days, note, created_at, updated_at) "
            "VALUES(?,?,?,?,NULL,1,?,?,?,?,?,?,?)",
            (
                code,
                name,
                schema_name,
                int(item.get("ds_id") if item.get("ds_id") is not None else 5),
                item.get("priority"),
                None if item.get("legacy_code") is None else str(item.get("legacy_code")),
                None if item.get("legacy_wh_no") is None else str(item.get("legacy_wh_no")),
                json.dumps(window_days, ensure_ascii=False, sort_keys=True),
                "初始种子（branch_id 待管理员配置）",
                now,
                now,
            ),
        )
        added += 1
    return {"added": added, "total": len(items)}


def ensure_seeded(conn, path=None):
    """首次初始化时种入仓库；flag 防止管理员删除/改名后被重新种回。"""
    row = conn.execute("SELECT value FROM meta WHERE key='wh_seed_v1'").fetchone()
    if row and row["value"] == "1":
        return {"seeded": False}
    result = seed_warehouses(conn, path)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('wh_seed_v1','1') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    )
    return {"seeded": True, "added": result["added"]}


def _row_to_wh(row):
    if row is None:
        return None
    item = dict(row)
    raw = item.get("default_window_days")
    try:
        item["default_window_days"] = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        item["default_window_days"] = {}
    return item


def list_warehouses(conn, enabled_only=False):
    sql = (
        "SELECT w.*, b.name AS branch_name FROM wh_warehouse w "
        "LEFT JOIN wh_branch b ON b.id = w.branch_id"
    )
    if enabled_only:
        sql += " WHERE w.enabled = 1"
    sql += " ORDER BY COALESCE(w.priority, 999999), w.code"
    return [_row_to_wh(row) for row in conn.execute(sql)]


def get_warehouse(conn, code):
    row = conn.execute(
        "SELECT w.*, b.name AS branch_name FROM wh_warehouse w "
        "LEFT JOIN wh_branch b ON b.id = w.branch_id WHERE w.code=?",
        (str(code or "").strip(),),
    ).fetchone()
    return _row_to_wh(row)


def list_branches(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM wh_branch ORDER BY id")]


def get_branch(conn, branch_id):
    if branch_id is None:
        return None
    row = conn.execute("SELECT * FROM wh_branch WHERE id=?", (int(branch_id),)).fetchone()
    return dict(row) if row else None


def set_user_branch(conn, user_id, branch_id):
    """给账号设置所属分公司；branch_id=None 表示清空（普通账号默认看不到数据）。"""
    if branch_id is not None:
        branch_id = int(branch_id)
        if not conn.execute("SELECT 1 FROM wh_branch WHERE id=?", (branch_id,)).fetchone():
            raise WarehouseError("分公司不存在")
    cur = conn.execute("UPDATE users SET branch_id=? WHERE id=?", (branch_id, int(user_id)))
    if cur.rowcount == 0:
        raise WarehouseError("账号不存在")
    return True


def get_user_branch_id(conn, user_id):
    row = conn.execute("SELECT branch_id FROM users WHERE id=?", (int(user_id),)).fetchone()
    return None if row is None else row["branch_id"]


def is_hq_user(conn, user_id):
    """总部全国视野判定：优先看 scope.all_warehouses（显式 deny 一定非总部），
    未配置该权限项时兼容存量仅持有 action.users.manage 的总部账号。"""
    from backend.core import auth

    uid = int(user_id)
    eff = auth.effective_permissions(conn, uid)
    if "scope.all_warehouses" in eff:
        return True
    if auth.is_perm_explicitly_denied(conn, uid, "scope.all_warehouses"):
        return False
    return "action.users.manage" in eff


def enabled_warehouse_codes(conn):
    return [row["code"] for row in conn.execute(
        "SELECT code FROM wh_warehouse WHERE enabled=1 ORDER BY COALESCE(priority, 999999), code"
    )]


def effective_warehouse_codes(conn, user):
    """返回账号可见仓库编码列表（列表同时代表“总部=全部启用仓”）。"""
    if not user or user["id"] is None:
        return []
    uid = int(user["id"])
    if is_hq_user(conn, uid):
        base = enabled_warehouse_codes(conn)
    else:
        row = conn.execute("SELECT branch_id FROM users WHERE id=?", (uid,)).fetchone()
        if row is None or row["branch_id"] is None:
            return []
        base = [r["code"] for r in conn.execute(
            "SELECT code FROM wh_warehouse WHERE enabled=1 AND branch_id=? "
            "ORDER BY COALESCE(priority, 999999), code",
            (row["branch_id"],),
        )]
    selected = str(user.get("selected_warehouse") or "").strip() if isinstance(user, dict) else ""
    if selected:
        return [code for code in base if code == selected]
    return base


def cache_scope_key(conn, user):
    """返回只读组件结果缓存可用的仓库范围指纹。

    组件取数实际通过请求连接上的 TEMP VIEW 按仓库过滤；同一范围的账号看到的数据
    完全相同，可以共享一份缓存。总部未选仓时 TEMP VIEW 不设过滤（含停用仓历史行），
    必须与“恰好拥有相同启用仓列表”的分公司账号区分开，因此单独记作 ``all``。
    普通/已选仓账号按排序后的有效仓编码记作 ``codes:...``；切仓或换分公司自然隔离。
    未登录用户不参与共享，返回 ``None``（调用方回退到按账号隔离）。
    """
    if not user:
        return None
    if not isinstance(user, dict):
        try:
            user = dict(user)
        except Exception:  # noqa: BLE001 - 非映射对象不参与共享
            return None
    if user.get("id") is None:
        return None
    uid = int(user["id"])
    selected = str(user.get("selected_warehouse") or "").strip()
    if is_hq_user(conn, uid) and not selected:
        return "all"
    codes = effective_warehouse_codes(conn, user)
    return "codes:" + ",".join(sorted(codes))


def scope_clause(conn, user, column="warehouse_code", alias=""):
    """统一范围过滤入口，返回 (SQL 片段, 参数列表)。

    - 总部/管理员：("", [])，不加仓限制；
    - 普通账号：限制在本分公司启用仓；无分公司/无仓时返回 " AND 1=0"。
    `column` 可为 `warehouse_code` 或 `alias.warehouse_code`，不在白名单直接报错。
    旧自游范围（区域/承运商等）在调用方继续取交集。
    """
    col = str(column or "")
    if alias:
        col = "%s.%s" % (alias, col)
    if not _IDENT_RE.match(col):
        raise WarehouseError("非法的仓库范围列名")
    selected = str((user or {}).get("selected_warehouse") or "").strip() if isinstance(user, dict) else ""
    if is_hq_user(conn, int(user["id"]) if user else -1) and not selected:
        return "", []
    codes = effective_warehouse_codes(conn, user)
    if not codes:
        return " AND 1=0", []
    marks = ",".join("?" * len(codes))
    return " AND %s IN (%s)" % (col, marks), codes


def user_can_access_warehouse(conn, user, code):
    """当前账号是否有权读写指定仓库的数据（写接口逐行校验用）。

    `user` 既可能是登录态里的 `sqlite3.Row`，也可能是测试/选仓后转换过的 dict，
    这里统一按索引取 id（Row 不支持 `.get`，只有 dict 才做可选字段判断）。
    """
    code = str(code or "").strip()
    if not code or not user:
        return False
    uid = user["id"]
    if uid is None:
        return False
    uid = int(uid)
    selected = str(user.get("selected_warehouse") or "").strip() if isinstance(user, dict) else ""
    if is_hq_user(conn, uid) and not selected:
        return True
    return code in effective_warehouse_codes(conn, user)


def user_scope(conn, user):
    """给 API 返回的权限描述。"""
    codes = effective_warehouse_codes(conn, user)
    uid = int(user["id"]) if user and user["id"] is not None else None
    return {
        "is_hq": bool(uid is not None and is_hq_user(conn, uid)),
        "branch_id": None if uid is None else get_user_branch_id(conn, uid),
        "warehouse_codes": codes,
    }


def _sql_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _sync_scope_views(conn, tables, where):
    """把连接上的仓库范围 TEMP VIEW 同步到目标集合。

    同范围的连续请求（同一 keepalive 连接、同一账号/仓库）不再反复 DROP/CREATE：
    SQLite 每次 DDL 都会推进 schema_cookie，让连接内所有已编译 SQL 的执行计划
    全部作废重解析。这里先比对 temp 视图 SQL，完全一致时零 DDL 直接返回。
    """
    for table in READ_SCOPE_TABLES:
        if not re.match(r"^[a-z_][a-z0-9_]*$", table):
            raise WarehouseError("非法的范围视图表名")
    for table in tables:
        if not re.match(r"^[a-z_][a-z0-9_]*$", table):
            raise WarehouseError("非法的范围视图表名")
    desired = {}
    for table in tables:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            continue
        # SQLite 会把 TEMP 视图的建表语句规范化成不带 TEMP 前缀的文本；
        # 比对时使用同样的写法，避免每次请求都被判定为“不一致”而重建。
        desired[table] = "CREATE VIEW %s AS SELECT * FROM main.%s WHERE %s" % (
            table, table, where
        )
    try:
        current = {
            row[0]: (row[1] or "")
            for row in conn.execute("SELECT name, sql FROM sqlite_temp_master WHERE type='view'")
        }
    except Exception:  # noqa: BLE001 - 极简库/异常连接按无视图处理
        current = {}
    relevant = {t: current[t] for t in READ_SCOPE_TABLES if t in current}
    if relevant == desired:
        return False
    for table in READ_SCOPE_TABLES:
        conn.execute("DROP VIEW IF EXISTS temp.%s" % table)
    for table, sql in desired.items():
        # 实际建 TEMP 视图；比对用的文本保持与 sqlite_temp_master 一致（无 TEMP 前缀）。
        conn.execute("CREATE TEMP " + sql[7:])
    return True


def install_session_scope(conn, user, tables=SCOPE_TABLES):
    """在请求连接上安装仓库范围的 TEMP VIEW（M3 统一读取入口）。

    SQLite 的 TEMP 对象优先级高于 main，因此现有页面、组件、导出和打印里的
    `FROM ship_lines` / `FROM inbound_lines` 都会自动经过同一层范围过滤，不需要
    每条 SQL 各自拼条件。管理员/总部不受限；普通账号只看到本分公司启用的仓，
    未分配分公司或没有启用仓时视图返回空集（fail closed）。

    仅用于只读业务请求。PDF 导出、机器人 DM 写入、旧文件导入不走用户会话，
    不调用本函数；若普通账号调用写 `ship_lines`/`inbound_lines` 的接口，TEMP
    VIEW 会拒绝修改，这是有意的保护。

    连接会被 keepalive 在不同请求/账号间复用：同范围连续只读请求保持视图不动
    （零 DDL）；范围变化时由 `_sync_scope_views` 同步；写请求结束由
    `clear_session_scope` 清掉，避免后续落账 UPDATE main 表落到视图上。
    """
    if user is None:
        _sync_scope_views(conn, (), "")
        return {"unrestricted": True, "warehouse_codes": []}
    selected = str(user.get("selected_warehouse") or "").strip() if isinstance(user, dict) else ""
    if is_hq_user(conn, int(user["id"])) and not selected:
        _sync_scope_views(conn, (), "")
        return {"unrestricted": True, "warehouse_codes": []}
    codes = effective_warehouse_codes(conn, user)
    if codes:
        in_list = ",".join(_sql_literal(code) for code in codes)
        where = "warehouse_code IN (%s)" % in_list
    else:
        where = "0"
    _sync_scope_views(conn, tables, where)
    return {"unrestricted": False, "warehouse_codes": codes}


def install_codes_scope(conn, codes, tables=READ_SCOPE_TABLES):
    """按给定仓库编码列表在当前连接上安装范围 TEMP VIEW（供后台只读刷新线程复用）。"""
    clean = [str(c).strip() for c in (codes or []) if str(c or "").strip()]
    if clean:
        in_list = ",".join(_sql_literal(code) for code in clean)
        where = "warehouse_code IN (%s)" % in_list
    else:
        where = "0"
    _sync_scope_views(conn, tables, where)
    return {"unrestricted": False, "warehouse_codes": clean}


def clear_session_scope(conn, tables=READ_SCOPE_TABLES):
    for table in READ_SCOPE_TABLES:
        if not re.match(r"^[a-z_][a-z0-9_]*$", table):
            raise WarehouseError("非法的范围视图表名")
    for table in tables:
        if not re.match(r"^[a-z_][a-z0-9_]*$", table):
            raise WarehouseError("非法的范围视图表名")
        conn.execute("DROP VIEW IF EXISTS temp.%s" % table)
