# -*- coding: utf-8 -*-
"""线路超时预警：下班时间、预警模板、判定、站内通知。

判定口径：
  - 完成 = 该线路当天已登记订单组的**复核完成率 100%**（按行数，check_time 非空）
  - 每条线路的预警时间 = 当日所选模板里该线路配置的预警时间（绝对时间，不随下班时间换算）
  - 提前提醒：now >= 预警时间，每个「天+线路+级别+预警时间」只发一次
  - 超时告警：now >= 线路主仓下班时间，按 15 分钟桶去重重复发送，直到完成或跨天
  - 接收人：线路负责人（route_owners）；没配负责人时兜底发管理员
"""
from datetime import datetime

from backend.core import db
from backend.domain import rules

DEFAULT_OFF_TIME = "17:30"     # 仅用于展示与「超时」判定
DEFAULT_WARN_TIME = "17:00"    # 模板兜底行的默认预警时间（绝对时间）

DEFAULT_DEADLINE_AM = "12:00"
DEFAULT_DEADLINE_PM = "17:00"
DEFAULT_DEADLINE_OTHER = "16:00"


def default_deadline(route):
    """兼容旧数据：给新建的 route_settings 行一个初始截止时间（不再参与计算）。"""
    name = route or ""
    if name.startswith("上午"):
        return DEFAULT_DEADLINE_AM
    if name.startswith("下午"):
        return DEFAULT_DEADLINE_PM
    return DEFAULT_DEADLINE_OTHER


def _fmt_minutes(minutes):
    minutes = int(minutes) % (24 * 60)
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def _minutes_since_midnight(text):
    try:
        hour, minute = str(text).split(":")[:2]
        return int(hour) * 60 + int(minute)
    except (ValueError, AttributeError):
        return None


def ensure_settings(conn, routes):
    """给新出现的线路补一条默认设置（已存在的不动）。"""
    now = db.now_str()
    changed = False
    for route in routes:
        row = conn.execute("SELECT route FROM route_settings WHERE route=?", (route,)).fetchone()
        if row:
            continue
        conn.execute(
            "INSERT INTO route_settings(route, deadline, enabled, updated_at) VALUES(?,?,1,?)",
            (route, default_deadline(route), now),
        )
        changed = True
    return changed


def settings(conn):
    rows = conn.execute(
        "SELECT r.route, r.deadline, r.enabled FROM route_settings r ORDER BY r.route"
    ).fetchall()
    owners = {}
    for row in conn.execute(
        "SELECT ro.route, ro.user_id, u.username, u.display_name FROM route_owners ro "
        "LEFT JOIN users u ON u.id = ro.user_id ORDER BY ro.user_id"
    ):
        owners.setdefault(row["route"], []).append(
            {"id": row["user_id"], "username": row["username"], "display_name": row["display_name"]}
        )
    return [
        {
            "route": r["route"],
            "deadline": r["deadline"],
            "enabled": bool(r["enabled"]),
            "owners": owners.get(r["route"], []),
        }
        for r in rows
    ]


# ---------------------------------------------------------------- 预警模板
def templates(conn):
    """全部模板；线路行里带配置好的预警时间（绝对时间）。"""
    lines = {}
    for row in conn.execute(
        "SELECT template_id, route, warn_time FROM alert_template_lines "
        "ORDER BY CASE WHEN route='' THEN 1 ELSE 0 END, route"
    ):
        warn = str(row["warn_time"] or "").strip() or DEFAULT_WARN_TIME
        lines.setdefault(row["template_id"], []).append(
            {
                "route": row["route"] or "",
                "warn_time": warn,
            }
        )
    result = []
    for row in conn.execute(
        "SELECT id, name, is_default, updated_at FROM alert_templates "
        "ORDER BY is_default DESC, id"
    ):
        result.append(
            {
                "id": row["id"],
                "name": row["name"],
                "is_default": bool(row["is_default"]),
                "updated_at": row["updated_at"],
                "lines": lines.get(row["id"], []),
            }
        )
    return result


def default_template_id(conn):
    row = conn.execute(
        "SELECT id FROM alert_templates ORDER BY is_default DESC, id LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def shift_map(conn, biz_date):
    return {
        row["warehouse"]: {"off_time": row["off_time"], "template_id": row["template_id"]}
        for row in conn.execute(
            "SELECT warehouse, off_time, template_id FROM warehouse_shifts WHERE biz_date=?",
            (biz_date,),
        )
    }


def warehouse_rows(conn, biz_date, user_id=None):
    lsql, lp = rules.lines_sql(conn, biz_date, user_id)
    counts = {
        row["warehouse"]: int(row["lines"] or 0)
        for row in conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(f.warehouse),''),'未记录') AS warehouse, "
            "COUNT(*) AS lines FROM (%s) f GROUP BY warehouse" % lsql,
            lp,
        )
    }
    saved = shift_map(conn, biz_date)
    names = sorted(set(counts) | set(saved), key=lambda n: (-counts.get(n, 0), n))
    return [
        {
            "warehouse": name,
            "lines": counts.get(name, 0),
            "off_time": (saved.get(name) or {}).get("off_time") or DEFAULT_OFF_TIME,
            "template_id": (saved.get(name) or {}).get("template_id"),
        }
        for name in names
    ]


def route_warehouse_map(conn, biz_date, user_id=None):
    """线路 → 当日行数最多的仓库（决定这条线路用哪个仓库的下班时间）。"""
    lsql, lp = rules.lines_sql(conn, biz_date, user_id)
    rows = conn.execute(
        "SELECT COALESCE(NULLIF(TRIM(f.route),''),'未映射') AS route, "
        "COALESCE(NULLIF(TRIM(f.warehouse),''),'未记录') AS warehouse, "
        "COUNT(*) AS c FROM (%s) f GROUP BY route, warehouse ORDER BY c DESC" % lsql,
        lp,
    ).fetchall()
    result = {}
    for row in rows:
        result.setdefault(row["route"], row["warehouse"])
    return result


def resolve_warn(lines, route):
    """线路自己的预警时间 → 模板兜底行 → 默认 17:00。"""
    fallback = DEFAULT_WARN_TIME
    for line in lines or []:
        if line["route"] == route:
            return str(line["warn_time"] or "").strip() or DEFAULT_WARN_TIME
        if line["route"] == "":
            fallback = str(line["warn_time"] or "").strip() or DEFAULT_WARN_TIME
    return fallback


def _templates_by_id(conn):
    return {item["id"]: item for item in templates(conn)}


def route_defaults(conn, biz_date):
    """每条已配置线路的展示参数（下班时间、预警时间、模板），与当天是否作业无关。"""
    shifts = shift_map(conn, biz_date)
    tpls = _templates_by_id(conn)
    default_tid = default_template_id(conn)
    warehouses = route_warehouse_map(conn, biz_date)
    result = {}
    for item in settings(conn):
        route = item["route"]
        warehouse = warehouses.get(route)
        shift = shifts.get(warehouse) or {}
        template_id = shift.get("template_id") or default_tid
        template = tpls.get(template_id) or {}
        result[route] = {
            "warehouse": warehouse,
            "off_time": shift.get("off_time") or DEFAULT_OFF_TIME,
            "warn_at": resolve_warn(template.get("lines") or [], route),
            "template_id": template_id,
            "template_name": template.get("name") or "",
            "enabled": item.get("enabled", True),
            "owners": item.get("owners", []),
        }
    return result


def status_now(conn, biz_date, now=None):
    """返回每条线路的当前状态（含下班时间、预警时间、完成率、是否超时）。"""
    now = now or datetime.now()
    today = db.today_str()
    rows = rules.route_completion(conn, biz_date)
    ensure_settings(conn, [r["route"] for r in rows])
    defaults = route_defaults(conn, biz_date)
    now_min = now.hour * 60 + now.minute

    result = []
    for item in rows:
        route = item["route"]
        base = defaults.get(route) or {}
        off_time = base.get("off_time") or DEFAULT_OFF_TIME
        off_min = _minutes_since_midnight(off_time)
        warn_min = _minutes_since_midnight(base.get("warn_at"))
        remaining_min = None if off_min is None else off_min - now_min
        warn_at = _fmt_minutes(warn_min) if warn_min is not None else None
        enabled = base.get("enabled", True)

        if item["done"]:
            state = "done"
        elif not enabled:
            state = "disabled"
        elif biz_date != today:
            state = "closed"
        elif remaining_min is not None and remaining_min <= 0:
            state = "overdue"
        elif warn_min is not None and now_min >= warn_min:
            state = "due_soon"
        else:
            state = "running"

        result.append(
            dict(
                item,
                deadline=off_time,
                off_time=off_time,
                warehouse=base.get("warehouse"),
                warn_at=warn_at,
                template_id=base.get("template_id"),
                template_name=base.get("template_name") or "",
                enabled=enabled,
                owners=base.get("owners", []),
                remaining_minutes=remaining_min,
                state=state,
            )
        )
    result.sort(key=lambda x: (x["state"] != "overdue", x["state"] != "due_soon",
                                -(x.get("remaining") or 0)))
    return result


def _owners_for(conn, route):
    ids = [
        r["user_id"]
        for r in conn.execute("SELECT user_id FROM route_owners WHERE route=?", (route,))
    ]
    if ids:
        return ids
    # 兜底：管理员
    return [
        r["id"]
        for r in conn.execute(
            "SELECT u.id FROM users u JOIN user_permissions p ON p.user_id=u.id "
            "WHERE p.perm_code='action.users.manage' AND p.effect='allow' AND u.status='active'"
        )
    ]


def generate(conn, biz_date=None, now=None):
    """扫描并生成未读通知（幂等）。返回新建条数。"""
    now = now or datetime.now()
    biz_date = biz_date or db.today_str()
    interval = int(db.get_meta(conn, "alert_repeat_minutes") or 15)

    created = 0
    for item in status_now(conn, biz_date, now):
        state = item["state"]
        if state not in ("due_soon", "overdue"):
            continue
        off_min = _minutes_since_midnight(item["off_time"])
        if off_min is None:
            continue
        now_min = now.hour * 60 + now.minute
        if state == "overdue":
            bucket = int((now_min - off_min) // max(1, interval))
            level, kind = "danger", "route_overdue"
            title = "线路超时未完成：%s" % item["route"]
            body = (
                "下班时间 %s，当前复核完成率 %.1f%%，剩余 %d 行未复核（共 %d 行）。"
                % (item["off_time"], item["rate"] * 100, item["remaining"], item["lines"])
            )
        else:
            bucket = 0
            level, kind = "warn", "route_due_soon"
            title = "线路预警：%s" % item["route"]
            body = (
                "预警时间 %s；当前复核完成率 %.1f%%，剩余 %d 行未复核（共 %d 行）。"
                % (item["warn_at"] or "—", item["rate"] * 100, item["remaining"], item["lines"])
            )
        marker = item["warn_at"] if state == "due_soon" else item["off_time"]
        dedupe = "%s|%s|%s|%s|%d" % (biz_date, item["route"], level, marker or "", bucket)
        for user_id in _owners_for(conn, item["route"]):
            per_user = "%s|u%d" % (dedupe, user_id)
            exists = conn.execute(
                "SELECT 1 FROM notifications WHERE dedupe_key=?", (per_user,)
            ).fetchone()
            if exists:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO notifications(user_id, kind, level, biz_date, route, "
                "title, body, created_at, dedupe_key) VALUES(?,?,?,?,?,?,?,?,?)",
                (user_id, kind, level, biz_date, item["route"], title, body, db.now_str(),
                 per_user),
            )
            created += 1
    if created:
        db.bump_version(conn)
    return created


# ---------------------------------------------------------------- 保存
def save_shift(conn, biz_date, warehouse, off_time, template_id):
    conn.execute(
        "INSERT INTO warehouse_shifts(biz_date, warehouse, off_time, template_id, updated_at) "
        "VALUES(?,?,?,?,?) "
        "ON CONFLICT(biz_date, warehouse) DO UPDATE SET "
        "off_time=excluded.off_time, template_id=excluded.template_id, "
        "updated_at=excluded.updated_at",
        (biz_date, warehouse, off_time, template_id, db.now_str()),
    )


def save_template(conn, payload):
    """新建/更新模板；lines 整体替换，保证有一条兜底行和一套默认模板。"""
    tid = payload.get("id")
    name = str(payload.get("name") or "").strip()
    is_default = 1 if payload.get("is_default") else 0
    now = db.now_str()
    if is_default:
        conn.execute("UPDATE alert_templates SET is_default=0")
    if tid:
        conn.execute(
            "UPDATE alert_templates SET name=?, is_default=?, updated_at=? WHERE id=?",
            (name, is_default, now, int(tid)),
        )
    else:
        cur = conn.execute(
            "INSERT INTO alert_templates(name, is_default, updated_at) VALUES(?,?,?)",
            (name, is_default, now),
        )
        tid = cur.lastrowid
    conn.execute("DELETE FROM alert_template_lines WHERE template_id=?", (tid,))
    for line in payload.get("lines") or []:
        route = str(line.get("route") or "").strip()
        warn_time = str(line.get("warn_time") or "").strip()
        conn.execute(
            "INSERT OR REPLACE INTO alert_template_lines(template_id, route, lead_minutes, warn_time) "
            "VALUES(?,?,0,?)",
            (tid, route, warn_time),
        )
    if not conn.execute(
        "SELECT 1 FROM alert_template_lines WHERE template_id=? AND route=''", (tid,)
    ).fetchone():
        conn.execute(
            "INSERT INTO alert_template_lines(template_id, route, lead_minutes, warn_time) "
            "VALUES(?,'',0,?)",
            (tid, DEFAULT_WARN_TIME),
        )
    if not conn.execute("SELECT 1 FROM alert_templates WHERE is_default=1 LIMIT 1").fetchone():
        conn.execute("UPDATE alert_templates SET is_default=1 WHERE id=?", (tid,))
    return tid


def delete_template(conn, template_id):
    """删除模板；默认模板或被仓库下班时间引用时拒绝。返回 (ok, message)。"""
    row = conn.execute(
        "SELECT is_default FROM alert_templates WHERE id=?", (int(template_id),)
    ).fetchone()
    if not row:
        return False, "模板不存在"
    if row["is_default"]:
        return False, "默认模板不能删除，请先把其它模板设为默认"
    used = conn.execute(
        "SELECT 1 FROM warehouse_shifts WHERE template_id=? LIMIT 1", (int(template_id),)
    ).fetchone()
    if used:
        return False, "模板已被仓库下班时间引用，不能删除"
    conn.execute("DELETE FROM alert_template_lines WHERE template_id=?", (int(template_id),))
    conn.execute("DELETE FROM alert_templates WHERE id=?", (int(template_id),))
    return True, ""


def unread_count(conn, user_id, biz_date=None):
    sql = "SELECT COUNT(*) AS c FROM notifications WHERE user_id=? AND read_at IS NULL"
    params = [user_id]
    if biz_date:
        sql += " AND biz_date=?"
        params.append(biz_date)
    row = conn.execute(sql, params).fetchone()
    return row["c"] or 0


def list_notifications(conn, user_id=None, unread_only=False, limit=100, all_users=False, biz_date=None):
    where = []
    params = []
    if not all_users:
        where.append("user_id = ?")
        params.append(user_id)
    if unread_only:
        where.append("read_at IS NULL")
    if biz_date:
        where.append("biz_date = ?")
        params.append(biz_date)
    sql = "SELECT * FROM notifications"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params)]


def mark_read(conn, user_id, ids=None, all_users=False):
    if all_users:
        count = conn.execute(
            "UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL",
            (db.now_str(), user_id),
        ).rowcount
    else:
        marks = ",".join("?" * len(ids or []))
        count = 0
        if ids:
            count = conn.execute(
                "UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL "
                "AND id IN (%s)" % marks,
                [db.now_str(), user_id] + list(ids),
            ).rowcount
    return count


def screen_state(conn, biz_date=None):
    """大屏红条：当前所有超时线路。"""
    biz_date = biz_date or db.today_str()
    items = [i for i in status_now(conn, biz_date) if i["state"] in ("overdue", "due_soon")]
    return {
        "biz_date": biz_date,
        "overdue": [i for i in items if i["state"] == "overdue"],
        "due_soon": [i for i in items if i["state"] == "due_soon"],
    }
