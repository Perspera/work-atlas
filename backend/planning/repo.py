# -*- coding: utf-8 -*-
"""分仓调拨计划的持久化与业务操作。

HTTP 层只做权限/参数校验；状态机、覆盖留痕、审核发布都放这里，
方便单测直接调用。
"""
import hashlib
import json
import re

from backend.core import db
from backend.planning import engine, schema, sources
from backend.planning.schema import PARAM_DEFAULTS, summary_json

STATUSES = ("draft", "computing", "ready", "reviewing", "approved", "published", "archived", "failed")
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
    row = conn.execute(
        "SELECT COUNT(*) AS lines, "
        "SUM(CASE WHEN ab_final>0 THEN 1 ELSE 0 END) AS suggest_parts, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN ab_final ELSE 0 END),0) AS suggest_qty, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN an_amount ELSE 0 END),0) AS amount_wan, "
        "COALESCE(SUM(CASE WHEN ab_final>0 THEN af_volume_total ELSE 0 END),0) AS suggest_volume, "
        "SUM(CASE WHEN override_qty IS NOT NULL THEN 1 ELSE 0 END) AS overrides "
        "FROM plan_line WHERE run_id=?",
        (run_id,),
    ).fetchone()
    return {key: (row[key] or 0) for key in row.keys()}


def content_hash(conn, run_id):
    """提交/发布时的内容指纹，用来发现“送审后又被改过”。"""
    digest = hashlib.sha256()
    rows = conn.execute(
        "SELECT part_code, warehouse, ab_final, override_qty, override_reason "
        "FROM plan_line WHERE run_id=? ORDER BY part_code, warehouse",
        (run_id,),
    )
    count = 0
    for row in rows:
        digest.update(("%s|%s|%s|%s|%s\n" % (
            row["part_code"], row["warehouse"], row["ab_final"],
            row["override_qty"], row["override_reason"] or "",
        )).encode("utf-8"))
        count += 1
    return digest.hexdigest(), count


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
    formula_version = {"v1.0": "v1.1", "v1.5": "v1.5", "v2.0": "v2.0"}.get(plan_version, "v1.1")
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO plan_run(period, warehouse, status, formula_version, plan_version, strategy, "
            "source_mode, note, created_by, created_by_name, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (period, warehouse, "draft", formula_version, plan_version, strategy or "",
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


def get_lines(conn, run_id, q="", only_suggest=False, page=1, page_size=50, warehouse=""):
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 50)))
    where = ["run_id=?"]
    args = [run_id]
    q = str(q or "").strip()
    if q:
        where.append("(part_code LIKE ? OR part_name LIKE ?)")
        args.extend(["%%%s%%" % q, "%%%s%%" % q])
    if warehouse:
        where.append("warehouse=?")
        args.append(warehouse)
    if only_suggest:
        where.append("ab_final>0")
    clause = " AND ".join(where)
    total = conn.execute("SELECT COUNT(*) FROM plan_line WHERE " + clause, args).fetchone()[0]
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM plan_line WHERE " + clause + " ORDER BY aa_suggest DESC, id LIMIT ? OFFSET ?",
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


def submit_review(conn, run_id, user, ip=""):
    run = get_run(conn, run_id)
    if not run or run["status"] != "ready":
        raise ValueError("只有“已计算”的计划可以提交审核")
    stamp = db.now_str()
    digest, _ = content_hash(conn, run_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE plan_run SET status='reviewing', submitted_at=?, submitted_hash=? WHERE id=?",
            (stamp, digest, run_id),
        )
    db.audit(conn, user, ip, "plan.run.submit", str(run_id), "")
    return get_run(conn, run_id)


def approve(conn, run_id, user, ip=""):
    run = get_run(conn, run_id)
    if not run or run["status"] != "reviewing":
        raise ValueError("只有“审核中”的计划可以审核通过")
    digest, count = content_hash(conn, run_id)
    if run.get("submitted_hash") and digest != run["submitted_hash"]:
        raise ValueError("提交后有明细被改动，请驳回或让编制人重新提交")
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute(
            "UPDATE plan_run SET status='approved', reviewed_at=?, reviewed_by=?, "
            "reviewed_by_name=?, approved_hash=? WHERE id=?",
            (stamp, _uid(user), _uname(user), digest, run_id),
        )
    db.audit(conn, user, ip, "plan.run.approve", str(run_id), "")
    return get_run(conn, run_id)


def reject(conn, run_id, user, reason="", code="", ip=""):
    run = get_run(conn, run_id)
    if not run or run["status"] != "reviewing":
        raise ValueError("只有“审核中”的计划可以驳回")
    stamp = db.now_str()
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("驳回必须填写原因")
    code = str(code or "").strip()[:40]
    with db.transaction(conn):
        conn.execute(
            "UPDATE plan_run SET status='ready', reviewed_at=?, reviewed_by=?, "
            "reviewed_by_name=?, reject_reason=?, reject_code=? WHERE id=?",
            (stamp, _uid(user), _uname(user), reason, code, run_id),
        )
    db.audit(conn, user, ip, "plan.run.reject", str(run_id),
             ("[%s] %s" % (code, reason)) if code else reason)
    return get_run(conn, run_id)


def publish_checks(conn, run_id):
    """发布前硬校验：状态、内容指纹、明细为空/负数。"""
    run = get_run(conn, run_id)
    if not run:
        return {"ok": False, "blocking": ["计划不存在"], "warnings": [], "line_count": 0}
    digest, count = content_hash(conn, run_id)
    blocking = []
    if run["status"] != "approved":
        blocking.append("只有“审核通过”的计划可以发布")
    if count <= 0:
        blocking.append("计划没有建议明细")
    if run.get("approved_hash") and digest != run["approved_hash"]:
        blocking.append("审核通过后有明细被改动，请重新审核")
    negative = conn.execute(
        "SELECT COUNT(*) FROM plan_line WHERE run_id=? AND "
        "(COALESCE(ab_final,0)<0 OR COALESCE(aa_suggest,0)<0)",
        (run_id,),
    ).fetchone()[0]
    if negative:
        blocking.append(f"{negative} 行数量为负数")
    warnings = []
    if not run.get("submitted_at"):
        warnings.append("计划没有提交审核时间")
    if not run.get("reviewed_at"):
        warnings.append("计划没有审核时间")
    return {
        "ok": not blocking,
        "blocking": blocking,
        "warnings": warnings,
        "content_hash": digest,
        "line_count": count,
    }


def publish(conn, run_id, user, ip=""):
    run = get_run(conn, run_id)
    checks = publish_checks(conn, run_id)
    if checks["blocking"]:
        raise ValueError("；".join(checks["blocking"]))
    digest = checks["content_hash"]
    count = checks["line_count"]
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute(
            "UPDATE plan_run SET status='published', published_at=?, published_by=?, "
            "published_by_name=?, published_hash=? WHERE id=?",
            (stamp, _uid(user), _uname(user), digest, run_id),
        )
        conn.execute(
            "INSERT INTO plan_run_snapshot(run_id, content_hash, line_count, summary_json, "
            "created_by, created_by_name, created_at) VALUES(?,?,?,?,?,?,?)",
            (run_id, digest, count, run.get("summary_json") or "{}",
             _uid(user), _uname(user), stamp),
        )
    db.audit(conn, user, ip, "plan.run.publish", str(run_id), "")
    return get_run(conn, run_id)


def archive(conn, run_id, user, ip=""):
    run = get_run(conn, run_id)
    if not run or run["status"] != "published":
        raise ValueError("只有“已发布”的计划可以归档")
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
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM plan_override WHERE run_id=? ORDER BY id DESC LIMIT ?",
            (run_id, limit),
        )
    ]


def params(conn, warehouse=""):
    return schema.effective_params(conn, warehouse)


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
            "active=1, updated_at=excluded.updated_at",
            (code, str(name or "").strip(), str(reason or "").strip(), _uid(user),
             _uname(user), stamp, stamp),
        )
        # 手工项优先；如果之前被人工排除过，加入手工时一并恢复。
        conn.execute("DELETE FROM plan_no_transfer_hidden WHERE part_code=?", (code,))
    db.audit(conn, user, ip, "plan.no_transfer.add", code, str(reason or ""))
    return {"part_code": code, "mode": "manual"}


def no_transfer_delete(conn, code, user, ip=""):
    """手工项直接删除；自动派生项写 hidden 后删除，重建不会恢复。"""
    code = str(code or "").strip()
    manual = conn.execute(
        "SELECT part_code FROM plan_no_transfer_manual WHERE part_code=? AND active=1", (code,)
    ).fetchone()
    if manual:
        with db.transaction(conn):
            conn.execute("DELETE FROM plan_no_transfer_manual WHERE part_code=?", (code,))
        db.audit(conn, user, ip, "plan.no_transfer.delete", code, "手工项")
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
