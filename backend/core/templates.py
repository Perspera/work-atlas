# -*- coding: utf-8 -*-
"""内置看板模板（系统首次启动为管理员种下公共默认看板）。

布局是 12 列栅格：x 为列（0-11），y 为行（每行 60px），w/h 为跨格数。
KPI 卡固定 3 行高，图表 5 行高，表格按内容给 5-8 行。
"""
import zlib

# 单系列柱状/折线图的默认取色：避免所有图表都落在第一种深蓝上，视觉过于单调。
CHART_PALETTE = ["#2ec4b6", "#e0b100", "#8e44ad", "#ff5d8f", "#ff9f1c", "#0e7490"]


def chart_color(widget_id):
    """按组件 id 稳定取色：同一个图表在各环境、各布局里颜色保持一致。"""
    return CHART_PALETTE[zlib.crc32(str(widget_id).encode("utf-8")) % len(CHART_PALETTE)]


def _w(wid, wtype, title, spec, x, y, w, h):
    # 单系列图表默认给一个固定颜色；多系列仍走前端默认多色盘。
    if wtype in ("bar", "line") and len(spec.get("metrics") or []) == 1:
        spec.setdefault("color", chart_color(wid))
    return {
        "id": wid,
        "type": wtype,
        "title": title,
        "spec": spec,
        "x": x,
        "y": y,
        "w": w,
        "h": h,
    }


OVERVIEW = {
    "name": "今日总览",
    "is_default": 1,
    "widgets": [
        _w("ov-groups", "kpi", "拣货完成率", {"dataset": "orders", "metrics": ["picked_rate"]}, 0, 0, 2, 3),
        _w("ov-lines", "kpi", "发运行数", {"dataset": "orders", "metrics": ["rows"]}, 2, 0, 2, 3),
        _w("ov-amount", "kpi", "单量金额", {"dataset": "orders", "metrics": ["amount"]}, 4, 0, 2, 3),
        _w("ov-waves", "kpi", "登记波次行数", {"dataset": "waves", "metrics": ["rows"]}, 6, 0, 2, 3),
        _w("ov-out", "kpi", "出库完成率", {"dataset": "orders", "metrics": ["out_rate"]}, 8, 0, 2, 3),
        _w("ov-tms", "kpi", "运输单释放率", {"dataset": "waves", "metrics": ["tms_rate"]}, 10, 0, 2, 3),
        _w(
            "ov-funnel",
            "funnel",
            "作业进度漏斗",
            {"dataset": "orders", "dimension": None, "metrics": ["rows"]},
            0, 3, 6, 5,
        ),
        _w(
            "ov-hourly",
            "line",
            "每小时拣货 / 出库",
            {"dataset": "lines", "dimension": "hour", "metrics": ["rows"], "limit": 24},
            6, 3, 6, 5,
        ),
        _w(
            "ov-status",
            "pie",
            "发运状态分布",
            {"dataset": "lines", "dimension": "status", "metrics": ["rows"], "limit": 8},
            0, 8, 4, 5,
        ),
        _w(
            "ov-routes",
            "bar",
            "线路单量排行",
            {"dataset": "orders", "dimension": "route", "metrics": ["rows"], "limit": 10},
            4, 8, 5, 5,
        ),
        _w(
            "ov-zones",
            "bar",
            "库区分布",
            {"dataset": "orders", "dimension": "zone", "metrics": ["rows"], "limit": 8},
            9, 8, 3, 5,
        ),
    ],
}

PROGRESS = {
    "name": "作业进度",
    "is_default": 0,
    "widgets": [
        _w("pr-out", "kpi", "已出库行数", {"dataset": "orders", "metrics": ["out"]}, 0, 0, 3, 3),
        _w("pr-picked", "kpi", "已拣货行数", {"dataset": "orders", "metrics": ["picked"]}, 3, 0, 3, 3),
        _w("pr-pending", "kpi", "未出库行数", {"dataset": "orders", "metrics": ["pending"]}, 6, 0, 3, 3),
        _w("pr-rate", "kpi", "出库完成率", {"dataset": "orders", "metrics": ["out_rate"]}, 9, 0, 3, 3),
        _w(
            "pr-waves",
            "table",
            "波次进度",
            {"dataset": "waves", "dimension": "wave", "metrics": ["rows", "picked", "checked", "out_rate"],
             "limit": 60, "sort": {"by": "label", "dir": "asc"}},
            0, 3, 7, 8,
        ),
        _w("pr-alerts", "alert", "超时未出库", {"dataset": "alerts"}, 7, 3, 5, 8),
        _w(
            "pr-routes",
            "progress",
            "线路完成率",
            {"dataset": "orders", "dimension": "route", "metrics": ["out_rate", "rows"], "limit": 12},
            0, 11, 5, 5,
        ),
        _w(
            "pr-tms",
            "bar",
            "运输单承运商",
            {"dataset": "waves", "dimension": "carrier_tms", "metrics": ["rows"], "limit": 8},
            5, 11, 7, 5,
        ),
    ],
}

VOLUME = {
    "name": "单量分析",
    "is_default": 0,
    "widgets": [
        _w(
            "vo-route",
            "bar",
            "线路行数",
            {"dataset": "orders", "dimension": "route", "metrics": ["rows"], "limit": 12},
            0, 0, 6, 5,
        ),
        _w(
            "vo-zone",
            "pie",
            "库区占比",
            {"dataset": "orders", "dimension": "zone", "metrics": ["rows"], "limit": 8},
            6, 0, 3, 5,
        ),
        _w(
            "vo-region",
            "bar",
            "区域单量",
            {"dataset": "orders", "dimension": "region", "metrics": ["rows"], "limit": 10},
            9, 0, 3, 5,
        ),
        _w(
            "vo-doc",
            "table",
            "单据类型",
            {"dataset": "orders", "dimension": "doc_type", "metrics": ["rows", "amount"], "limit": 10},
            0, 5, 6, 5,
        ),
        _w(
            "vo-dealer",
            "table",
            "经销商 Top20",
            {"dataset": "orders", "dimension": "dealer", "metrics": ["rows", "amount"], "limit": 20},
            6, 5, 6, 6,
        ),
    ],
}

TREND = {
    "name": "趋势",
    "is_default": 0,
    "widgets": [
        _w(
            "tr-lines",
            "line",
            "每日行数",
            {"dataset": "trend", "metrics": ["rows"], "limit": 30},
            0, 0, 6, 5,
        ),
        _w(
            "tr-amount",
            "line",
            "每日金额(万元)",
            {"dataset": "trend", "metrics": ["amount"], "limit": 30},
            6, 0, 6, 5,
        ),
        _w(
            "tr-rate",
            "line",
            "每日出库完成率",
            {"dataset": "trend", "metrics": ["out_rate"], "limit": 30},
            0, 5, 6, 5,
        ),
        _w(
            "tr-groups",
            "line",
            "每日发运完成率",
            {"dataset": "trend", "metrics": ["ship_rate"], "limit": 30},
            6, 5, 6, 5,
        ),
    ],
}

TEMPLATES = [OVERVIEW, PROGRESS, VOLUME, TREND]


# ============================================================
# 导航页默认看板（v5）：每个分析页都变成可编辑看板
# page_key -> layout
# ============================================================
PAGE_OVERVIEW = [
    # 今日订单量 / 登记覆盖（金额 + 行数，全部按行统计）
    _w("pg-ov-all", "kpi", "今日订单量(行)", {"dataset": "coverage", "metrics": ["rows"], "compare": True}, 0, 0, 2, 3),
    _w("pg-ov-amount", "kpi", "今日订单金额", {"dataset": "coverage", "metrics": ["amount"], "compare": True}, 2, 0, 2, 3),
    _w("pg-ov-reg-lines", "kpi", "已组波行数", {"dataset": "coverage", "metrics": ["registered_lines"], "compare": True}, 4, 0, 2, 3),
    _w("pg-ov-reg-amount", "kpi", "已组波金额", {"dataset": "coverage", "metrics": ["registered_amount"], "compare": True}, 6, 0, 2, 3),
    _w("pg-ov-unreg-lines", "kpi", "待组波行数", {"dataset": "coverage", "metrics": ["unregistered_lines"]}, 8, 0, 2, 3),
    _w("pg-ov-unreg-amount", "kpi", "待组波金额", {"dataset": "coverage", "metrics": ["unregistered_amount"]}, 10, 0, 2, 3),
    # 作业进度
    _w("pg-ov-picked", "kpi", "已拣货行数", {"dataset": "orders", "metrics": ["picked"], "compare": True}, 0, 3, 2, 3),
    _w("pg-ov-unpicked", "kpi", "未拣货行数", {"dataset": "orders", "metrics": ["unpicked"], "compare": True}, 2, 3, 2, 3),
    _w("pg-ov-pick-rate", "kpi", "拣货完成率", {"dataset": "orders", "metrics": ["picked_rate"]}, 4, 3, 2, 3),
    _w("pg-ov-checked", "kpi", "已复核行数", {"dataset": "orders", "metrics": ["checked"], "compare": True}, 6, 3, 2, 3),
    _w("pg-ov-check-rate", "kpi", "复核完成率", {"dataset": "orders", "metrics": ["checked_rate"]}, 8, 3, 2, 3),
    _w("pg-ov-out-rate", "kpi", "出库完成率", {"dataset": "orders", "metrics": ["out_rate"]}, 10, 3, 2, 3),
    _w("pg-ov-out", "kpi", "已出库行数", {"dataset": "orders", "metrics": ["out"]}, 0, 6, 2, 3),
    _w("pg-ov-cover-rate", "kpi", "登记覆盖率", {"dataset": "coverage", "metrics": ["coverage_rate"]}, 2, 6, 2, 3),
    _w("pg-ov-percap", "kpi", "人均每小时拣货行数", {"dataset": "labor", "metrics": ["pick_rate"]}, 4, 6, 2, 3),
    _w("pg-ov-erp-failed", "kpi", "回传失败行数", {"dataset": "lines", "metrics": ["erp_failed_lines"]}, 6, 6, 2, 3),
    _w("pg-ov-erp-missing", "kpi", "未回传行数", {"dataset": "lines", "metrics": ["erp_missing_lines"]}, 8, 6, 2, 3),
    _w("pg-ov-funnel", "funnel", "作业进度漏斗", {}, 0, 9, 6, 5),
    _w("pg-ov-hourly", "line", "每小时拣货 / 复核", {"dataset": "lines", "dimension": "hour", "metrics": ["picked", "checked"], "limit": 24}, 6, 9, 6, 5),
    _w("pg-ov-status", "pie", "发运状态分布", {"dataset": "lines", "dimension": "status", "metrics": ["rows"], "limit": 8}, 0, 14, 4, 5),
    _w("pg-ov-routes", "bar", "线路行数排行", {"dataset": "orders", "dimension": "route", "metrics": ["rows"], "limit": 10}, 4, 14, 5, 5),
    _w("pg-ov-zones", "bar", "库区作业进度",
       {"dataset": "orders", "dimension": "zone", "metrics": ["rows", "picked", "checked"],
        "limit": 8, "orientation": "horizontal", "show_values": True}, 9, 14, 3, 5),
    _w("pg-ov-cycle", "table", "线路时效(h)", {"dataset": "orders", "dimension": "route", "metrics": ["rows", "cycle_avg", "cycle_max", "checked_rate"], "limit": 12}, 0, 19, 12, 6),
    _w("pg-ov-erp", "bar", "ERP 回传状态（行数/金额）",
       {"dataset": "lines", "dimension": "erp_status", "metrics": ["rows", "amount"], "limit": 8}, 0, 25, 6, 5),
    _w("pg-ov-erp-rate", "table", "ERP 回传状态汇总",
       {"dataset": "lines", "dimension": "erp_status", "metrics": ["rows", "amount", "erp_failed_lines"],
        "limit": 8}, 6, 25, 6, 5),
    _w("pg-ov-battery", "table", "今日动力电池登记",
       {"dataset": "battery", "limit": 200}, 0, 30, 12, 7),
    _w("pg-ov-labor-hour", "line", "每小时拣货 / 复核（人工作业量）",
       {"dataset": "labor_hour", "dimension": "hour", "metrics": ["pick_rows", "check_rows"], "limit": 24},
       0, 37, 12, 5),
]

PAGE_PROGRESS = [
    _w("pg-pr-picked", "kpi", "已拣货行数", {"dataset": "orders", "metrics": ["picked"]}, 0, 0, 2, 3),
    _w("pg-pr-unpicked", "kpi", "未拣货行数", {"dataset": "orders", "metrics": ["unpicked"]}, 2, 0, 2, 3),
    _w("pg-pr-pick-rate", "kpi", "拣货完成率", {"dataset": "orders", "metrics": ["picked_rate"]}, 4, 0, 2, 3),
    _w("pg-pr-checked", "kpi", "已复核行数", {"dataset": "orders", "metrics": ["checked"]}, 6, 0, 2, 3),
    _w("pg-pr-unchecked", "kpi", "未复核行数", {"dataset": "orders", "metrics": ["unchecked"]}, 8, 0, 2, 3),
    _w("pg-pr-check-rate", "kpi", "复核完成率", {"dataset": "orders", "metrics": ["checked_rate"]}, 10, 0, 2, 3),
    _w("pg-pr-out", "kpi", "已出库行数", {"dataset": "orders", "metrics": ["out"]}, 0, 3, 2, 3),
    _w("pg-pr-out-rate", "kpi", "出库完成率", {"dataset": "orders", "metrics": ["out_rate"]}, 2, 3, 2, 3),
    _w("pg-pr-cycle", "kpi", "全链路 平均(h)", {"dataset": "orders", "metrics": ["cycle_avg"]}, 4, 3, 2, 3),
    _w("pg-pr-cyclemax", "kpi", "全链路 最长(h)", {"dataset": "orders", "metrics": ["cycle_max"]}, 6, 3, 2, 3),
    _w("pg-pr-percap", "kpi", "人均每小时拣货行数", {"dataset": "labor", "metrics": ["pick_rate"]}, 8, 3, 2, 3),
    _w("pg-pr-waves", "table", "波次进度",
       {"dataset": "waves", "dimension": "wave",
        "metrics": ["rows", "picked", "checked", "picked_rate", "checked_rate"],
        "limit": 60, "sort": {"by": "label", "dir": "asc"}}, 0, 6, 7, 8),
    _w("pg-pr-alerts", "alert", "超时未复核", {"dataset": "alerts"}, 7, 6, 5, 8),
    _w("pg-pr-routes", "progress", "线路复核完成率",
       {"dataset": "orders", "dimension": "route", "metrics": ["checked_rate", "rows"], "limit": 12}, 0, 14, 5, 5),
    _w("pg-pr-tms", "bar", "运输单承运商",
       {"dataset": "waves", "dimension": "carrier_tms", "metrics": ["rows"], "limit": 8}, 5, 14, 7, 5),
    _w("pg-pr-erp", "bar", "ERP 回传状态（行数/金额）",
       {"dataset": "lines", "dimension": "erp_status", "metrics": ["rows", "amount"], "limit": 8}, 0, 19, 6, 5),
    _w("pg-pr-erp-failed", "table", "回传失败明细（订单组）",
       {"dataset": "erp_detail", "filter": {"erp_status": "failed"}, "limit": 200}, 6, 19, 6, 8),
    _w("pg-pr-erp-missing", "table", "未回传明细（订单组）",
       {"dataset": "erp_detail", "filter": {"erp_status": "missing"}, "limit": 200}, 0, 27, 12, 8),
]

PAGE_VOLUME = [
    _w("pg-vo-route", "bar", "线路行数", {"dataset": "orders", "dimension": "route", "metrics": ["rows"], "limit": 12}, 0, 0, 6, 5),
    _w("pg-vo-zone", "pie", "库区占比", {"dataset": "orders", "dimension": "zone", "metrics": ["rows"], "limit": 8}, 6, 0, 3, 5),
    _w("pg-vo-region", "bar", "区域单量", {"dataset": "orders", "dimension": "region", "metrics": ["rows"], "limit": 10}, 9, 0, 3, 5),
    _w("pg-vo-doc", "table", "单据类型", {"dataset": "orders", "dimension": "doc_type", "metrics": ["rows", "amount"], "limit": 10}, 0, 5, 5, 6),
    _w("pg-vo-dealer", "table", "经销商 Top20", {"dataset": "orders", "dimension": "dealer", "metrics": ["rows", "amount"], "limit": 20}, 5, 5, 7, 8),
]

PAGE_LABOR = [
    _w("pg-lb-pick-people", "kpi", "拣货人数", {"dataset": "labor", "metrics": ["pick_people"], "compare": True}, 0, 0, 2, 3),
    _w("pg-lb-pick-rows", "kpi", "拣货行数", {"dataset": "labor", "metrics": ["pick_rows"], "compare": True}, 2, 0, 2, 3),
    _w("pg-lb-pick-rate", "kpi", "拣货人效(行/小时)", {"dataset": "labor", "metrics": ["pick_rate"], "compare": True}, 4, 0, 2, 3),
    _w("pg-lb-check-people", "kpi", "复核人数", {"dataset": "labor", "metrics": ["check_people"], "compare": True}, 6, 0, 2, 3),
    _w("pg-lb-check-rows", "kpi", "复核行数", {"dataset": "labor", "metrics": ["check_rows"], "compare": True}, 8, 0, 2, 3),
    _w("pg-lb-check-rate", "kpi", "复核人效(行/小时)", {"dataset": "labor", "metrics": ["check_rate"], "compare": True}, 10, 0, 2, 3),
    _w("pg-lb-receive-rows", "kpi", "收货行数", {"dataset": "labor", "metrics": ["receive_rows"], "compare": True}, 0, 3, 3, 3),
    _w("pg-lb-receive-hours", "kpi", "收货有效工时", {"dataset": "labor", "metrics": ["receive_hours"], "compare": True}, 3, 3, 3, 3),
    _w("pg-lb-putaway-rows", "kpi", "上架行数", {"dataset": "labor", "metrics": ["putaway_rows"], "compare": True}, 6, 3, 3, 3),
    _w("pg-lb-putaway-hours", "kpi", "上架有效工时", {"dataset": "labor", "metrics": ["putaway_hours"], "compare": True}, 9, 3, 3, 3),
    _w("pg-lb-receive-amount", "kpi", "收货金额(万元)",
       {"dataset": "labor", "metrics": ["receive_amount"], "compare": True}, 0, 6, 6, 3),
    _w("pg-lb-putaway-amount", "kpi", "上架金额(万元)",
       {"dataset": "labor", "metrics": ["putaway_amount"], "compare": True}, 6, 6, 6, 3),
    _w("pg-lb-person-pick", "bar", "拣货组人员作业量（拣货 / 复核堆叠）",
       {"dataset": "labor", "dimension": "person", "filter": {"group": "pick"},
        "metrics": ["pick_rows", "check_rows"],
        "limit": 15, "orientation": "horizontal", "stacked": True, "show_values": True}, 0, 9, 6, 6),
    _w("pg-lb-person-check", "bar", "复核组人员作业量（复核 / 拣货堆叠）",
       {"dataset": "labor", "dimension": "person", "filter": {"group": "check"},
        "metrics": ["check_rows", "pick_rows"],
        "limit": 15, "orientation": "horizontal", "stacked": True, "show_values": True}, 6, 9, 6, 6),
    _w("pg-lb-hour-pick", "line", "拣货组每小时作业量",
       {"dataset": "labor_hour", "dimension": "hour", "metrics": ["group_pick_rows"], "limit": 24}, 0, 15, 6, 5),
    _w("pg-lb-hour-check", "line", "复核组每小时作业量",
       {"dataset": "labor_hour", "dimension": "hour", "metrics": ["group_check_rows"], "limit": 24}, 6, 15, 6, 5),
    _w("pg-lb-table", "table", "人员明细（拣货 / 复核 / 收货 / 上架分开）",
       {"dataset": "labor", "dimension": "person",
        "metrics": ["pick_rows", "pick_hours", "pick_rate", "check_rows", "check_hours", "check_rate",
                    "receive_rows", "receive_hours", "putaway_rows", "putaway_hours",
                    "receive_amount", "putaway_amount"],
        "limit": 100}, 0, 20, 12, 8),
]

PAGE_LABOR_SUMMARY = [
    _w("pg-ls-pick-rows", "kpi", "拣货组作业行数",
       {"dataset": "labor_summary", "metrics": ["pick_group_rows"], "compare": True}, 0, 0, 3, 3),
    _w("pg-ls-pick-hours", "kpi", "拣货组有效工时",
       {"dataset": "labor_summary", "metrics": ["pick_group_hours"], "compare": True}, 3, 0, 3, 3),
    _w("pg-ls-pick-rate", "kpi", "拣货组人效(行/小时)",
       {"dataset": "labor_summary", "metrics": ["pick_group_rate"], "compare": True}, 6, 0, 3, 3),
    _w("pg-ls-pick-amount", "kpi", "拣货组金额",
       {"dataset": "labor_summary", "metrics": ["pick_group_amount"], "compare": True}, 9, 0, 3, 3),
    _w("pg-ls-check-rows", "kpi", "复核组作业行数",
       {"dataset": "labor_summary", "metrics": ["check_group_rows"], "compare": True}, 0, 3, 3, 3),
    _w("pg-ls-check-hours", "kpi", "复核组有效工时",
       {"dataset": "labor_summary", "metrics": ["check_group_hours"], "compare": True}, 3, 3, 3, 3),
    _w("pg-ls-check-rate", "kpi", "复核组人效(行/小时)",
       {"dataset": "labor_summary", "metrics": ["check_group_rate"], "compare": True}, 6, 3, 3, 3),
    _w("pg-ls-check-amount", "kpi", "复核组金额",
       {"dataset": "labor_summary", "metrics": ["check_group_amount"], "compare": True}, 9, 3, 3, 3),
    _w("pg-ls-receive-rows", "kpi", "收货组作业行数",
       {"dataset": "labor_summary", "metrics": ["receive_group_rows"], "compare": True}, 0, 6, 3, 3),
    _w("pg-ls-receive-hours", "kpi", "收货组有效工时",
       {"dataset": "labor_summary", "metrics": ["receive_group_hours"], "compare": True}, 3, 6, 3, 3),
    _w("pg-ls-flexible-rows", "kpi", "机动组作业行数",
       {"dataset": "labor_summary", "metrics": ["flexible_group_rows"], "compare": True}, 6, 6, 3, 3),
    _w("pg-ls-flexible-hours", "kpi", "机动组有效工时",
       {"dataset": "labor_summary", "metrics": ["flexible_group_hours"], "compare": True}, 9, 6, 3, 3),
    _w("pg-ls-receive-amount", "kpi", "收货组金额(万元)",
       {"dataset": "labor_summary", "metrics": ["receive_group_amount"], "compare": True}, 0, 9, 3, 3),
    _w("pg-ls-flexible-amount", "kpi", "机动组金额(万元)",
       {"dataset": "labor_summary", "metrics": ["flexible_group_amount"], "compare": True}, 3, 9, 3, 3),
    _w("pg-ls-period-rows", "bar", "本周 / 本月 / 本季度 · 作业行数（拣/复/收/上）",
       {"dataset": "labor_summary_period", "dimension": "period",
        "metrics": ["pick_rows", "check_rows", "receive_rows", "putaway_rows"], "limit": 3,
        "orientation": "horizontal", "show_values": True}, 0, 12, 6, 5),
    _w("pg-ls-period-amount", "bar", "本周 / 本月 / 本季度 · 金额（万元）",
       {"dataset": "labor_summary_period", "dimension": "period",
        "metrics": ["pick_amount", "check_amount", "receive_amount", "putaway_amount"], "limit": 3,
        "orientation": "horizontal", "show_values": True}, 6, 12, 6, 5),
    _w("pg-ls-daily-pick", "line", "拣货组每日工作量（拣+复）",
       {"dataset": "labor_summary_daily", "dimension": "date",
        "metrics": ["pick_group_rows"], "limit": 31, "show_values": True}, 0, 17, 6, 5),
    _w("pg-ls-daily-check", "line", "复核组每日工作量（拣+复）",
       {"dataset": "labor_summary_daily", "dimension": "date",
        "metrics": ["check_group_rows"], "limit": 31, "show_values": True}, 6, 17, 6, 5),
    _w("pg-ls-person-pick", "bar", "拣货组人员作业量（拣货 / 复核堆叠）",
       {"dataset": "labor_summary_person", "dimension": "person",
        "filter": {"group": "pick"}, "metrics": ["pick_rows", "check_rows"],
        "limit": 15, "orientation": "horizontal", "stacked": True, "show_values": True}, 0, 22, 6, 6),
    _w("pg-ls-person-check", "bar", "复核组人员作业量（复核 / 拣货堆叠）",
       {"dataset": "labor_summary_person", "dimension": "person",
        "filter": {"group": "check"}, "metrics": ["check_rows", "pick_rows"],
        "limit": 15, "orientation": "horizontal", "stacked": True, "show_values": True}, 6, 22, 6, 6),
    _w("pg-ls-table", "table", "人员汇总明细（拣货 / 复核 / 收货 / 上架分开）",
       {"dataset": "labor_summary_person", "dimension": "person",
        "metrics": ["pick_rows", "pick_hours", "pick_rate", "pick_amount",
                    "check_rows", "check_hours", "check_rate", "check_amount",
                    "receive_rows", "receive_hours", "receive_amount",
                    "putaway_rows", "putaway_hours", "putaway_amount",
                    "days", "rows", "hours"],
        "limit": 100}, 0, 28, 12, 8),
]


PAGE_TREND = [
    _w("pg-tr-rows", "line", "每日行数", {"dataset": "trend", "metrics": ["rows"], "limit": 30}, 0, 0, 6, 5),
    _w("pg-tr-amount", "line", "每日金额(万元)", {"dataset": "trend", "metrics": ["amount"], "limit": 30}, 6, 0, 6, 5),
    _w("pg-tr-check", "line", "每日复核完成率", {"dataset": "trend", "metrics": ["out_rate"], "limit": 30}, 0, 5, 6, 5),
    _w("pg-tr-groups", "line", "每日发运完成率", {"dataset": "trend", "metrics": ["ship_rate"], "limit": 30}, 6, 5, 6, 5),
]

PAGE_METRICS = [
    _w("pm-nonnew", "line", "非新品拦截率趋势",
       {"dataset": "metrics_nonnew_daily", "dimension": "date", "metrics": ["nonnew_rate"],
        "limit": 60, "sort": {"dir": "asc"}, "target": 96.5, "y_min": 91, "y_max": 101}, 0, 0, 12, 5),
    _w("pm-new", "line", "新品拦截率趋势",
       {"dataset": "metrics_new_daily", "dimension": "date", "metrics": ["new_rate"],
        "limit": 60, "sort": {"dir": "asc"}, "target": 90, "y_min": 86, "y_max": 101}, 0, 5, 12, 5),
    _w("pm-bo", "line", "BO 订单七天满足率趋势",
       {"dataset": "metrics_bo_daily", "dimension": "date", "metrics": ["bo_rate"],
        "limit": 60, "sort": {"dir": "asc"}, "target": 70, "y_min": 0, "y_max": 101}, 0, 10, 12, 5),
]
PAGE_METRICS_ESCAPE = [
    _w("pe-modes", "bar", "未拦截行按满足方式",
       {"dataset": "metrics_escape_modes", "dimension": "mode", "metrics": ["miss_rows"],
        "limit": 20, "sort": {"dir": "desc"}, "orientation": "horizontal"}, 0, 0, 6, 4),
    _w("pe-buckets", "bar", "未拦截 SKU 行数分布",
       {"dataset": "metrics_escape_buckets", "dimension": "bucket", "metrics": ["miss_sku", "miss_rows"],
        "limit": 10, "orientation": "vertical"}, 6, 0, 6, 4),
    _w("pe-cards", "cards", "未拦截 SKU 分档",
       {"dataset": "metrics_escape_buckets", "dimension": "bucket", "metrics": ["miss_sku", "miss_rows"],
        "limit": 10}, 0, 4, 12, 2),
    _w("pe-top", "bar", "未拦截行数最多的 SKU",
       {"dataset": "metrics_escape_top", "dimension": "part_code", "metrics": ["miss_rows"],
        "limit": 12, "orientation": "horizontal"}, 0, 6, 12, 4),
]

# ============================================================
# 入库总览：专用看板组件（type="inbound" + spec.block）
# 默认布局按设计板块顺序，拆成可在看板总台独立拖拽/缩放/隐藏的组件。
# ============================================================
INBOUND_BLOCKS = [
    {"block": "kpi_transit", "title": "在途车次", "kpi": True,
     "desc": "未确认到货且近 3 天装载的在途车次、箱数、件数与金额"},
    {"block": "kpi_unshipped", "title": "已装箱未发运", "kpi": True,
     "desc": "已装箱未发运的箱数、件数、金额与最早装箱日期"},
    {"block": "kpi_tomorrow", "title": "明天到货车次", "kpi": True,
     "desc": "已设置预计到货时间为明天的在途车次"},
    {"block": "kpi_arrived_today", "title": "今日已到车次", "kpi": True,
     "desc": "到货清点时间落在业务日的车次、箱数、件数与金额"},
    {"block": "kpi_today_received", "title": "今日已收", "kpi": True,
     "desc": "业务日收货行数、金额与件数"},
    {"block": "kpi_today_putaway", "title": "今日已上架", "kpi": True,
     "desc": "业务日上架行数、金额、件数与今日上架率"},
    {"block": "kpi_month_received", "title": "本月已收", "kpi": True,
     "desc": "当月 1 日至业务日的收货行数、金额与件数"},
    {"block": "kpi_month_unreceived", "title": "本月未收", "kpi": True,
     "desc": "当前未收结余的行数、金额与件数"},
    {"block": "inbound_alerts", "title": "预警与明细", "kpi": False,
     "desc": "5 类到期预警卡（点击切换）及对应明细表"},
    {"block": "transit_by_center", "title": "在途 · 按中心仓", "kpi": False,
     "desc": "在途车次按中心仓汇总"},
    {"block": "arrived_by_center", "title": "今日已到 · 按中心仓", "kpi": False,
     "desc": "今日已到车次按中心仓汇总"},
    {"block": "transit_by_load", "title": "在途车次明细", "kpi": False,
     "desc": "在途装载单明细，含类型、同车整车单与人工预计到货时间"},
    {"block": "arrived_by_load", "title": "今日已到车次明细", "kpi": False,
     "desc": "今日已到装载单明细，含到货确认时间、类型与同车整车单"},
    {"block": "unshipped_by_source", "title": "未发 · 按来源库房", "kpi": False,
     "desc": "已装箱未发运按来源库房汇总"},
    {"block": "unreceived_by_source", "title": "未收 · 按来源库房", "kpi": False,
     "desc": "未收结余按来源库房汇总与金额分布"},
    {"block": "unreceived_by_date", "title": "未收 · 按订单日期", "kpi": False,
     "desc": "未收结余按订单日期汇总，超期日期标记"},
    {"block": "received_vs_putaway", "title": "已收 vs 上架 · 按来源库房", "kpi": False,
     "desc": "本月收货按来源库房的收货量、已上架量、未上架量与上架率"},
    {"block": "pending_by_zone", "title": "已收货未上架 · 按库区", "kpi": False,
     "desc": "已收货未上架按库区汇总与行数分布"},
    {"block": "pending_by_date_zone", "title": "已收货未上架 · 按收货日期 × 库区", "kpi": False,
     "desc": "已收货未上架行数按收货日期 × 库区矩阵展示，含行合计与列合计"},
    {"block": "hourly_lines", "title": "当天每小时收货 / 上架 · 行数", "kpi": False,
     "desc": "业务日每小时收货与上架行数折线"},
    {"block": "hourly_amount", "title": "当天每小时收货 / 上架 · 金额", "kpi": False,
     "desc": "业务日每小时收货与上架金额折线（万元）"},
    {"block": "daily_lines", "title": "每日收货 / 上架 · 行数", "kpi": False,
     "desc": "本月每日收货与上架行数折线"},
    {"block": "daily_amount", "title": "每日收货 / 上架 · 金额", "kpi": False,
     "desc": "本月每日收货与上架金额折线（万元）"},
    {"block": "detail_links", "title": "明细下钻", "kpi": False,
     "desc": "各明细入口与字段说明"},
]

_INBOUND_BLOCK_MAP = {item["block"]: item for item in INBOUND_BLOCKS}
_INBOUND_LAYOUT = [
    ("kpi_transit", 0, 0, 3, 3), ("kpi_unshipped", 3, 0, 3, 3),
    ("kpi_tomorrow", 6, 0, 3, 3), ("kpi_arrived_today", 9, 0, 3, 3),
    ("kpi_today_received", 0, 3, 3, 3), ("kpi_today_putaway", 3, 3, 3, 3),
    ("kpi_month_received", 6, 3, 3, 3), ("kpi_month_unreceived", 9, 3, 3, 3),
    ("inbound_alerts", 0, 6, 12, 12),
    ("transit_by_center", 0, 18, 6, 6), ("arrived_by_center", 6, 18, 6, 6),
    ("transit_by_load", 0, 24, 12, 7), ("arrived_by_load", 0, 31, 12, 7),
    ("unshipped_by_source", 0, 38, 12, 5),
    ("unreceived_by_source", 0, 43, 12, 6), ("unreceived_by_date", 0, 49, 12, 7),
    ("received_vs_putaway", 0, 56, 12, 6),
    ("pending_by_zone", 0, 62, 12, 6), ("pending_by_date_zone", 0, 68, 12, 6),
    ("hourly_lines", 0, 74, 6, 6), ("hourly_amount", 6, 74, 6, 6),
    ("daily_lines", 0, 80, 6, 7), ("daily_amount", 6, 80, 6, 7),
    ("detail_links", 0, 87, 12, 5),
]
PAGE_INBOUND = [
    _w(
        "in-%s" % block,
        "inbound",
        _INBOUND_BLOCK_MAP[block]["title"],
        {"block": block},
        x, y, w, h,
    )
    for block, x, y, w, h in _INBOUND_LAYOUT
]

PAGE_TEMPLATES = [
    {"key": "overview", "name": "今日总览", "widgets": PAGE_OVERVIEW},
    {"key": "labor", "name": "人工作业量", "widgets": PAGE_LABOR},
    {"key": "labor_summary", "name": "人工作业量 · 汇总", "widgets": PAGE_LABOR_SUMMARY},
    {"key": "metrics", "name": "指标监控", "widgets": PAGE_METRICS},
    {"key": "metrics_escape", "name": "本地拦截分析", "widgets": PAGE_METRICS_ESCAPE},
    {"key": "inbound", "name": "入库总览", "widgets": PAGE_INBOUND},
]

# 没有独立导航项的子页面复用所属导航页的权限。
PAGE_PERM_ALIASES = {"labor_summary": "page.labor", "metrics_escape": "page.metrics"}


def page_perm(key):
    return PAGE_PERM_ALIASES.get(key, "page." + str(key))
