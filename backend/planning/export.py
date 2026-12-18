# -*- coding: utf-8 -*-
"""计划建议的导出（XLSX/CSV）。"""
from backend.exporting import XLSX_FONT_NAME, csv_bytes, xlsx_bytes, xlsx_multi_sheet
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


#: 每列的小数位（None = 取整）。必须与前端 num() 的调用保持一致，否则宽度会算错。
COLUMN_DECIMALS = {"an_amount": 2, "af_volume_total": 2}

#: 导出 XLSX 时始终保留两位小数的字段（金额/体积/单价）；其余数值列只有出现小数时才显示两位。
XLSX_FORCE_DECIMALS = frozenset({"an_amount", "af_volume_total", "ak_price", "ae_volume"})

#: 导出 XLSX 时按文本处理、不套数值格式的字段。
XLSX_TEXT_FIELDS = frozenset({
    "part_code", "part_name", "ah_prev", "warehouse", "forecast_method",
    "override_reason", "override_by_name", "override_at", "reason_code",
})

#: 导出列宽覆盖（字段 → Excel 列宽）；零件名称固定 21。
XLSX_PART_NAME_WIDTH = 21


def xlsx_column_formats(fields):
    """导出列对应的 Excel 数值格式描述；None 表示文本列。"""
    formats = []
    for field in fields:
        if field in XLSX_TEXT_FIELDS:
            formats.append(None)
        elif field in XLSX_FORCE_DECIMALS:
            formats.append("0.00")
        else:
            formats.append("auto")
    return formats

#: 冻结列与操作列的固定宽（px）。最终调拨格子里还有改量差额与铅笔按钮，比纯数值宽。
FIXED_WIDTH_PX = {"part_code": 120, "part_name": 140, "ab_final": 96, "menu": 40, "check": 32}

#: 宽度夹取范围与字号假设（px）
MIN_COL_WIDTH = 28
MAX_COL_WIDTH = 120
HEADER_FONT_PX = 12
BODY_FONT_PX = 11.5
CELL_PADDING = 12

#: 文本列：没有数值最大值，按表头宽度定
TEXT_FIELDS = frozenset({
    "ah_prev", "warehouse", "forecast_method", "override_reason",
    "override_by_name", "override_at", "reason_code",
})


def _text_px(text, font_px):
    """粗估文本像素宽：中文按字号，ASCII 按 0.55 倍字号。"""
    return sum(font_px if ord(ch) > 127 else font_px * 0.55 for ch in text)


def _header_text_px(text, font_px):
    """表头是 600 粗体，ASCII 比正文宽：大写/数字/标点分别取不同倍率。"""
    total = 0.0
    for ch in text:
        if ord(ch) > 127:
            total += font_px
        elif ch.isupper():
            total += font_px * 0.78
        elif ch.isdigit():
            total += font_px * 0.60
        elif ch.islower():
            total += font_px * 0.55
        else:
            total += font_px * 0.42
    return total


def _header_width_px(header, font_px):
    """表头最多折两行时所需的单行像素宽。

    有空格（如「2026-06 销量」）优先在空格处断行；无空格时枚举两行折点，
    取「较长一行最短」的折法，避免「回测WAPE」这类中英混排折成三行。
    """
    parts = header.split()
    if len(parts) > 1:
        return max(_header_text_px(part, font_px) for part in parts)
    best = _header_text_px(header, font_px)
    for index in range(1, len(header)):
        best = min(best, max(_header_text_px(header[:index], font_px), _header_text_px(header[index:], font_px)))
    return best


def _display_text(value, decimals):
    if value is None:
        return "—"
    if decimals is None:
        return "{:,.0f}".format(float(value))
    return "{:,.{}f}".format(float(value), decimals)


def _value_texts(field, max_abs, max_frac, min_value):
    """本列可能出现的最宽几种显示文本。

    必须跟前端 cellText 的渲染规则一致，否则列宽会算窄：
    固定小数位的列（COLUMN_DECIMALS）始终带小数；其余列整数不带、
    非整数带 2 位 —— 只看最大值会漏掉「值小但带小数」更宽的情况。
    """
    if max_abs is None:
        return ["—"]
    decimals = COLUMN_DECIMALS.get(field)
    texts = [_display_text(max_abs, decimals)]
    if decimals is None and max_frac is not None:
        texts.append(_display_text(max_frac, 2))
    if min_value is not None and min_value < 0:
        texts = ["-" + t for t in texts]
    return texts


def column_widths(conn, run_id, period=None):
    """按本批实际数据的最大显示宽度逐列算宽（px）。

    宽度 = max(本列最宽的显示文本, 表头折成两行后的宽度) + 内边距，
    再夹到 [MIN_COL_WIDTH, MAX_COL_WIDTH]。这样 4,849.14 的列会比只有 6 的列宽，
    不会再出现「值挤成一片」。

    表头要按页面渲染的文本算：月份列会替换成「2026-06 销量」，
    不能沿用静态的「销量1」。未传 period 时从 plan_run 反查。

    一次聚合查询扫一遍 plan_line，不按列循环。
    """
    if period is None and conn is not None and run_id is not None:
        row = conn.execute("SELECT period FROM plan_run WHERE id=?", (run_id,)).fetchone()
        period = row[0] if row else None
    headers = list(HEADERS)
    months = engine.months_before(period, engine.MONTHS) if period else []
    for index, month in enumerate(months):
        headers[2 + index] = "%s 销量" % month
    numeric = [f for f in FIELDS if f not in TEXT_FIELDS and f not in FIXED_WIDTH_PX]
    text = [f for f in FIELDS if f in TEXT_FIELDS]
    agg = []
    for f in numeric:
        agg.append("MAX(ABS(%s))" % f)
        if f not in COLUMN_DECIMALS:
            agg.append("MAX(ABS(CASE WHEN %s <> CAST(%s AS INTEGER) THEN %s END))" % (f, f, f))
            agg.append("MIN(%s)" % f)
    agg.extend("MAX(LENGTH(%s))" % f for f in text)
    row = conn.execute("SELECT %s FROM plan_line WHERE run_id=?" % ", ".join(agg), (run_id,)).fetchone()

    stats = {}
    cursor = 0
    for f in numeric:
        if f in COLUMN_DECIMALS:
            stats[f] = (row[cursor] if row else None, None, None)
            cursor += 1
        else:
            stats[f] = tuple(row[cursor + i] if row else None for i in range(3))
            cursor += 3
    text_len = {f: (row[cursor + i] if row else None) for i, f in enumerate(text)}

    widths = dict(FIXED_WIDTH_PX)
    for field, header in zip(FIELDS, headers):
        if field in widths:
            continue
        # 表头最多折两行：有空格时优先在空格处断行，否则按一半字符数折行
        header_px = _header_width_px(header, HEADER_FONT_PX) if header else 0
        if field in TEXT_FIELDS:
            # 文本值不折行，按最长字符数估（中文按字号算）
            value_px = float(text_len.get(field) or 0) * BODY_FONT_PX
        else:
            value_px = max(_text_px(t, BODY_FONT_PX) for t in _value_texts(field, *stats[field]))
        widths[field] = int(round(min(MAX_COL_WIDTH, max(MIN_COL_WIDTH, max(value_px, header_px) + CELL_PADDING))))
    return widths


def full_columns_width(widths=None):
    """全列视图整表宽度 = 各列宽度之和（含行操作列）。

    widths 缺省时用固定宽兜底（没有数据库连接时，例如导出流程）。
    """
    widths = widths or FIXED_WIDTH_PX
    return sum(widths.get(f, MIN_COL_WIDTH) for f in FIELDS) + FIXED_WIDTH_PX["menu"]


def column_spec(period=None, conn=None, run_id=None):
    """导出与前端「导出全列」共用同一份列定义，避免两边漂移。

    传 conn + run_id 时按本批实际数据算列宽；否则用固定宽兜底。
    """
    headers = list(HEADERS)
    months = engine.months_before(period, engine.MONTHS) if period else []
    for index, month in enumerate(months):
        headers[2 + index] = "%s 销量" % month
    widths = column_widths(conn, run_id) if conn is not None and run_id is not None else None
    return {
        "headers": headers,
        "fields": list(FIELDS),
        "months": months,
        "width_px": widths or {f: FIXED_WIDTH_PX.get(f, MIN_COL_WIDTH) for f in FIELDS},
        "full_width": full_columns_width(widths),
    }


# 导出范围枚举：全部行 / 仅建议行 / 仅已调整（有人工改量的行）
SCOPES = ("all", "suggest", "adjusted")
SCOPE_SUFFIX = {"all": "", "suggest": "_建议明细", "adjusted": "_已调整"}


def resolve_scope(only_suggest=False, scope="all"):
    """把前端 only_suggest / scope 归一为导出范围枚举。"""
    if only_suggest:
        return "suggest"
    scope = str(scope or "all").strip().lower()
    if scope not in SCOPES:
        raise ValueError("未知导出范围：%s" % scope)
    return scope


# 内容组开关 → 列裁剪（design-proposal §6.5 导出中心的勾选项）。
# 身份列（零件编码 / 名称 / 分仓）始终保留，不参与裁剪。
ALWAYS_FIELDS = ["part_code", "part_name", "warehouse"]
_VALUE_FIELDS = ["aa_suggest", "ab_final", "al_gap"]
_ADJUST_FIELDS = ["override_qty", "override_reason", "override_by_name", "override_at"]
_CALC_FIELDS = [
    field for field in FIELDS
    if field not in set(ALWAYS_FIELDS + _VALUE_FIELDS + _ADJUST_FIELDS)
]
CONTENT_GROUPS = {
    "values": _VALUE_FIELDS,      # 建议值 / 最终值 / 差额
    "adjust": _ADJUST_FIELDS,     # 调整人 / 原因 / 时间
    "calc": _CALC_FIELDS,         # 计算中间列
}


def resolve_split(split="none"):
    """把前端 split 归一为拆分方式。"""
    value = str(split or "none").strip().lower()
    if value in ("", "none", "flat", "false", "0"):
        return "none"
    if value in ("warehouse", "wh", "sheet", "true", "1"):
        return "warehouse"
    raise ValueError("未知拆分方式：%s" % split)


def resolve_content(content=None):
    """把前端 content 组开关归一为 {group: bool}，缺省全开。

    兼容两种写法：对象 {values: true, ...}（显式开关）与数组 ["values", "calc"]
    （只列启用的组，未列出的视为关闭）。
    """
    if content is None:
        content = {}
    if isinstance(content, (list, tuple)):
        for key in content:
            if key not in CONTENT_GROUPS:
                raise ValueError("未知导出内容组：%s" % key)
        enabled = set(content)
        return {group: group in enabled for group in CONTENT_GROUPS}
    if not isinstance(content, dict):
        raise ValueError("content 参数需为对象或数组")
    for key in content:
        if key not in CONTENT_GROUPS:
            raise ValueError("未知导出内容组：%s" % key)
    resolved = {}
    for group in CONTENT_GROUPS:
        raw = content.get(group, True)
        if raw is None:
            resolved[group] = True
        elif isinstance(raw, bool):
            resolved[group] = raw
        elif isinstance(raw, (int, float)):
            resolved[group] = bool(raw)
        else:
            resolved[group] = str(raw).strip().lower() in ("1", "true", "yes", "on")
    return resolved


def _column_plan(content, spec):
    """按内容组裁剪出 (fields, headers)，保持原始列顺序。"""
    enabled = set(ALWAYS_FIELDS)
    for group, fields in CONTENT_GROUPS.items():
        if content.get(group, True):
            enabled.update(fields)
    fields = []
    headers = []
    for field, header in zip(spec["fields"], spec["headers"]):
        if field in enabled:
            fields.append(field)
            headers.append(header)
    return fields, headers


def _scope_clause(scope):
    """导出范围的 WHERE 子句。_run_and_lines 与 scope_count 共用，避免两处拼 SQL 漂移。"""
    filters = []
    if scope == "suggest":
        filters.append("aa_suggest > 0")
    elif scope == "adjusted":
        filters.append("override_qty IS NOT NULL")
    return "WHERE run_id=?" + (" AND " + " AND ".join(filters) if filters else "")


def _run_and_lines(conn, run_id, scope="all"):
    run = conn.execute("SELECT * FROM plan_run WHERE id=?", (run_id,)).fetchone()
    if not run:
        raise ValueError("计划不存在")
    run = dict(run)
    lines = [dict(row) for row in conn.execute(
        "SELECT * FROM plan_line " + _scope_clause(scope) + " ORDER BY aa_suggest DESC, id",
        (run_id,)
    )]
    return run, lines


def scope_count(conn, run_id, only_suggest=False, scope="all"):
    """导出范围内的行数（与 _run_and_lines 同口径，用于留痕与 KPI 对账）。"""
    scope = resolve_scope(only_suggest, scope)
    if not conn.execute("SELECT id FROM plan_run WHERE id=?", (run_id,)).fetchone():
        raise ValueError("计划不存在")
    return conn.execute(
        "SELECT COUNT(*) FROM plan_line " + _scope_clause(scope), (run_id,)
    ).fetchone()[0]


def _preamble(run, summary, warehouse_label):
    return [
        ["计划期", run["period"]],
        ["仓库", warehouse_label],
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


def run_export(conn, run_id, fmt="xlsx", only_suggest=False, scope="all",
               content=None, split="none"):
    scope = resolve_scope(only_suggest, scope)
    split = resolve_split(split)
    content = resolve_content(content)
    run, lines = _run_and_lines(conn, run_id, scope)
    spec = column_spec(run["period"])
    fields, header = _column_plan(content, spec)
    formats = xlsx_column_formats(fields)
    summary = summary_json(run.get("summary_json"))
    preamble = _preamble(run, summary, run["warehouse"])
    width_overrides = {}
    if "part_name" in fields:
        width_overrides[fields.index("part_name") + 1] = XLSX_PART_NAME_WIDTH
    def build_rows(line_list):
        return [[line.get(field) for field in fields] for line in line_list]

    filename = "分仓调拨计划_%s_%s%s" % (
        run["warehouse"], run["period"], SCOPE_SUFFIX[scope]
    )
    if fmt == "csv":
        if split == "warehouse":
            raise ValueError("CSV 不支持按仓库拆 sheet，请改用 xlsx")
        content_bytes = csv_bytes([header] + build_rows(lines))
        return content_bytes, "text/csv; charset=utf-8", filename + ".csv"

    if split == "none":
        sheets = [
            ("说明", [], None, preamble),
            ("调拨建议", build_rows(lines), header, ()),
        ]
    else:
        groups = {}
        fallback = run["warehouse"] or "全部"
        for line in lines:
            wh = (line.get("warehouse") or "").strip() or fallback
            groups.setdefault(wh, []).append(line)
        sheets = [("说明", [], None, preamble)]
        sheets.extend(
            (wh, build_rows(groups[wh]), header, ()) for wh in sorted(groups)
        )
    content_bytes = xlsx_multi_sheet(
        sheets,
        formats=formats,
        font_name=XLSX_FONT_NAME,
        wrap_header=True,
        header_height=36,
        scan_all=True,
        width_overrides=width_overrides,
    )
    return content_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename + ".xlsx"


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
