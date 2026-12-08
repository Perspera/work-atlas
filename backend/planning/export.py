# -*- coding: utf-8 -*-
"""计划建议的导出（XLSX/CSV）。"""
from backend.exporting import csv_bytes, xlsx_bytes
from backend.planning import engine
from backend.planning.schema import summary_json

HEADERS = [
    "零件编码", "零件名称", "销量1", "销量2", "销量3", "销量4", "销量5", "销量6",
    "订单池需求", "六月加权", "当月折算", "华南月均", "替代前月均", "近7月采购次数",
    "全国采购次数", "全国需求数量",
    "华北", "华东", "华南", "生态总仓", "电商总仓", "生态空港",
    "在途", "总部BO", "经销商BO", "库存月数", "标准库存", "华南库存(1)",
    "建议调拨", "最终调拨", "最小包装", "箱数", "体积", "总体积",
    "不做调拨", "替代前编码", "替代前库存+在途", "替代前采购次数",
    "批售价", "计划差额", "月均销量", "金额(万元)",
    "分仓", "预测月需求", "安全库存", "目标库存", "预测方法", "回测WAPE",
    "人工调整量", "调整原因", "调整人", "调整时间",
    "未建议原因",
]

AUDIT_HEADERS = ["审核人", "审核时间", "发布人", "发布时间"]
AUDIT_FIELDS = ["reviewed_by_name", "reviewed_at", "published_by_name", "published_at"]

FIELDS = [
    "part_code", "part_name", "m1", "m2", "m3", "m4", "m5", "m6",
    "i_order", "j6_avg", "current_est", "j_avg", "k_sub", "l_count", "m_nat_count", "n_nat_qty",
    "o_hb", "p_hd", "q_hn", "r_ec", "s_ec_shop", "t_air",
    "u_intransit", "v_bo", "w_dealer", "x_months", "y_std", "z_std",
    "aa_suggest", "ab_final", "ac_pack", "ad_cartons", "ae_volume", "af_volume_total",
    "ag_no_transfer", "ah_prev", "ai_prev_stock", "aj_prev_count",
    "ak_price", "al_gap", "am_avg", "an_amount",
    "warehouse", "forecast_demand", "safety_stock", "target_stock", "forecast_method", "forecast_wape",
    "override_qty", "override_reason", "override_by_name", "override_at",
    "reason_code",
]


def column_spec(period=None):
    """导出与前端“导出全列”共用同一份列定义，避免两边漂移。"""
    headers = list(HEADERS)
    months = engine.months_before(period, engine.MONTHS) if period else []
    for index, month in enumerate(months):
        headers[2 + index] = "%s 销量" % month
    return {"headers": headers, "fields": list(FIELDS), "months": months}


def _run_and_lines(conn, run_id, only_suggest=False):
    run = conn.execute("SELECT * FROM plan_run WHERE id=?", (run_id,)).fetchone()
    if not run:
        raise ValueError("计划不存在")
    run = dict(run)
    clause = "WHERE run_id=?" + (" AND aa_suggest>0" if only_suggest else "")
    lines = [dict(row) for row in conn.execute(
        "SELECT * FROM plan_line " + clause + " ORDER BY aa_suggest DESC, id", (run_id,)
    )]
    return run, lines


def run_export(conn, run_id, fmt="xlsx", only_suggest=False):
    run, lines = _run_and_lines(conn, run_id, only_suggest)
    spec = column_spec(run["period"])
    header = spec["headers"] + AUDIT_HEADERS
    summary = summary_json(run.get("summary_json"))
    preamble = [
        ["计划期", run["period"]],
        ["仓库", run["warehouse"]],
        ["状态", run["status"]],
        ["计划版本", run.get("plan_version") or "v1.0"],
        ["公式版本", run.get("formula_version") or ""],
        ["生成时间", run.get("finished_at") or ""],
        ["月均口径", "%s（当月权重 %.0f%%，覆盖 %s 天）" % (
            summary.get("demand_mode") or "complete_months",
            (float(summary.get("current_beta") or 0)) * 100,
            summary.get("observed_days") or 0,
        )],
        ["口径说明", "销量/频次来自出库订单池明细：本仓筛一级仓库=华南分仓；单据类型仅紧急/绿通/油品/普通；"
                     "状态剔除取消；业务类型仅备件/附件；月份按订单创建时间；销量取数量，不扣退货。"],
    ]
    rows = []
    for line in lines:
        rows.append([line.get(field) for field in FIELDS] + [run.get(field) or "" for field in AUDIT_FIELDS])
    filename = "分仓调拨计划_%s_%s%s" % (
        run["warehouse"], run["period"], "_建议明细" if only_suggest else ""
    )
    if fmt == "csv":
        content = csv_bytes([header] + rows)
        return content, "text/csv; charset=utf-8", filename + ".csv"
    content = xlsx_bytes("调拨建议", rows, header=header, preamble=preamble)
    return content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename + ".xlsx"


def no_transfer_export(conn):
    """手工优先、自动其次；被排除的自动项不导出。"""
    merged = {}
    for row in conn.execute(
        "SELECT part_code, part_name, sources FROM plan_no_transfer ORDER BY part_code"
    ):
        merged[row["part_code"]] = [row["part_code"], row["part_name"], row["sources"], "自动", ""]
    for row in conn.execute(
        "SELECT part_code, part_name, reason FROM plan_no_transfer_manual "
        "WHERE active=1 ORDER BY part_code"
    ):
        merged[row["part_code"]] = [
            row["part_code"], row["part_name"], "manual", "手工", row["reason"] or "",
        ]
    rows = [merged[code] for code in sorted(merged)]
    header = ["零件编码", "零件名称", "来源", "类型", "原因"]
    return xlsx_bytes("不做调拨清单", rows, header=header), "不做调拨清单.xlsx"
