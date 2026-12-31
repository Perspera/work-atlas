# -*- coding: utf-8 -*-
"""启动与后台任务：布局补种、每日备份、目录扫描循环、默认口令检测。

从 server.py 抽出，main() 只负责编排启动顺序。
"""
import json
import os
import shutil
import sqlite3
import time
import traceback

from backend.domain import alerts
from backend.archives import archive_refresh
from backend.core import auth
from backend.core import db
from backend.domain import metrics as pms_metrics
from backend.archives import source_archive
from backend.core import templates
from api.boards_init import ensure_page_dashboards

from api.runtime import BASE_DIR, CONFIG, HUB, log_line


def ensure_personal_page_layouts(conn):
    """个人页面布局里还残留按组指标时，换成该页新的默认布局（保留"我的布局"）。"""
    for row in conn.execute(
        "SELECT id, page_key, layout_json FROM dashboards "
        "WHERE page_key IS NOT NULL AND owner_user_id IS NOT NULL"
    ).fetchall():
        raw = row["layout_json"] or ""
        if not any(token in raw for token in GROUP_METRICS):
            continue
        template = next(
            (item for item in templates.PAGE_TEMPLATES if item["key"] == row["page_key"]), None
        )
        if not template:
            continue
        layout = json.dumps({"widgets": template["widgets"]}, ensure_ascii=False)
        conn.execute(
            "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
            (layout, db.now_str(), row["id"]),
        )

def ensure_chart_colors(conn):
    """一次性给单系列柱/折线图补默认彩色（只补没配过色的组件）。

    覆盖导航页与自定义专题看板；多系列图表、饼图/漏斗仍走前端多色盘，手动配过色的不动。
    """
    if db.get_meta(conn, "chart_colors_v2") == "1":
        return
    updated = 0
    for row in conn.execute(
        "SELECT id, page_key, layout_json FROM dashboards"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        changed = False
        for widget in layout.get("widgets") or []:
            spec = widget.get("spec") or {}
            if widget.get("type") not in ("bar", "line"):
                continue
            if len(spec.get("metrics") or []) != 1:
                continue
            if spec.get("color") or spec.get("color_scheme"):
                continue
            spec["color"] = templates.chart_color(widget.get("id") or "")
            widget["spec"] = spec
            changed = True
        if changed:
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
            updated += 1
    db.set_meta(conn, "chart_colors_v1", "1")
    if updated:
        log_line("单系列图表配色补齐：%d 个看板" % updated)

def ensure_zone_progress_widgets(conn):
    """一次性把导航页里库存的「库区分布」柱图升级成「库区作业进度」。

    只匹配库存签名：bar + orders + dimension=zone + metrics 恰为 ["rows"]；
    只处理导航页看板（page_key 非空），自定义专题看板与示例看板不动。
    升级为「已登记 / 已拣货 / 已复核」三序列，横向分组柱并默认关掉数值标签
    （窄卡里 15 个标签会糊成一片，数值看 tooltip）。
    """
    if db.get_meta(conn, "zone_progress_v1") == "1":
        return 0
    updated = []
    for row in conn.execute(
        "SELECT id, page_key, layout_json FROM dashboards WHERE page_key IS NOT NULL"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        changed = False
        for widget in layout.get("widgets") or []:
            if widget.get("type") != "bar":
                continue
            spec = widget.get("spec") or {}
            if spec.get("dataset") != "orders" or spec.get("dimension") != "zone":
                continue
            if spec.get("metrics") != ["rows"]:
                continue
            spec["metrics"] = ["rows", "picked", "checked"]
            spec["orientation"] = "horizontal"
            spec["show_values"] = False
            widget["spec"] = spec
            if (widget.get("title") or "") == "库区分布":
                widget["title"] = "库区作业进度"
            changed = True
            updated.append((row["page_key"] or "dash%d" % row["id"], widget.get("id")))
        if changed:
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
    db.set_meta(conn, "zone_progress_v1", "1")
    if updated:
        log_line("库区作业进度升级：%d 个组件" % len(updated))
        db.audit(conn, None, "", "layout.zone_progress", "layout", json.dumps(updated, ensure_ascii=False))
    return len(updated)

def ensure_zone_progress_values(conn):
    """一次性给「库区作业进度」柱图打开数值标签。

    历史迁移 ``zone_progress_v1`` 曾为窄卡把 ``show_values`` 关掉（靠悬停看数字），
    现在要求柱上直接显示三序列数值：存量布局里所有匹配签名的组件改回开启。
    只动 bar + orders + dimension=zone + metrics 恰为三序列的组件，其余不动。
    """
    if db.get_meta(conn, "zone_progress_values_v1") == "1":
        return 0
    updated = []
    for row in conn.execute("SELECT id, page_key, layout_json FROM dashboards").fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        changed = False
        for widget in layout.get("widgets") or []:
            if widget.get("type") != "bar":
                continue
            spec = widget.get("spec") or {}
            if spec.get("dataset") != "orders" or spec.get("dimension") != "zone":
                continue
            if spec.get("metrics") != ["rows", "picked", "checked"]:
                continue
            if spec.get("show_values") is True:
                continue
            spec["show_values"] = True
            widget["spec"] = spec
            changed = True
            updated.append((row["page_key"] or "dash%d" % row["id"], widget.get("id")))
        if changed:
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
    db.set_meta(conn, "zone_progress_values_v1", "1")
    if updated:
        log_line("库区作业进度数值标签开启：%d 个组件" % len(updated))
        db.audit(conn, None, "", "layout.zone_progress_values", "layout",
                 json.dumps(updated, ensure_ascii=False))
    return len(updated)


def ensure_erp_detail_filters(conn):
    """一次性修复历史布局里 erp_detail 组件丢失的 filter.erp_status。"""
    if db.get_meta(conn, "erp_filter_repair_v1") == "1":
        return
    repaired = []
    for row in conn.execute(
        "SELECT id, page_key, owner_user_id, layout_json FROM dashboards"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        changed = False
        for widget in layout.get("widgets") or []:
            spec = widget.get("spec") or {}
            if spec.get("dataset") != "erp_detail":
                continue
            filt = spec.get("filter") or {}
            if filt.get("erp_status") in ("failed", "missing"):
                continue
            label = "%s %s" % (widget.get("id") or "", widget.get("title") or "")
            status = "missing" if ("未回传" in label or "missing" in label) else "failed"
            filt["erp_status"] = status
            spec["filter"] = filt
            spec["dimension"] = ""
            spec["metrics"] = ["rows"]
            widget["spec"] = spec
            changed = True
            repaired.append((row["page_key"] or "dash%s" % row["id"], widget.get("title") or widget.get("id")))
        if changed:
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
    db.set_meta(conn, "erp_filter_repair_v1", "1")
    if repaired:
        db.audit(conn, None, "", "erp_filter.repair", "layout", json.dumps(repaired, ensure_ascii=False))

def ensure_personal_erp_widgets(conn):
    """一次性把新增的 ERP 组件追加到个人页面布局底部（不动原有组件）。

    只跑一次（meta 标记），之后用户删掉也不会再加回来。
    """
    if db.get_meta(conn, "personal_erp_v9") == "1":
        return
    templates_by_key = {item["key"]: item["widgets"] for item in templates.PAGE_TEMPLATES}
    for row in conn.execute(
        "SELECT id, page_key, layout_json FROM dashboards "
        "WHERE page_key IN ('overview', 'progress') AND owner_user_id IS NOT NULL"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        widgets = layout.get("widgets") or []
        existing = {w.get("id") for w in widgets}
        default_widgets = templates_by_key.get(row["page_key"]) or []
        new_widgets = [
            w for w in default_widgets
            if str(w.get("id", "")).startswith("pg-%s-erp" % ("ov" if row["page_key"] == "overview" else "pr"))
            and w.get("id") not in existing
        ]
        if not new_widgets:
            continue
        bottom = 0
        for w in widgets:
            bottom = max(bottom, int(w.get("y") or 0) + int(w.get("h") or 3))
        for w in new_widgets:
            copy = json.loads(json.dumps(w))
            copy["x"] = 0
            copy["w"] = 12
            copy["y"] = bottom
            bottom += int(copy.get("h") or 5)
            widgets.append(copy)
        layout["widgets"] = widgets
        conn.execute(
            "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
            (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
        )
    db.set_meta(conn, "personal_erp_v9", "1")

def ensure_page_layouts_v9(conn):
    """v9：总览/进度补 ERP 回传组件（只在仍是旧默认时替换）。"""
    if _page_layout_version(conn) >= 9:
        return
    sentinels = {
        "overview": ("pg-ov-cycle", "pg-ov-erp-failed", templates.PAGE_OVERVIEW),
        "progress": ("pg-pr-tms", "pg-pr-erp-failed", templates.PAGE_PROGRESS),
    }
    for key, (old_id, new_id, template) in sentinels.items():
        row = conn.execute(
            "SELECT * FROM dashboards WHERE page_key=? AND owner_user_id IS NULL", (key,)
        ).fetchone()
        if not row:
            continue
        try:
            widget_ids = {w.get("id") for w in json.loads(row["layout_json"] or "{}").get("widgets", [])}
        except ValueError:
            widget_ids = set()
        if old_id in widget_ids and new_id not in widget_ids:
            layout = json.dumps({"widgets": template}, ensure_ascii=False)
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (layout, db.now_str(), row["id"]),
            )
    db.set_meta(conn, "page_layout_version", "9")


def ensure_page_layouts_v10(conn):
    """v10：总览补人工作业量每小时组件；人工作业量页组件改成可编辑的堆叠柱 + 组折线并开启较上一作业日。"""
    if _page_layout_version(conn) >= 10:
        return
    overview_widget = next(
        (w for w in templates.PAGE_OVERVIEW if w.get("id") == "pg-ov-labor-hour"), None
    )
    if overview_widget:
        for row in conn.execute(
            "SELECT id, layout_json FROM dashboards WHERE page_key='overview'"
        ).fetchall():
            try:
                layout = json.loads(row["layout_json"] or "{}")
            except ValueError:
                continue
            widgets = layout.get("widgets") or []
            if any((w.get("id") == "pg-ov-labor-hour") for w in widgets):
                continue
            max_y = max([(w.get("y") or 0) + (w.get("h") or 0) for w in widgets] or [0])
            widget = dict(overview_widget)
            widget.update({"x": 0, "y": max_y + 1, "w": 12, "h": 5})
            widgets.append(widget)
            layout["widgets"] = widgets
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )

    old_ids = {"pg-lb-pick", "pg-lb-check", "pg-lb-hour"}
    template_by_id = {w.get("id"): w for w in templates.PAGE_LABOR}
    for row in conn.execute(
        "SELECT id, layout_json FROM dashboards WHERE page_key='labor'"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        widgets = layout.get("widgets") or []
        changed = False
        for widget in widgets:
            spec = widget.get("spec") or {}
            if (
                widget.get("type") == "kpi"
                and spec.get("dataset") == "labor"
                and spec.get("compare") is not True
            ):
                spec["compare"] = True
                widget["spec"] = spec
                changed = True
        ids = {w.get("id") for w in widgets}
        if ids & old_ids:
            widgets = [w for w in widgets if w.get("id") not in old_ids]
            existing = {w.get("id") for w in widgets}
            for widget_id in ("pg-lb-person", "pg-lb-hour-pick", "pg-lb-hour-check"):
                source = template_by_id.get(widget_id)
                if source and widget_id not in existing:
                    widgets.append(dict(source))
            changed = True
        if changed:
            layout["widgets"] = widgets
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
    db.set_meta(conn, "page_layout_version", "10")


def ensure_page_layouts_v11(conn):
    """v11：人工作业量人员堆叠按组拆成两个组件；新增「人工作业量·汇总」页面看板。"""
    if _page_layout_version(conn) >= 11:
        return
    ensure_page_dashboards(conn)
    template_by_id = {w.get("id"): w for w in templates.PAGE_LABOR}
    for row in conn.execute(
        "SELECT id, layout_json FROM dashboards WHERE page_key='labor'"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        widgets = layout.get("widgets") or []
        ids = {w.get("id") for w in widgets}
        if "pg-lb-person" not in ids:
            if {"pg-lb-person-pick", "pg-lb-person-check"} & ids:
                continue
            continue
        widgets = [w for w in widgets if w.get("id") != "pg-lb-person"]
        existing = {w.get("id") for w in widgets}
        for widget_id in ("pg-lb-person-pick", "pg-lb-person-check"):
            source = template_by_id.get(widget_id)
            if source and widget_id not in existing:
                widgets.append(dict(source))
        layout["widgets"] = widgets
        conn.execute(
            "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
            (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
        )
    db.set_meta(conn, "page_layout_version", "11")


def ensure_page_layouts_v12(conn):
    """v12：人工作业量页面补收货/上架金额组件，汇总页补收货/机动组金额组件。

    只动公共页面布局（owner_user_id IS NULL），按组件 id 判重追加，不覆盖已有组件；
    表格/周期图的 metrics 与模板取并集，保留管理员已有的指标顺序。
    """
    if _page_layout_version(conn) >= 12:
        return 0
    ensure_page_dashboards(conn)
    targets = {
        "labor": templates.PAGE_LABOR,
        "labor_summary": templates.PAGE_LABOR_SUMMARY,
    }
    merge_metrics = {"pg-lb-table", "pg-ls-table", "pg-ls-period-rows", "pg-ls-period-amount"}
    added_total = 0
    for key, template in targets.items():
        row = conn.execute(
            "SELECT id, layout_json FROM dashboards WHERE page_key=? AND owner_user_id IS NULL",
            (key,),
        ).fetchone()
        if not row:
            continue
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            layout = {}
        widgets = layout.get("widgets") or []
        existing = {w.get("id") for w in widgets if isinstance(w, dict)}
        template_by_id = {w.get("id"): w for w in template}
        # 表格/周期图：指标并集（模板新增的收货/上架指标追加到末尾）
        changed = False
        for widget in widgets:
            if not isinstance(widget, dict):
                continue
            widget_id = widget.get("id")
            if widget_id not in merge_metrics:
                continue
            source = template_by_id.get(widget_id)
            if not source:
                continue
            spec = widget.get("spec") or {}
            current = spec.get("metrics") or []
            wanted = (source.get("spec") or {}).get("metrics") or []
            merged = list(current) + [m for m in wanted if m not in current]
            if merged != current:
                spec["metrics"] = merged
                widget["spec"] = spec
                changed = True
        # 缺失组件：按模板的整体排布追加到现有布局下方
        missing = [w for w in template if w.get("id") not in existing]
        if missing:
            bottom = max(
                [int(w.get("y") or 0) + int(w.get("h") or 0) for w in widgets if isinstance(w, dict)]
                or [0]
            )
            top = min(int(w.get("y") or 0) for w in missing)
            shift = bottom - top
            for source in missing:
                item = dict(source)
                item["y"] = int(source.get("y") or 0) + shift
                widgets.append(item)
                added_total += 1
                changed = True
        if changed:
            layout["widgets"] = widgets
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
    db.set_meta(conn, "page_layout_version", "12")
    return added_total


def ensure_page_layouts_v13(conn):
    """v13：指标监控页补「BO 订单七天满足率趋势」组件，紧跟「新品拦截率趋势」下方。

    公共与用户私有布局都补（私有布局优先展示，只改公共的话已定制过的用户看不到新图）。
    按组件 id 判重，已存在则跳过，不覆盖用户已有排布。
    """
    if _page_layout_version(conn) >= 13:
        return 0
    ensure_page_dashboards(conn)
    source = next((w for w in templates.PAGE_METRICS if w.get("id") == "pm-bo"), None)
    if not source:
        return 0
    added = 0
    for row in conn.execute(
        "SELECT id, layout_json FROM dashboards WHERE page_key='metrics'"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        widgets = layout.get("widgets") or []
        if not isinstance(widgets, list):
            continue
        if any(isinstance(w, dict) and w.get("id") == "pm-bo" for w in widgets):
            continue
        item = dict(source)
        item["spec"] = dict(source.get("spec") or {})
        anchor = next(
            (w for w in widgets if isinstance(w, dict) and w.get("id") == "pm-new"),
            None,
        )
        if anchor is not None:
            item["y"] = int(anchor.get("y") or 0) + int(anchor.get("h") or 0)
            shift = int(item.get("h") or 0)
            for widget in widgets:
                if isinstance(widget, dict) and int(widget.get("y") or 0) >= item["y"]:
                    widget["y"] = int(widget.get("y") or 0) + shift
        else:
            bottom = max(
                [int(w.get("y") or 0) + int(w.get("h") or 0) for w in widgets if isinstance(w, dict)]
                or [0]
            )
            item["y"] = bottom
        widgets.append(item)
        layout["widgets"] = widgets
        conn.execute(
            "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
            (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
        )
        added += 1
    db.set_meta(conn, "page_layout_version", "13")
    return added


NEW_PERMISSION_GRANTS = (
    ("action.labor.remark", "action.labor.adjust"),
    ("action.parts.import", "action.scan"),
    ("action.metrics.pms_upload", "action.scan"),
    ("action.metrics.newpart_import", "action.scan"),
    ("action.metrics.dealer_map", "action.metrics.pms_upload"),
    # 指标监控页：已能看看板总台的人，一并看到指标监控
    ("page.metrics", "page.dashboard"),
    # 分仓调拨计划：沿用指标监控/扫描/导出的既有授权
    ("page.plan", "page.metrics"),
    # 入库总览：沿用订单/出库/单量分析已有授权（已有用户/组无需逐个重配）
    ("page.inbound", "page.orders"),
    ("page.inbound", "page.outbound"),
    ("page.inbound", "page.volume"),
    ("action.plan.upload", "action.scan"),
    ("action.plan.run", "action.scan"),
    ("action.plan.override", "action.scan"),
    ("action.plan.params", "action.scan"),
    ("action.plan.no_transfer", "action.scan"),
    # 结算正式重开：沿用现有管理用户/权限的授权，已有管理员无需逐个重配。
    ("action.settle.reopen", "action.users.manage"),
)

#: 已下线的权限点。版本合并成一个策略后 V1.5/V2 的专属码不再存在；审批发布流程
#: 取消后审核/发布码也不再有对应接口。删除不损失任何有效权限。
OBSOLETE_PERMISSIONS = (
    "page.plan.v15",
    "page.plan.v2",
    "action.plan.forecast",
    "action.plan.v2_run",
    "action.plan.review",
    "action.plan.publish",
    "field.dealer_full",
    "data.unmapped",
    "field.part_cost",
    "action.plan.ml_train",
)


def purge_obsolete_permissions(conn):
    """清掉已下线权限点在库里的残留授权（幂等）。"""
    removed = 0
    for table in ("group_permissions", "user_permissions"):
        cur = conn.execute(
            "DELETE FROM %s WHERE perm_code IN (%s)" % (table, ",".join("?" * len(OBSOLETE_PERMISSIONS))),
            OBSOLETE_PERMISSIONS,
        )
        removed += cur.rowcount or 0
    if removed:
        conn.commit()
    return removed


def ensure_new_permissions(conn):
    """把新权限点补给已经持有对应旧权限的组/用户（幂等；已有记录不覆盖）。"""
    added = 0
    for new_code, base_code in NEW_PERMISSION_GRANTS:
        for table, owner in (("group_permissions", "group_id"), ("user_permissions", "user_id")):
            rows = conn.execute(
                "SELECT DISTINCT %s FROM %s WHERE perm_code=? AND effect='allow'" % (owner, table),
                (base_code,),
            ).fetchall()
            for row in rows:
                exists = conn.execute(
                    "SELECT 1 FROM %s WHERE %s=? AND perm_code=?" % (table, owner),
                    (row[0], new_code),
                ).fetchone()
                if exists:
                    continue
                conn.execute(
                    "INSERT INTO %s(%s, perm_code, effect) VALUES(?,?,'allow')" % (table, owner),
                    (row[0], new_code),
                )
                added += 1
    if added:
        conn.commit()
    return added


def _page_layout_version(conn):
    try:
        return int(db.get_meta(conn, "page_layout_version") or 0)
    except (TypeError, ValueError):
        return 0

GROUP_METRICS = {"groups", "all_groups", "registered_today_groups", "unregistered_groups"}

def ensure_page_layouts_v8(conn):
    """v8：取消所有按组统计的组件指标。

    - 页面默认布局里只要还残留组指标，就换成新模板（3 行 KPI：今日订单量/金额、已组波、待组波）
    - 自定义专题看板：从 metrics 里剔除组指标，标题里的"订单组数"等顺手改成行数口径
    """
    ensure_personal_page_layouts(conn)
    if _page_layout_version(conn) >= 8:
        return
    for item in templates.PAGE_TEMPLATES:
        row = conn.execute(
            "SELECT * FROM dashboards WHERE page_key=? AND owner_user_id IS NULL", (item["key"],)
        ).fetchone()
        if not row:
            continue
        raw = row["layout_json"] or ""
        if any(token in raw for token in GROUP_METRICS):
            layout = json.dumps({"widgets": item["widgets"]}, ensure_ascii=False)
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (layout, db.now_str(), row["id"]),
            )
    rename = {"订单组数": "行数", "今日订单量(组)": "今日订单量(行)", "已登记(组)": "已组波行数",
              "漏登记(组)": "待组波行数"}
    for row in conn.execute(
        "SELECT id, layout_json FROM dashboards WHERE page_key IS NULL"
    ).fetchall():
        try:
            layout = json.loads(row["layout_json"] or "{}")
        except ValueError:
            continue
        changed = False
        for widget in layout.get("widgets") or []:
            spec = widget.get("spec") or {}
            metrics = spec.get("metrics")
            if isinstance(metrics, list):
                kept = [m for m in metrics if m not in GROUP_METRICS]
                if len(kept) != len(metrics):
                    spec["metrics"] = kept or ["rows"]
                    changed = True
            title = widget.get("title") or ""
            for old, new in rename.items():
                if old in title:
                    widget["title"] = title.replace(old, new)
                    changed = True
                    break
        if changed:
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (json.dumps(layout, ensure_ascii=False), db.now_str(), row["id"]),
            )
    db.set_meta(conn, "page_layout_version", "8")

def ensure_page_layouts_v7(conn):
    """v7：总览/进度默认布局补上 未拣货行数 / 拣货完成率 / 人均每小时拣货行数。

    只在页面仍是旧默认（含旧哨兵组件、缺新组件）时替换，避免覆盖管理员自定义过的布局。
    """
    if _page_layout_version(conn) >= 7:
        return
    targets = {
        "overview": ("pg-ov-unreg", "pg-ov-unpicked", templates.PAGE_OVERVIEW),
        "progress": ("pg-pr-unchecked", "pg-pr-unpicked", templates.PAGE_PROGRESS),
    }
    for key, (old_id, new_id, template) in targets.items():
        row = conn.execute(
            "SELECT * FROM dashboards WHERE page_key=? AND owner_user_id IS NULL", (key,)
        ).fetchone()
        if not row:
            continue
        try:
            widget_ids = {w.get("id") for w in json.loads(row["layout_json"] or "{}").get("widgets", [])}
        except ValueError:
            widget_ids = set()
        if old_id in widget_ids and new_id not in widget_ids:
            layout = json.dumps({"widgets": template}, ensure_ascii=False)
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (layout, db.now_str(), row["id"]),
            )
    db.set_meta(conn, "page_layout_version", "7")

def ensure_page_layouts_v6(conn):
    """v6：把「人工作业量」默认布局升级为"拣货/复核分开"的版本。

    只在它仍是 v5 默认布局（含 pg-lb-people）时替换，避免覆盖管理员自己发布过的版本。
    """
    if _page_layout_version(conn) >= 6:
        return
    row = conn.execute(
        "SELECT * FROM dashboards WHERE page_key='labor' AND owner_user_id IS NULL"
    ).fetchone()
    if row:
        try:
            widget_ids = {w.get("id") for w in json.loads(row["layout_json"] or "{}").get("widgets", [])}
        except ValueError:
            widget_ids = set()
        if "pg-lb-people" in widget_ids:
            layout = json.dumps({"widgets": templates.PAGE_LABOR}, ensure_ascii=False)
            conn.execute(
                "UPDATE dashboards SET layout_json=?, version=version+1, updated_at=? WHERE id=?",
                (layout, db.now_str(), row["id"]),
            )
    db.set_meta(conn, "page_layout_version", "6")

def maybe_backup(conn):
    """每天把 SQLite 备份一份到 data/backup，保留 backup_keep_days 天。

    - 先写临时文件并做 PRAGMA integrity_check，校验通过才原子替换成正式备份；
    - 每周日额外复制一份到 data/offsite，保留 28 天。
    """
    today = db.today_str()
    if db.get_meta(conn, "last_backup_date") == today:
        return
    try:
        import sqlite3

        os.makedirs(db.BACKUP_DIR, exist_ok=True)
        target = os.path.join(db.BACKUP_DIR, "dashboard_%s.db" % today.replace("-", ""))
        tmp = target + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        dest = sqlite3.connect(tmp)
        try:
            conn.backup(dest)
            verdict = dest.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dest.close()
        if verdict != "ok":
            try:
                os.remove(tmp)
            except OSError:
                pass
            log_line("备份校验失败（%s），已丢弃本次备份，保留上一份：%s" % (verdict, target))
            return
        os.replace(tmp, target)
        keep = int(CONFIG.get("backup_keep_days", 3) or 3)
        cutoff = time.time() - keep * 86400
        for name in os.listdir(db.BACKUP_DIR):
            path = os.path.join(db.BACKUP_DIR, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass
        if time.localtime().tm_wday == 6:
            offsite = os.path.join(BASE_DIR, "data", "offsite")
            os.makedirs(offsite, exist_ok=True)
            shutil.copy2(target, os.path.join(offsite, os.path.basename(target)))
            off_cutoff = time.time() - 28 * 86400
            for name in os.listdir(offsite):
                path = os.path.join(offsite, name)
                try:
                    if os.path.getmtime(path) < off_cutoff:
                        os.remove(path)
                except OSError:
                    pass
            log_line("已生成每周异地副本：%s" % os.path.join(offsite, os.path.basename(target)))
        db.set_meta(conn, "last_backup_date", today)
        log_line("数据库已备份：%s" % target)
    except Exception:  # noqa: BLE001
        log_line("备份失败\n%s" % traceback.format_exc())

def scanner_loop():
    conn = db.connect()
    from backend.dm_sync import ledger as dm_sync_ledger

    try:
        source_archive.migrate_storage(conn)
        source_archive.cleanup(conn)
    except Exception:  # noqa: BLE001
        log_line("归档初始化失败\n%s" % traceback.format_exc())
    try:
        # DM 暂存库治理（M1）：启动时后台清一次已落账/失败/过期批次残留的暂存正文与
        # 分片元数据（分小块删，不久占写锁）；之后每次落账成功也会在提交后删掉本批正文。
        cleaned = dm_sync_ledger.cleanup_staging(conn, chunk=2000, sleep_s=0.05)
        if cleaned.get("deleted") or cleaned.get("chunks_deleted"):
            log_line(
                "启动清理 DM 暂存库：%s 个批次 / %s 行 / %s 分片（已落账 %s、失败 %s、staging 超时 %s、committed 过期 %s）"
                % (cleaned.get("run_ids"), cleaned.get("deleted"), cleaned.get("chunks_deleted"),
                   cleaned.get("applied_cleaned"), cleaned.get("failed_cleaned"),
                   cleaned.get("stale_staging_expired"), cleaned.get("committed_expired"))
            )
    except Exception:  # noqa: BLE001
        log_line("清理 DM 暂存库失败\n%s" % traceback.format_exc())
    last_staging_cleanup = 0.0
    while True:
        try:
            if time.time() - last_staging_cleanup >= 600:
                last_staging_cleanup = time.time()
                try:
                    swept = dm_sync_ledger.cleanup_staging(conn, chunk=2000, sleep_s=0.02)
                    if swept.get("deleted") or swept.get("chunks_deleted"):
                        log_line(
                            "周期清理 DM 暂存库：%s 个批次 / %s 行 / %s 分片"
                            % (swept.get("run_ids"), swept.get("deleted"), swept.get("chunks_deleted"))
                        )
                except Exception:  # noqa: BLE001
                    log_line("周期清理 DM 暂存库失败\n%s" % traceback.format_exc())
            before = db.get_version(conn)
            # 本地文件扫描已停用（发运/收货由 DM 同步；经销商/电池等不再扫描）。
            # 后台循环保留自动归档补缺、PMS 采集、预警、会话清理与每日备份。
            try:
                refreshed = archive_refresh.refresh(conn, {})
                if refreshed.get("orders") or refreshed.get("labor") or refreshed.get("battery_filled"):
                    log_line(
                        "自动归档：订单组 %s；人效 %s；电池 %s"
                        % (
                            ",".join(refreshed.get("orders") or []) or "-",
                            ",".join(refreshed.get("labor") or []) or "-",
                            ",".join(refreshed.get("battery_filled") or []) or "-",
                        )
                    )
            except Exception:  # noqa: BLE001
                log_line("自动归档失败\n%s" % traceback.format_exc())
            try:
                source_archive.cleanup(conn)
            except Exception:  # noqa: BLE001
                log_line("归档清理失败\n%s" % traceback.format_exc())
            try:
                pms = pms_metrics.maybe_scan(conn, CONFIG)
                if pms and not pms.get("skipped"):
                    log_line(
                        "PMS 指标采集：%s 行（导出日 %s，用时 %ss）"
                        % (pms.get("lines"), pms.get("export_date"), pms.get("seconds"))
                    )
            except Exception:  # noqa: BLE001
                log_line("PMS 指标采集失败\n%s" % traceback.format_exc())
            try:
                created = alerts.generate(conn)
                if created:
                    log_line("生成预警通知 %d 条" % created)
            except Exception:  # noqa: BLE001
                log_line("预警生成失败\n%s" % traceback.format_exc())
            after = db.get_version(conn)
            if after != before:
                HUB.broadcast(after)
            auth.cleanup_sessions(conn)
            maybe_backup(conn)
        except Exception:  # noqa: BLE001
            log_line("后台循环异常\n%s" % traceback.format_exc())
        time.sleep(max(15, int(CONFIG.get("scan_sec", 60))))

def flag_default_passwords(conn):
    """一次性把仍在使用交付默认口令的账号标记为必须改密。"""
    if db.get_meta(conn, "default_pwd_flag_v1") == "1":
        return 0
    flagged = 0
    for row in conn.execute("SELECT id, pwd_hash, salt FROM users").fetchall():
        if auth.verify_password("Admin12345", row["pwd_hash"], row["salt"]):
            conn.execute("UPDATE users SET pwd_is_default=1 WHERE id=?", (row["id"],))
            flagged += 1
    db.set_meta(conn, "default_pwd_flag_v1", "1")
    if flagged:
        log_line("检测到 %d 个账号仍在使用默认口令，已要求登录后改密" % flagged)
    return flagged
