# -*- coding: utf-8 -*-
"""分仓调拨计划的持久化与业务操作。

HTTP 层只做权限/参数校验；状态机与改量留痕都放这里，方便单测直接调用。
全流程由一人完成：草稿 → 计算 → 计算完成（可改量）→ 归档。
"""
import json
import re

from backend.core import db
from backend.planning import engine, export, schema, sources
from backend.planning.schema import PARAM_DEFAULTS, summary_json

STATUSES = ("draft", "queued", "computing", "ready", "archived", "failed")
EDITABLE = ("ready",)
PERIOD_RE = re.compile(r"^20\d{2}-(0[1-9]|1[0-2])$")
PARAM_KEYS = set(PARAM_DEFAULTS)


def _uid(user):
    return user["id"] if user else None


def _uname(user):
    return (user["username"] if user else "") or ""


def get_run(conn, run_id):
    row = conn.execute("SELECT * FROM plan_run WHERE id=?", (run_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["summary"] = summary_json(item.pop("summary_json", None))
    item["sources"] = [
        dict(source)
        for source in conn.execute(
            "SELECT rs.kind, s.id AS source_id, s.name, s.path, s.rows, s.uploaded_at "
            "FROM plan_run_source rs JOIN plan_source s ON s.id=rs.source_id "
            "WHERE rs.run_id=? ORDER BY rs.kind",
            (run_id,),
        )
    ]
    item["counts"] = _counts(conn, run_id)
    return item


def _counts(conn, run_id):
    """批次计数。口径说明（验收 6 要求三处同源）：

    - suggest_parts / suggest_qty —— 「有建议」= 算法给了建议（aa_suggest>0）。
      原先用 ab_final>0，把「人工把建议改成 0」的行漏掉了。
    - final_parts / final_qty —— 最终有量（ab_final>0），审核关心的是这个。
    - amount_wan / suggest_volume —— 描述实际调拨的金额与体积，仍按最终口径。
    """
    row = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "SUM(CASE WHEN aa_suggest>0 THEN 1 ELSE 0 END) AS suggest_parts, "
        "COALESCE(SUM(CASE WHEN aa_suggest>0 THEN aa_suggest ELSE 0 END),0) AS suggest_qty, "
        "SUM(CASE WHEN ab_final>0 THEN 1 ELSE 0 END) AS final_parts, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN ab_final ELSE 0 END),0) AS final_qty, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN an_amount ELSE 0 END),0) AS amount_wan, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN af_volume_total ELSE 0 END),0) AS suggest_volume, "
        "SUM(CASE WHEN override_qty IS NOT NULL THEN 1 ELSE 0 END) AS overrides "
        "FROM plan_line WHERE run_id=?",
        (run_id,),
    ).fetchone()
    return {key: (row[key] or 0) for key in row.keys()}



def list_runs(conn, limit=50, offset=0, plan_version=None):
    where = ""
    args = []
    if plan_version:
        where = " WHERE plan_version=?"
        args.append(plan_version)
    total = conn.execute("SELECT COUNT(*) FROM plan_run" + where, args).fetchone()[0]
    rows = []
    for row in conn.execute(
        "SELECT * FROM plan_run" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
        args + [limit, offset],
    ):
        item = dict(row)
        item["summary"] = summary_json(item.pop("summary_json", None))
        # 列表页的建议量要反映人工覆盖后的最终值，不能只读计算时的快照。
        item["summary"].update(_counts(conn, item["id"]))
        rows.append(item)
    return {"rows": rows, "total": total, "limit": limit, "offset": offset}


def latest_sources(conn):
    rows = conn.execute(
        "SELECT * FROM plan_source WHERE id IN "
        "(SELECT MAX(id) FROM plan_source GROUP BY kind)"
    ).fetchall()
    return {row["kind"]: dict(row) for row in rows}


def create_run(conn, period, warehouse, user, note="", source_mode="new",
               plan_version="v1.0", strategy=None):
    period = str(period or "").strip()
    if not PERIOD_RE.match(period):
        raise ValueError("计划期格式应为 YYYY-MM")
    plan_version = str(plan_version or "v1.0").strip()
    if plan_version not in ("v1.0", "v1.5", "v2.0"):
        raise ValueError("未知计划版本：%s" % plan_version)
    warehouse = str(warehouse or "华南分仓").strip()
    if plan_version == "v2.0":
        warehouse = "ALL"
    else:
        row = conn.execute("SELECT * FROM plan_warehouse WHERE code=? AND active=1", (warehouse,)).fetchone()
        if not row:
            raise ValueError("未知仓库：%s" % warehouse)
    latest = latest_sources(conn)
    missing = [sources.KINDS[kind] for kind in sources.REQUIRED_KINDS if kind not in latest]
    if missing:
        raise ValueError("还缺源文件：%s；请先在“数据源”上传" % "、".join(missing))
    stamp = db.now_str()
    formula_version = {"v1.0": "v1.2", "v1.5": "v1.5", "v2.0": "v2.0"}.get(plan_version, "v1.2")
    # 落库时就把策略键写实：留空的话 review_diff 按 strategy 找上批会漏，
    # 注册表也只能回退到 plan_version。
    from backend.planning import strategies

    strategy_key = strategies.resolve({"plan_version": plan_version, "strategy": strategy})
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO plan_run(period, warehouse, status, formula_version, plan_version, strategy, "
            "source_mode, note, created_by, created_by_name, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (period, warehouse, "draft", formula_version, plan_version, strategy_key,
             source_mode, note or "", _uid(user), _uname(user), stamp),
        )
        run_id = cur.lastrowid
        for kind in sources.REQUIRED_KINDS + sources.OPTIONAL_KINDS:
            item = latest.get(kind)
            if item:
                conn.execute(
                    "INSERT INTO plan_run_source(run_id, kind, source_id) VALUES(?,?,?)",
                    (run_id, kind, item["id"]),
                )
    db.audit(conn, user, "", "plan.run.create", str(run_id),
             "period=%s warehouse=%s version=%s" % (period, warehouse, plan_version))
    return get_run(conn, run_id)


def duplicate_run(conn, run_id, user, ip="", note=""):
    """把一个批次连同明细复制成新的草稿批次。

    为什么复制明细而不是重算：`plan_run_source` 指向的 `plan_source.path` 可能已被
    清理，重算出来的副本可能与原批次不一致甚至直接失败。

    人工调整不复制 —— `ab_final` 回退到 `aa_suggest`，派生列按 `_derived` 重算。
    原批次保留调整，副本干净可重算（`jobs.start` 拒绝有调整的 ready 批次）。
    """
    src = conn.execute("SELECT * FROM plan_run WHERE id=?", (run_id,)).fetchone()
    if not src:
        raise ValueError("计划不存在")
    src = dict(src)
    stamp = db.now_str()

    line_cols = [row["name"] for row in conn.execute("PRAGMA table_info(plan_line)")]
    copy_cols = [c for c in line_cols if c not in ("id", "run_id")]

    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO plan_run(period, warehouse, status, formula_version, source_mode, "
            "note, summary_json, created_by, created_by_name, created_at, plan_version, "
            "strategy, model_id, network_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (src["period"], src["warehouse"], "draft", src["formula_version"],
             src["source_mode"], note or ("复制自 #%s" % run_id), src["summary_json"],
             _uid(user), _uname(user), stamp, src["plan_version"], src["strategy"],
             src["model_id"], src["network_json"]),
        )
        new_id = cur.lastrowid

        for row in conn.execute(
            "SELECT kind, source_id FROM plan_run_source WHERE run_id=?", (run_id,)
        ).fetchall():
            conn.execute(
                "INSERT INTO plan_run_source(run_id, kind, source_id) VALUES(?,?,?)",
                (new_id, row["kind"], row["source_id"]),
            )

        lines = conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? ORDER BY id", (run_id,)
        ).fetchall()
        if lines:
            sql = "INSERT INTO plan_line(run_id, %s) VALUES(%s)" % (
                ", ".join(copy_cols), ", ".join("?" * (len(copy_cols) + 1))
            )
            payload = []
            for raw in lines:
                line = dict(raw)
                ad, af, an = _derived(line, float(line["aa_suggest"] or 0))
                line.update({
                    "ab_final": line["aa_suggest"],
                    "ad_cartons": ad,
                    "af_volume_total": af,
                    "an_amount": an,
                    "override_qty": None,
                    "override_reason": None,
                    "override_by": None,
                    "override_by_name": None,
                    "override_at": None,
                    "updated_at": stamp,
                })
                payload.append([new_id] + [line[c] for c in copy_cols])
            conn.executemany(sql, payload)

        for row in conn.execute(
            "SELECT code, level, title, message, count, detail_json FROM plan_quality_issue "
            "WHERE run_id=?", (run_id,)
        ).fetchall():
            conn.execute(
                "INSERT INTO plan_quality_issue(run_id, code, level, title, message, count, "
                "detail_json) VALUES(?,?,?,?,?,?,?)",
                (new_id, row["code"], row["level"], row["title"], row["message"],
                 row["count"], row["detail_json"]),
            )


    db.audit(conn, user, ip, "plan.run.duplicate", str(new_id), "from=#%s" % run_id)
    return get_run(conn, new_id)


#: 明细筛选里按文本比较的字段（其余按数值）。零件号/名称不在 export.TEXT_FIELDS 里，
#: 因为它们有固定列宽，但筛选时显然是文本。
LINES_TEXT_FIELDS = frozenset(export.TEXT_FIELDS | {"part_code", "part_name"})

#: 可选值有限的字段，前端筛选时给下拉选项
FACET_FIELDS = ("warehouse", "reason_code", "forecast_method")

_NUM_OPS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "eq": "=", "ne": "<>"}
_TEXT_OPS = ("eq", "ne", "contains", "in")
_NO_VALUE_OPS = ("empty", "not_empty")


def _pair(value):
    """between 的两个端点，接受 [lo, hi] 或 "lo,hi"。"""
    if isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = str(value).split(",")
    if len(parts) != 2:
        raise ValueError("区间筛选需要两个值")
    try:
        return float(parts[0]), float(parts[1])
    except (TypeError, ValueError):
        raise ValueError("区间筛选的两端必须是数字")


def filter_sql(field, op, value):
    """把一条筛选条件翻成 (SQL 片段, 参数)。

    字段名与运算符都走白名单，值一律走占位符，不接受调用方拼 SQL。
    """
    if field not in export.FIELDS:
        raise ValueError("未知筛选字段：%s" % field)
    if op in _NO_VALUE_OPS:
        if op == "empty":
            return "(%s IS NULL OR %s='')" % (field, field), []
        return "(%s IS NOT NULL AND %s<>'')" % (field, field), []
    if field in LINES_TEXT_FIELDS:
        if op not in _TEXT_OPS:
            raise ValueError("文本字段不支持该运算符：%s" % op)
        if op == "contains":
            return "%s LIKE ?" % field, ["%%%s%%" % str(value)]
        if op == "in":
            items = value if isinstance(value, (list, tuple)) else str(value).split(",")
            items = [str(item).strip() for item in items if str(item).strip()]
            if not items:
                raise ValueError("多值筛选至少要一个值")
            return "%s IN (%s)" % (field, ", ".join("?" * len(items))), items
        return "%s %s ?" % (field, "=" if op == "eq" else "<>"), [str(value)]
    if op == "between":
        low, high = _pair(value)
        return "(%s >= ? AND %s <= ?)" % (field, field), [low, high]
    if op not in _NUM_OPS:
        raise ValueError("数值字段不支持该运算符：%s" % op)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("筛选值必须是数字：%s" % value)
    return "%s %s ?" % (field, _NUM_OPS[op]), [number]


def line_facets(conn, run_id, limit=200):
    """枚举字段在本批出现过的取值，供筛选下拉用。"""
    facets = {}
    for field in FACET_FIELDS:
        rows = conn.execute(
            "SELECT DISTINCT %s AS v FROM plan_line WHERE run_id=? AND %s IS NOT NULL "
            "AND %s<>'' ORDER BY v LIMIT ?" % (field, field, field),
            (run_id, limit),
        ).fetchall()
        facets[field] = [row["v"] for row in rows]
    return facets


def get_lines(conn, run_id, q="", only_suggest=False, page=1, page_size=50,
              sort="", sort_dir="desc", filters=None):
    """计划明细分页。filters 为 [{field, op, value}]，条件之间是 AND。"""
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 50)))
    where = ["run_id=?"]
    args = [run_id]
    q = str(q or "").strip()
    if q:
        where.append("(part_code LIKE ? OR part_name LIKE ?)")
        args.extend(["%%%s%%" % q, "%%%s%%" % q])
    if only_suggest:
        where.append("ab_final>0")
    for item in filters or []:
        if not isinstance(item, dict):
            raise ValueError("筛选条件格式不对")
        sql, values = filter_sql(item.get("field"), str(item.get("op") or ""), item.get("value"))
        where.append(sql)
        args.extend(values)
    clause = " AND ".join(where)

    if sort in export.FIELDS:
        order = "%s %s, id" % (sort, "ASC" if str(sort_dir).lower() == "asc" else "DESC")
    else:
        order = "aa_suggest DESC, id"
    total = conn.execute("SELECT COUNT(*) FROM plan_line WHERE " + clause, args).fetchone()[0]
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM plan_line WHERE " + clause + " ORDER BY " + order + " LIMIT ? OFFSET ?",
            args + [page_size, (page - 1) * page_size],
        )
    ]
    return {"rows": rows, "total": total, "page": page, "page_size": page_size}


def _editable_run(conn, run_id):
    run = get_run(conn, run_id)
    if not run:
        raise ValueError("计划不存在")
    if run["status"] not in EDITABLE:
        raise ValueError("当前状态（%s）不能修改数量" % run["status"])
    return run


def _derived(line, qty):
    """人工改数量后重算装数/体积/金额，避免页面金额与数量对不上。"""
    ac = float(line.get("ac_pack") or 0) or 1.0
    ae = float(line.get("ae_volume") or 0)
    dc = float(line.get("r_ec") or 0) + float(line.get("s_ec_shop") or 0) + float(line.get("t_air") or 0)
    ad = qty / ac
    af = (dc / ac * ae) if dc < qty else (qty / ac * ae)
    an = float(line.get("ak_price") or 0) * qty / 10000.0
    return ad, af, an


def set_line_override(conn, line_id, qty, reason, user, ip=""):
    line = conn.execute("SELECT * FROM plan_line WHERE id=?", (line_id,)).fetchone()
    if not line:
        raise ValueError("明细不存在")
    line = dict(line)
    run = _editable_run(conn, line["run_id"])
    try:
        qty = float(qty)
    except (TypeError, ValueError):
        raise ValueError("数量必须是数字")
    if qty < 0:
        raise ValueError("数量不能为负")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("调整数量必须填写原因")
    stamp = db.now_str()
    ad, af, an = _derived(line, qty)
    with db.transaction(conn):
        conn.execute(
            "UPDATE plan_line SET ab_final=?, ad_cartons=?, af_volume_total=?, an_amount=?, "
            "override_qty=?, override_reason=?, override_by=?, override_by_name=?, "
            "override_at=?, updated_at=? WHERE id=?",
            (qty, ad, af, an, qty, reason, _uid(user), _uname(user), stamp, stamp, line_id),
        )
        conn.execute(
            "INSERT INTO plan_override(run_id, line_id, part_code, old_qty, new_qty, reason, "
            "user_id, username, ip, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (run["id"], line_id, line["part_code"], line["ab_final"], qty, reason,
             _uid(user), _uname(user), ip, stamp),
        )
    db.audit(conn, user, ip, "plan.line.override", line["part_code"], "%.3f->%.3f %s" % (line["ab_final"], qty, reason))
    return dict(conn.execute("SELECT * FROM plan_line WHERE id=?", (line_id,)).fetchone())


def bulk_override(conn, run_id, items, reason, user, ip=""):
    run = _editable_run(conn, run_id)
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("批量调整必须填写原因")
    if not items:
        raise ValueError("没有要调整的明细")
    stamp = db.now_str()
    changed = 0
    with db.transaction(conn):
        for item in items:
            line_id = int(item.get("line_id") or 0)
            qty = float(item.get("qty") or 0)
            if qty < 0:
                raise ValueError("数量不能为负")
            line = conn.execute(
                "SELECT * FROM plan_line WHERE id=? AND run_id=?", (line_id, run_id)
            ).fetchone()
            if not line:
                continue
            line = dict(line)
            ad, af, an = _derived(line, qty)
            conn.execute(
                "UPDATE plan_line SET ab_final=?, ad_cartons=?, af_volume_total=?, an_amount=?, "
                "override_qty=?, override_reason=?, override_by=?, override_by_name=?, "
                "override_at=?, updated_at=? WHERE id=?",
                (qty, ad, af, an, qty, reason, _uid(user), _uname(user), stamp, stamp, line_id),
            )
            conn.execute(
                "INSERT INTO plan_override(run_id, line_id, part_code, old_qty, new_qty, reason, "
                "user_id, username, ip, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (run_id, line_id, line["part_code"], line["ab_final"], qty, reason,
                 _uid(user), _uname(user), ip, stamp),
            )
            changed += 1
    db.audit(conn, user, ip, "plan.line.bulk_override", str(run_id), "%d 条" % changed)
    return changed


def archive(conn, run_id, user, ip=""):
    """归档：计算完成并改完量后收尾，批次就此锁定。"""
    run = get_run(conn, run_id)
    if not run or run["status"] != "ready":
        raise ValueError("只有“计算完成”的计划可以归档")
    with db.transaction(conn):
        conn.execute("UPDATE plan_run SET status='archived' WHERE id=?", (run_id,))
    db.audit(conn, user, ip, "plan.run.archive", str(run_id), "")
    return get_run(conn, run_id)


def _decode_codes(detail):
    """质量明细里的编码：新数据是 JSON 数组，旧数据是逗号串。"""
    text = str(detail or "").strip()
    if not text:
        return []
    values = []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            values = [str(item) for item in parsed]
        elif isinstance(parsed, str):
            values = [parsed]
    except (TypeError, ValueError):
        values = []
    if not values:
        values = [part for part in re.split(r"[,，;\n]+", text) if part.strip()]
    result = []
    seen = set()
    for value in values:
        code = str(value).strip()
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def quality(conn, run_id):
    rows = []
    for row in conn.execute(
        "SELECT * FROM plan_quality_issue WHERE run_id=? ORDER BY id", (run_id,)
    ):
        item = dict(row)
        codes = _decode_codes(item.get("detail_json"))
        total = int(item.get("count") or len(codes))
        item["codes"] = codes
        item["codes_total"] = total
        item["codes_truncated"] = total > len(codes)
        rows.append(item)
    return rows


def overrides(conn, run_id, limit=500):
    """人工改量行（含零件名与影响：件/箱/体积/金额），与 plan_line 同源。

    影响用 _derived 对 old_qty/new_qty 各算一次，差额即两者之差。
    """
    rows = []
    for row in conn.execute(
        "SELECT o.*, l.part_name, l.ac_pack, l.ae_volume, l.r_ec, l.s_ec_shop, "
        "l.t_air, l.ak_price "
        "FROM plan_override o LEFT JOIN plan_line l ON l.id=o.line_id "
        "WHERE o.run_id=? ORDER BY o.id DESC LIMIT ?",
        (run_id, limit),
    ):
        item = dict(row)
        old_qty = float(item.get("old_qty") or 0)
        new_qty = float(item.get("new_qty") or 0)
        ad_new, af_new, an_new = _derived(item, new_qty)
        ad_old, af_old, an_old = _derived(item, old_qty)
        item["delta"] = new_qty - old_qty
        item["impact"] = {
            "part": new_qty - old_qty,
            "carton": ad_new - ad_old,
            "volume": af_new - af_old,
            "amount": an_new - an_old,
        }
        rows.append(item)
    return rows


def override_summary(conn, run_id):
    """调整汇总：N 条调整，净影响 +X 件 / +¥Y（万元）。"""
    rows = overrides(conn, run_id, limit=100000)
    delta_part = sum(r["impact"]["part"] for r in rows)
    delta_amount = sum(r["impact"]["amount"] for r in rows)
    return {"count": len(rows), "delta_part": delta_part, "delta_amount": delta_amount}


def params(conn, warehouse=""):
    return schema.effective_params(conn, warehouse)


# ---------------------------------------------------------------- 卡片改量

#: 改量原因词表。首位是默认值 —— 卡片上直接 Enter 就是它，数字键 1..9 切具体原因。
#: 审核包按「是否默认原因」分两组，审核人重点看后者。
DEFAULT_ADJUST_REASON = "常规微调"
ADJUST_REASONS = (
    DEFAULT_ADJUST_REASON,
    "库存口径调整",
    "客户临时订单",
    "促销活动",
    "供应商交期变更",
    "仓间调拨计划变更",
    "新品上市",
    "停售清仓",
    "数据错误修正",
    "盘点调整",
    "系统建议不合理",
    "包装规格调整",
    "其他（需备注）",
)

#: 卡片字段池与表头统一取自 export 的列定义 —— 与明细表「全列视图」同一份。
#: 用户在表格上看到什么名字，卡片上就是什么名字，从表格过渡过来不用重新学。
CARD_IDENTITY_FIELDS = ("part_code", "part_name", "warehouse")

#: 默认字段 = 明细表「精简列」那套（用户最熟悉的视图），顺序也与表格一致。
DEFAULT_CARD_FIELDS = (
    "m1", "m2", "m3", "m4", "m5", "m6",
    "i_order", "j6_avg", "current_est", "j_avg",
    "u_intransit", "q_hn", "r_ec", "s_ec_shop", "t_air",
    "y_std", "target_stock", "aa_suggest", "reason_code", "ab_final",
    "ac_pack", "an_amount", "af_volume_total",
)
#: 卡片排序只有三项：按行自身的金额 / 数量 / 总体积降序（大的在前）。
#: 决策区右侧的附加字段：改数量时最想跟着看的是包装/箱数/金额/体积。
DEFAULT_DECISION_FIELDS = ("ac_pack", "ad_cartons", "an_amount", "af_volume_total")
CARD_SORTS = ("amount", "qty", "volume")
_CARD_SORT_COLUMN = {
    "amount": "an_amount",
    "qty": "ab_final",
    "volume": "af_volume_total",
}


def card_field_pool(period=None):
    """卡片可选字段与表头，取自 export.column_spec（与明细表全列视图同源）。

    返回 fields（按表格列顺序、去掉固定显示的身份列）与 headers（字段 -> 中文表头，
    月份列会按 period 填成「2026-06 销量」这样）。
    """
    spec = export.column_spec(period)
    pairs = list(zip(spec["fields"], spec["headers"]))
    return {
        "fields": [f for f, _h in pairs if f not in CARD_IDENTITY_FIELDS],
        "headers": {f: h for f, h in pairs},
        "identity": [f for f, _h in pairs if f in CARD_IDENTITY_FIELDS],
    }


def card_lines(conn, run_id, sort="amount"):
    """卡片改量的行集合：只走有建议的行（aa_suggest>0）。

    返回全部行（含已看的），由前端按 seen_at 决定遍历范围 —— 这样顶部才能显示
    「未看 83 / 已看 431」。排序在服务端做，前端直接顺序翻。

    排序只有三项，按行自身的金额 / 数量 / 总体积降序（大的在前）。
    """
    rows = [
        dict(row) for row in conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND aa_suggest>0 ORDER BY id", (run_id,)
        ).fetchall()
    ]
    column = _CARD_SORT_COLUMN.get(sort, "an_amount")
    rows.sort(key=lambda item: -float(item[column] or 0))
    return rows


def mark_seen(conn, run_id, line_ids, user, seen=True):
    """标记/取消标记「已看」。遍历时跳过已看的行。"""
    ids = [int(x) for x in (line_ids or []) if str(x).strip().isdigit()]
    if not ids:
        return 0
    stamp = db.now_str() if seen else None
    placeholders = ",".join("?" * len(ids))
    cur = conn.execute(
        "UPDATE plan_line SET seen_at=?, seen_by=?, seen_by_name=? "
        "WHERE run_id=? AND id IN (%s)" % placeholders,
        [stamp, _uid(user) if seen else None, _uname(user) if seen else None, run_id] + ids,
    )
    return cur.rowcount or 0


def card_prefs(conn, user):
    """当前用户的卡片字段配置；没配过就返回默认集。"""
    row = conn.execute(
        "SELECT fields_json, sort, decision_json FROM plan_card_prefs WHERE user_id=?",
        (_uid(user),)
    ).fetchone()
    pool = set(card_field_pool()["fields"])
    fields = list(DEFAULT_CARD_FIELDS)
    decision = list(DEFAULT_DECISION_FIELDS)
    sort = "amount"
    if row:
        if row["fields_json"]:
            try:
                parsed = json.loads(row["fields_json"])
                fields = [f for f in parsed if f in pool] or fields
            except (TypeError, ValueError):
                pass
        if row["decision_json"]:
            try:
                parsed = json.loads(row["decision_json"])
                decision = [f for f in parsed if f in pool]
            except (TypeError, ValueError):
                pass
        if row["sort"] in CARD_SORTS:
            sort = row["sort"]
    return {"fields": fields, "decision_fields": decision, "sort": sort}


def save_card_prefs(conn, user, fields, sort, decision_fields=None):
    """保存卡片字段配置（每人一份）。

    decision_fields 是决策区右侧的附加字段，可以为空（那就只显示建议/最终/偏离）。
    """
    pool = set(card_field_pool()["fields"])
    clean = [f for f in (fields or []) if f in pool]
    if not clean:
        clean = list(DEFAULT_CARD_FIELDS)
    sort = sort if sort in CARD_SORTS else "amount"
    decision = [f for f in (decision_fields or []) if f in pool]
    conn.execute(
        "INSERT INTO plan_card_prefs(user_id, fields_json, sort, decision_json, updated_at) "
        "VALUES(?,?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET fields_json=excluded.fields_json, "
        "sort=excluded.sort, decision_json=excluded.decision_json, updated_at=excluded.updated_at",
        (_uid(user), json.dumps(clean, ensure_ascii=False), sort,
         json.dumps(decision, ensure_ascii=False), db.now_str()),
    )
    return {"fields": clean, "decision_fields": decision, "sort": sort}


# ---------------------------------------------------------------- 明细表列配置

#: 明细表默认显示的字段（沿用原「精简列」那套，用户最熟悉）
DEFAULT_LINES_FIELDS = (
    "part_code", "part_name", "warehouse",
    "m1", "m2", "m3", "m4", "m5", "m6",
    "i_order", "j6_avg", "current_est", "j_avg",
    "u_intransit", "q_hn", "r_ec", "s_ec_shop", "t_air",
    "y_std", "aa_suggest", "reason_code", "ab_final",
    "ac_pack", "an_amount", "af_volume_total",
)
#: 零件号 / 名称始终显示在最前，不允许取消或挪位置
LINES_PINNED_FIELDS = ("part_code", "part_name")
LINES_MIN_WIDTH = 24
LINES_MAX_WIDTH = 320


def lines_prefs(conn, user):
    """当前用户的明细表列配置；没配过就返回默认字段集、宽度全走默认。"""
    row = conn.execute(
        "SELECT fields_json, widths_json FROM plan_lines_prefs WHERE user_id=?", (_uid(user),)
    ).fetchone()
    fields = list(DEFAULT_LINES_FIELDS)
    widths = {}
    if row:
        if row["fields_json"]:
            try:
                parsed = json.loads(row["fields_json"])
                pool = set(export.FIELDS)
                fields = [f for f in parsed if f in pool] or fields
            except (TypeError, ValueError):
                pass
        if row["widths_json"]:
            try:
                parsed = json.loads(row["widths_json"])
                widths = {
                    k: int(v) for k, v in parsed.items()
                    if k in export.FIELDS and str(v).lstrip("-").isdigit()
                }
            except (TypeError, ValueError):
                pass
    # 固定列必须在最前
    rest = [f for f in fields if f not in LINES_PINNED_FIELDS]
    ordered = [f for f in LINES_PINNED_FIELDS if f in fields] + rest
    return {"fields": ordered, "widths": widths}


def save_lines_prefs(conn, user, fields, widths):
    """保存明细表列配置（每人一份）。宽度只存用户显式覆盖的。"""
    pool = set(export.FIELDS)
    clean = [f for f in (fields or []) if f in pool]
    if not clean:
        clean = list(DEFAULT_LINES_FIELDS)
    rest = [f for f in clean if f not in LINES_PINNED_FIELDS]
    ordered = [f for f in LINES_PINNED_FIELDS if f in clean] + rest
    clean_widths = {}
    for field, value in (widths or {}).items():
        if field not in pool:
            continue
        try:
            px = int(value)
        except (TypeError, ValueError):
            continue
        clean_widths[field] = max(LINES_MIN_WIDTH, min(LINES_MAX_WIDTH, px))
    conn.execute(
        "INSERT INTO plan_lines_prefs(user_id, fields_json, widths_json, updated_at) "
        "VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
        "fields_json=excluded.fields_json, widths_json=excluded.widths_json, "
        "updated_at=excluded.updated_at",
        (_uid(user), json.dumps(ordered, ensure_ascii=False),
         json.dumps(clean_widths, ensure_ascii=False), db.now_str()),
    )
    return {"fields": ordered, "widths": clean_widths}


def param_sources(conn, warehouse=""):
    return schema.param_sources(conn, warehouse)


def _validate_param(key, value):
    if key == "demand_mode" and value not in (
        "complete_months", "blend_current", "current_scaled", "current_raw",
    ):
        raise ValueError("demand_mode 只能是 complete_months/blend_current/current_scaled/current_raw")
    ranges = {
        "current_weight": (0.0, 0.5),
        "current_cap_ratio": (1.0, 3.0),
        "service_level": (0.5, 0.99),
        "lead_time_days": (0, 365),
        "review_period_days": (1, 90),
        "forecast_window_months": (3, 36),
        "min_history_months": (3, 36),
        "max_transfer_ratio": (0.0, 5.0),
        "dc_reserve_ratio": (0.0, 1.0),
    }
    if key in ranges:
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError("%s 必须是数字" % key)
        low, high = ranges[key]
        if number < low or number > high:
            raise ValueError("%s 必须在 %s～%s 之间" % (key, low, high))


def save_params(conn, payload, user, ip="", warehouse=""):
    warehouse = str(warehouse or "").strip()
    if warehouse:
        row = conn.execute(
            "SELECT kind FROM plan_warehouse WHERE code=?", (warehouse,)
        ).fetchone()
        if not row or row["kind"] != "branch":
            raise ValueError("总仓不参与计划参数配置：%s" % warehouse)
    clean = {}
    for key, value in (payload or {}).items():
        if key in PARAM_KEYS:
            text = "" if value is None else str(value).strip()[:200]
            _validate_param(key, text)
            clean[key] = text
    if not clean:
        raise ValueError("没有可保存的参数")
    stamp = db.now_str()
    with db.transaction(conn):
        for key, value in clean.items():
            conn.execute(
                "INSERT INTO plan_param(key, scope_warehouse, value, updated_at, updated_by) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(scope_warehouse, key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (key, warehouse, value, stamp, _uname(user)),
            )
    db.audit(conn, user, ip, "plan.params.save", warehouse,
             json.dumps(clean, ensure_ascii=False))
    return params(conn, warehouse)


def delete_param(conn, key, user, ip="", warehouse=""):
    """删除单仓参数覆盖，回到全局/默认值。只允许删除单仓覆盖，不允许删全局。"""
    warehouse = str(warehouse or "").strip()
    key = str(key or "").strip()
    if not key:
        raise ValueError("缺少参数 key")
    if not warehouse:
        raise ValueError("只能删除单仓参数覆盖，请指定 warehouse")
    with db.transaction(conn):
        cur = conn.execute(
            "DELETE FROM plan_param WHERE scope_warehouse=? AND key=?", (warehouse, key)
        )
    if not cur.rowcount:
        raise ValueError("该仓没有这项参数覆盖")
    db.audit(conn, user, ip, "plan.params.delete", warehouse, key)
    return params(conn, warehouse)


def _no_transfer_counts(conn):
    manual = conn.execute(
        "SELECT COUNT(*) FROM plan_no_transfer_manual WHERE active=1"
    ).fetchone()[0]
    derived = conn.execute(
        "SELECT COUNT(*) FROM plan_no_transfer d WHERE NOT EXISTS ("
        "SELECT 1 FROM plan_no_transfer_manual m WHERE m.active=1 AND m.part_code=d.part_code)"
    ).fetchone()[0]
    hidden = conn.execute("SELECT COUNT(*) FROM plan_no_transfer_hidden").fetchone()[0]
    return {
        "all_count": manual + derived,
        "manual_count": manual,
        "derived_count": derived,
        "hidden_count": hidden,
    }


def no_transfer_list(conn, q="", source="all", page=1, page_size=100):
    """不做调拨清单：手工优先覆盖自动；支持来源筛选与服务端分页。"""
    q = str(q or "").strip()
    source = str(source or "all").strip()
    if source not in ("all", "manual", "derived", "hidden"):
        source = "all"
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    like = "%%%s%%" % q
    q_args = (like, like) if q else ()
    q_sql = " AND (part_code LIKE ? OR part_name LIKE ?)" if q else ""
    dq_sql = " AND (d.part_code LIKE ? OR d.part_name LIKE ?)" if q else ""
    hq_sql = " AND (h.part_code LIKE ? OR p.part_name LIKE ?)" if q else ""
    offset = (page - 1) * page_size

    if source == "manual":
        total = conn.execute(
            "SELECT COUNT(*) FROM plan_no_transfer_manual WHERE active=1" + q_sql, q_args
        ).fetchone()[0]
        rows = [dict(row) for row in conn.execute(
            "SELECT part_code, part_name, 'manual' AS sources, 1 AS manual, reason, "
            "'manual' AS source FROM plan_no_transfer_manual WHERE active=1" + q_sql
            + " ORDER BY part_code LIMIT ? OFFSET ?",
            q_args + (page_size, offset),
        )]
    elif source == "derived":
        total = conn.execute(
            "SELECT COUNT(*) FROM plan_no_transfer d WHERE NOT EXISTS ("
            "SELECT 1 FROM plan_no_transfer_manual m WHERE m.active=1 AND m.part_code=d.part_code)"
            + dq_sql, q_args
        ).fetchone()[0]
        rows = [dict(row) for row in conn.execute(
            "SELECT d.part_code, d.part_name, d.sources, 0 AS manual, '' AS reason, "
            "'derived' AS source FROM plan_no_transfer d WHERE NOT EXISTS ("
            "SELECT 1 FROM plan_no_transfer_manual m WHERE m.active=1 AND m.part_code=d.part_code)"
            + dq_sql + " ORDER BY d.part_code LIMIT ? OFFSET ?",
            q_args + (page_size, offset),
        )]
    elif source == "hidden":
        total = conn.execute(
            "SELECT COUNT(*) FROM plan_no_transfer_hidden h "
            "LEFT JOIN plan_part p ON p.part_code=h.part_code WHERE 1=1" + hq_sql, q_args
        ).fetchone()[0]
        rows = [dict(row) for row in conn.execute(
            "SELECT h.part_code, COALESCE(p.part_name,'') AS part_name, '' AS sources, "
            "0 AS manual, h.reason, 'hidden' AS source FROM plan_no_transfer_hidden h "
            "LEFT JOIN plan_part p ON p.part_code=h.part_code WHERE 1=1" + hq_sql
            + " ORDER BY h.part_code LIMIT ? OFFSET ?",
            q_args + (page_size, offset),
        )]
    else:
        total = conn.execute(
            "SELECT COUNT(*) FROM ("
            "SELECT part_code FROM plan_no_transfer_manual WHERE active=1" + q_sql +
            " UNION SELECT d.part_code FROM plan_no_transfer d WHERE NOT EXISTS ("
            "SELECT 1 FROM plan_no_transfer_manual m WHERE m.active=1 AND m.part_code=d.part_code)"
            + dq_sql + ")", q_args + q_args
        ).fetchone()[0]
        rows = [dict(row) for row in conn.execute(
            "SELECT part_code, part_name, 'manual' AS sources, 1 AS manual, reason, 'manual' AS source "
            "FROM plan_no_transfer_manual WHERE active=1" + q_sql +
            " UNION ALL SELECT d.part_code, d.part_name, d.sources, 0 AS manual, '' AS reason, "
            "'derived' AS source FROM plan_no_transfer d WHERE NOT EXISTS ("
            "SELECT 1 FROM plan_no_transfer_manual m WHERE m.active=1 AND m.part_code=d.part_code)"
            + dq_sql + " ORDER BY part_code LIMIT ? OFFSET ?",
            q_args + q_args + (page_size, offset),
        )]
    return {
        "rows": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "source": source,
        **_no_transfer_counts(conn),
    }


def no_transfer_add(conn, code, name, reason, user, ip=""):
    code = str(code or "").strip()
    if not code:
        raise ValueError("零件编码不能为空")
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO plan_no_transfer_manual(part_code, part_name, reason, active, "
            "created_by, created_by_name, created_at, updated_at) VALUES(?,?,?,1,?,?,?,?) "
            "ON CONFLICT(part_code) DO UPDATE SET part_name=excluded.part_name, reason=excluded.reason, "
            "active=1, deleted_at=NULL, deleted_by=NULL, updated_at=excluded.updated_at",
            (code, str(name or "").strip(), str(reason or "").strip(), _uid(user),
             _uname(user), stamp, stamp),
        )
        # 手工项优先；如果之前被人工排除过，加入手工时一并恢复。
        conn.execute("DELETE FROM plan_no_transfer_hidden WHERE part_code=?", (code,))
    db.audit(conn, user, ip, "plan.no_transfer.add", code, str(reason or ""))
    return {"part_code": code, "mode": "manual"}


def no_transfer_delete(conn, code, user, ip=""):
    """手工项软删除（active=0 + 删除标记）；自动派生项写 hidden 后删除，重建不恢复。"""
    code = str(code or "").strip()
    manual = conn.execute(
        "SELECT part_code FROM plan_no_transfer_manual WHERE part_code=? AND active=1", (code,)
    ).fetchone()
    if manual:
        stamp = db.now_str()
        with db.transaction(conn):
            conn.execute(
                "UPDATE plan_no_transfer_manual SET active=0, deleted_at=?, deleted_by=? "
                "WHERE part_code=?",
                (stamp, _uname(user), code),
            )
        db.audit(conn, user, ip, "plan.no_transfer.delete", code, "手工项（软删）")
        return {"ok": True, "mode": "manual"}
    derived = conn.execute(
        "SELECT part_code FROM plan_no_transfer WHERE part_code=?", (code,)
    ).fetchone()
    if not derived:
        raise ValueError("清单中没有这个零件")
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO plan_no_transfer_hidden(part_code, reason, created_by, created_at) "
            "VALUES(?,?,?,?) ON CONFLICT(part_code) DO UPDATE SET reason=excluded.reason, "
            "created_by=excluded.created_by, created_at=excluded.created_at",
            (code, "页面手工移除自动项", _uname(user), db.now_str()),
        )
        conn.execute("DELETE FROM plan_no_transfer WHERE part_code=?", (code,))
    db.audit(conn, user, ip, "plan.no_transfer.suppress", code, "页面移除自动项")
    return {"ok": True, "mode": "suppressed"}


def no_transfer_restore(conn, code, user, ip=""):
    code = str(code or "").strip()
    manual = conn.execute(
        "SELECT part_code FROM plan_no_transfer_manual WHERE part_code=? AND active=0", (code,)
    ).fetchone()
    if manual:
        with db.transaction(conn):
            conn.execute(
                "UPDATE plan_no_transfer_manual SET active=1, deleted_at=NULL, deleted_by=NULL "
                "WHERE part_code=?",
                (code,),
            )
        db.audit(conn, user, ip, "plan.no_transfer.restore", code, "手工项")
        return {"ok": True, "restored": True, "mode": "manual"}
    with db.transaction(conn):
        cur = conn.execute("DELETE FROM plan_no_transfer_hidden WHERE part_code=?", (code,))
    if not cur.rowcount:
        raise ValueError("这个零件没有被排除")
    db.audit(conn, user, ip, "plan.no_transfer.restore", code, "")
    return {"ok": True, "restored": True}


def refresh_no_transfer(conn, config):
    latest = latest_sources(conn)
    if "supply" not in latest or "price" not in latest:
        raise ValueError("请先上传供应信息与销售价格表")
    return engine.refresh_no_transfer(conn, latest["supply"]["path"], latest["price"]["path"])


def counts_by_status(conn):
    result = {}
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM plan_run GROUP BY status"):
        result[row["status"]] = row["n"]
    latest = conn.execute(
        "SELECT id, period, warehouse, status, created_at FROM plan_run ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {"by_status": result, "latest": dict(latest) if latest else None}


def record_export(conn, run_id, user, scope, line_count, filename, fmt="xlsx", ip=""):
    """导出一份文件后写一条留痕（供详情页导出历史展示）。"""
    stamp = db.now_str()
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO plan_export_log(run_id, exported_by, exported_by_name, scope, "
            "line_count, filename, fmt, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (run_id, _uid(user), _uname(user), scope or "all", int(line_count or 0),
             filename or "", fmt or "xlsx", stamp),
        )
        log_id = cur.lastrowid
    db.audit(conn, user, ip, "plan.export", str(run_id), "%s %d 行" % (scope, line_count))
    return dict(conn.execute("SELECT * FROM plan_export_log WHERE id=?", (log_id,)).fetchone())


def exports(conn, run_id):
    """导出历史（倒序）。"""
    return [
        dict(row) for row in conn.execute(
            "SELECT * FROM plan_export_log WHERE run_id=? ORDER BY id DESC", (run_id,)
        )
    ]
