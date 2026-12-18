# -*- coding: utf-8 -*-
"""分仓调拨计划的数据解析。

只读 openpyxl 的缓存值，不计算公式；所有列按表头名定位，不写死列号。
源文件都是 WMS/ERP 导出，表头可能带空格或全角括号，因此统一归一化。
"""
import io
import os
import re
import time
import warnings
from collections import defaultdict
from datetime import date, datetime

import openpyxl

warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl")


class PlanParseError(ValueError):
    """源文件缺少必要 sheet/列，或格式无法识别。"""


ORDER_DOC_TYPES = {"紧急订单", "绿色通道订单", "绿通订单", "油品订单", "普通订单"}
ORDER_BIZ_TYPES = {"备件", "附件"}
CANCELLED_STATUS = {"取消", "已取消", "作废"}

#: 源文件里的仓库名 -> 计划仓库 code（未列出的原样保留）
WAREHOUSE_ALIASES = {
    "华南分仓": "华南分仓",
    "华北分仓": "华北分仓",
    "华东分仓": "华东分仓",
    "华中分仓": "华中分仓",
    "四川分仓": "四川分仓",
    "云南分仓": "云南分仓",
    "贵州分仓": "贵州分仓",
    "重庆分仓": "重庆分仓",
    "西北分仓": "西北分仓",
    "新疆前置仓": "新疆前置仓",
    "电商总仓": "电商总仓",
    "生态总仓": "生态总仓",
    "生态空港仓": "生态空港仓",
    "生态空港": "生态空港仓",
    "旧件仓": "旧件仓",
}


def text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip().replace("\u3000", " ").strip()
    return str(value).strip()


def norm(value):
    """表头/枚举归一化：去空白、全角括号转半角、去掉不换行空格。"""
    s = text(value)
    s = s.replace("（", "(").replace("）", ")").replace("\xa0", " ")
    return re.sub(r"\s+", "", s)


def number(value, default=0.0):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "").replace("，", "")
    if not s:
        return default
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def integer(value, default=0):
    return int(round(number(value, default)))


def date_of(value):
    """订单创建时间 -> date；兼容 datetime / 2026-12-01 / 2026/12/1 / 2026年12月1日。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    m = re.search(r"(20\d{2})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def month_of(value):
    """订单创建时间 -> YYYY-MM；兼容 datetime / 2026-12-01 / 2026/12/1 / 2026年12月。"""
    dt = date_of(value)
    if dt:
        return dt.strftime("%Y-%m")
    if value is None or value == "":
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m")
    s = str(value).strip()
    m = re.search(r"(20\d{2})\s*[-/年.]\s*(\d{1,2})", s)
    if m:
        return "%s-%02d" % (m.group(1), int(m.group(2)))
    return ""


def header_map(ws):
    """返回 {归一化表头: [0-based 列号, ...]}。重复列名保留全部出现次序。"""
    # read_only 模式下 dimension 可能是 1x1（模板/导出文件常见），先重置再读表头，
    # 否则 iter_rows 只会返回 A1，所有列都找不到。
    ws.reset_dimensions()
    first = None
    for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
        first = row
        break
    if not first:
        raise PlanParseError("文件没有表头")
    result = {}
    for idx, value in enumerate(first):
        key = norm(value)
        if not key:
            continue
        result.setdefault(key, []).append(idx)
    return result


def need(hm, *names, occurrence=0):
    for name in names:
        key = norm(name)
        if key in hm and len(hm[key]) > occurrence:
            return hm[key][occurrence]
    raise PlanParseError("缺少列：%s" % " / ".join(names))


def optional(hm, *names, occurrence=0):
    try:
        return need(hm, *names, occurrence=occurrence)
    except PlanParseError:
        return None


def _load(path):
    if not path or not os.path.exists(path):
        raise PlanParseError("文件不存在：%s" % path)
    # 网络盘（Z:）上 openpyxl 会边解析边随机读 zip，链路抖动时抛 Errno 22；
    # 先一次性读入内存，后续解析不再碰网络，同时避免重复 IO。
    data = None
    last_exc = None
    for attempt in range(3):
        try:
            with open(path, "rb") as handle:
                data = handle.read()
            break
        except OSError as exc:
            last_exc = exc
            time.sleep(0.8 * (attempt + 1))
    if data is None:
        raise PlanParseError("无法读取 Excel：%s" % last_exc)
    try:
        return openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise PlanParseError("无法打开 Excel：%s" % exc)


def _sheet(wb, names):
    for name in names:
        if name in wb.sheetnames:
            return wb[name]
    return wb.active


def _rows(ws):
    ws.reset_dimensions()
    it = ws.iter_rows(min_row=2, values_only=True)
    for row in it:
        if row is None:
            continue
        if not any(value is not None and str(value).strip() != "" for value in row):
            continue
        yield row


def _cell(row, idx, default=None):
    if idx is None or idx >= len(row):
        return default
    return row[idx]


# ---------------------------------------------------------------- 主数据
def parse_master(path):
    """备件主数据：零件编码 / 翻包SNP / 调拨SNP / 体积（第二个同名列）。"""
    wb = _load(path)
    try:
        ws = _sheet(wb, ("备件主数据",))
        hm = header_map(ws)
        c_code = need(hm, "零件编码", "零件代码")
        c_name = optional(hm, "零件名称")
        c_wrap = optional(hm, "翻包SNP")
        c_transfer = optional(hm, "调拨SNP")
        # 模板里“体积（m³）”出现两次：第 1 个是净体积，第 2 个是翻包后体积；
        # 原分析表 AE 取的是第 53 列（第二个），这里保持同一口径。
        c_volume = optional(hm, "体积(m³)", "体积", occurrence=1)
        result = {}
        for row in _rows(ws):
            code = text(_cell(row, c_code))
            if not code:
                continue
            result[code] = {
                "part_name": text(_cell(row, c_name)) if c_name is not None else "",
                "wrap_snp": number(_cell(row, c_wrap)) if c_wrap is not None else 0.0,
                "transfer_snp": number(_cell(row, c_transfer)) if c_transfer is not None else 0.0,
                "volume": number(_cell(row, c_volume)) if c_volume is not None else 0.0,
            }
        return result
    finally:
        wb.close()


def parse_price(path):
    """销售价格表：零件编码 / 销售状态 / 批售价。"""
    wb = _load(path)
    try:
        ws = _sheet(wb, ("价格表", "货品管理-销售信息1"))
        hm = header_map(ws)
        c_code = need(hm, "零件编码", "零件代码")
        c_name = optional(hm, "零件名称")
        c_status = optional(hm, "销售状态")
        c_price = need(hm, "批售价", "销售价(门店)")
        result = {}
        dup = 0
        for row in _rows(ws):
            code = text(_cell(row, c_code))
            if not code:
                continue
            if code in result:
                dup += 1
            result[code] = {
                "part_name": text(_cell(row, c_name)) if c_name is not None else "",
                "sales_status": text(_cell(row, c_status)) if c_status is not None else "",
                "price": number(_cell(row, c_price)),
            }
        return result, dup
    finally:
        wb.close()


def parse_supply(path):
    """供应信息：零件编码 / 状态 / 是否分仓备货 / 分库备货。

    返回 (零件级字典, 原始行数)。零件级规则：
    - 任一行状态=停用 -> 不进入“不做调拨”（停用件仍可正常调拨）；
    - 任一行是否分仓备货=是 -> 按 A5 规则过滤，不进入“不做调拨”；
    - 其余（含全部 否）进入候选。
    """
    wb = _load(path)
    try:
        ws = _sheet(wb, ("null1", "供应信息"))
        hm = header_map(ws)
        c_code = need(hm, "零件编码", "零件代码")
        c_name = optional(hm, "零件名称", "物料名称")
        c_status = optional(hm, "状态")
        c_branch = optional(hm, "是否分仓备货")
        c_sub = optional(hm, "分库备货")
        c_lead = optional(hm, "到货周期 L/T（月）", "到货周期L/T（月）", "到货周期")
        result = {}
        rows = 0
        for row in _rows(ws):
            code = text(_cell(row, c_code))
            if not code:
                continue
            rows += 1
            item = result.setdefault(code, {
                "part_name": "",
                "statuses": set(),
                "branch_flags": set(),
                "sub_flags": set(),
                "lead_months": None,
            })
            name = text(_cell(row, c_name)) if c_name is not None else ""
            if name and not item["part_name"]:
                item["part_name"] = name
            if c_status is not None:
                item["statuses"].add(text(_cell(row, c_status)))
            if c_branch is not None:
                item["branch_flags"].add(text(_cell(row, c_branch)))
            if c_sub is not None:
                item["sub_flags"].add(text(_cell(row, c_sub)))
            if c_lead is not None:
                raw_lead = text(_cell(row, c_lead))
                try:
                    lead = float(raw_lead)
                except (TypeError, ValueError):
                    lead = None
                if lead is not None and item["lead_months"] is None:
                    item["lead_months"] = lead
        return result, rows
    finally:
        wb.close()


def supply_is_no_transfer(item):
    if not item:
        return False
    if "停用" in item.get("statuses", set()):
        return False
    if "是" in item.get("branch_flags", set()):
        return False
    return True


# ---------------------------------------------------------------- 库存 / 在途
def parse_stock(path):
    """供应链库存：仓库 / 零件代码 / 可用数。返回 part -> {warehouse: qty}。"""
    wb = _load(path)
    try:
        ws = _sheet(wb, ("供应链库存1", "库存汇总"))
        hm = header_map(ws)
        c_wh = need(hm, "仓库", "仓库名称")
        c_code = need(hm, "零件代码", "零件编码")
        c_name = optional(hm, "零件名称")
        c_qty = need(hm, "可用数", "在库数")
        stock = defaultdict(lambda: defaultdict(float))
        parts = {}
        rows = 0
        for row in _rows(ws):
            code = text(_cell(row, c_code))
            if not code:
                continue
            wh = WAREHOUSE_ALIASES.get(text(_cell(row, c_wh)), text(_cell(row, c_wh)))
            if not wh:
                continue
            rows += 1
            stock[code][wh] += number(_cell(row, c_qty))
            name = text(_cell(row, c_name)) if c_name is not None else ""
            if name and code not in parts:
                parts[code] = name
        return {code: dict(value) for code, value in stock.items()}, parts, rows
    finally:
        wb.close()


def parse_asn(path):
    """ASN 在途：仅“代理商采购入库调拨单”，在途 = 记账数 - 已上架数。"""
    wb = _load(path)
    try:
        ws = _sheet(wb, ("ASN明细管理1", "ASN明细管理"))
        hm = header_map(ws)
        c_type = need(hm, "单据类型")
        c_code = need(hm, "零件编码", "零件代码")
        c_name = optional(hm, "零件名称")
        c_book = need(hm, "记账数")
        c_shelved = need(hm, "已上架数")
        result = defaultdict(float)
        parts = {}
        rows = 0
        for row in _rows(ws):
            if text(_cell(row, c_type)) != "代理商采购入库调拨单":
                continue
            code = text(_cell(row, c_code))
            if not code:
                continue
            rows += 1
            result[code] += number(_cell(row, c_book)) - number(_cell(row, c_shelved))
            name = text(_cell(row, c_name)) if c_name is not None else ""
            if name and code not in parts:
                parts[code] = name
        return {code: qty for code, qty in result.items() if abs(qty) > 1e-9}, parts, rows
    finally:
        wb.close()


# ---------------------------------------------------------------- 订单池
def parse_orders(path):
    """出库订单池明细。

    统一过滤：单据类型 紧急/绿色通道/绿通/油品/普通、状态剔除取消、业务类型 备件/附件、月份按订单创建时间、
    销量取“数量”。返回按仓库/零件与全国的月度量、频次，以及当前订单需求。
    """
    wb = _load(path)
    try:
        ws = _sheet(wb, ("null1", "订单池明细"))
        hm = header_map(ws)
        c_wh = need(hm, "一级仓库", "仓库", "仓库名称")
        c_status = need(hm, "状态")
        c_doc = need(hm, "单据类型")
        c_biz = need(hm, "业务类型")
        c_time = need(hm, "订单创建时间", "创建时间")
        c_code = need(hm, "零件编码", "零件代码")
        c_name = optional(hm, "零件名称")
        c_qty = need(hm, "数量", "出库数量")
        c_order = optional(hm, "订单号", "订单编号", "订单编码")

        by_wh = defaultdict(float)
        by_all = defaultdict(float)
        month_wh = defaultdict(float)
        month_wh_orders = defaultdict(set)
        month_all = defaultdict(float)
        month_all_orders = defaultdict(set)
        month_days = defaultdict(set)
        date_min = None
        date_max = None
        parts = {}
        rows = 0
        kept = 0
        for row in _rows(ws):
            rows += 1
            if text(_cell(row, c_doc)) not in ORDER_DOC_TYPES:
                continue
            if text(_cell(row, c_status)) in CANCELLED_STATUS:
                continue
            if text(_cell(row, c_biz)) not in ORDER_BIZ_TYPES:
                continue
            code = text(_cell(row, c_code))
            if not code:
                continue
            dt = date_of(_cell(row, c_time))
            month = dt.strftime("%Y-%m") if dt else month_of(_cell(row, c_time))
            if not month:
                continue
            qty = number(_cell(row, c_qty))
            # 口径：销量取“数量”，不考虑退货冲销；退回/负数行不计入销量。
            if qty <= 0:
                continue
            wh = WAREHOUSE_ALIASES.get(text(_cell(row, c_wh)), text(_cell(row, c_wh)))
            order_no = text(_cell(row, c_order)) if c_order is not None else ""
            kept += 1
            if dt:
                month_days[(month, wh)].add(dt.day)
                date_min = dt if date_min is None or dt < date_min else date_min
                date_max = dt if date_max is None or dt > date_max else date_max
            by_wh[(wh, code)] += qty
            by_all[code] += qty
            month_wh[(month, wh, code)] += qty
            month_all[(month, code)] += qty
            if order_no:
                month_wh_orders[(month, wh, code)].add(order_no)
                month_all_orders[(month, code)].add(order_no)
            name = text(_cell(row, c_name)) if c_name is not None else ""
            if name and code not in parts:
                parts[code] = name
        return {
            "rows": rows,
            "kept": kept,
            "by_warehouse": dict(by_wh),
            "by_all": dict(by_all),
            "month_warehouse": dict(month_wh),
            "month_warehouse_orders": {k: len(v) for k, v in month_wh_orders.items()},
            "month_all": dict(month_all),
            "month_all_orders": {k: len(v) for k, v in month_all_orders.items()},
            "month_days": {k: len(v) for k, v in month_days.items()},
            "date_min": date_min.isoformat() if date_min else "",
            "date_max": date_max.isoformat() if date_max else "",
            "parts": parts,
        }
    finally:
        wb.close()


# ---------------------------------------------------------------- 替代编码
def parse_substitution(path):
    """替代编码：返回 new -> {old, monthly_avg, purchase_count}。

    模板 `替代编码` 的列：B=旧零件编码、D=替换零件编码(新)、O=替换零件编码(旧)、
    Q=零件编码(旧)、S=替代前编码月均销量、T=替代前编码次数。
    """
    wb = _load(path)
    try:
        ws = _sheet(wb, ("替代编码",))
        hm = header_map(ws)
        c_status = optional(hm, "状态")
        c_code = need(hm, "零件编码", "零件代码")
        c_new = need(hm, "替换零件编码(新)", "替换零件编码（新）", "新零件编码")
        c_old = optional(hm, "替换零件编码(旧)", "替换零件编码（旧）", "旧零件编码")
        c_avg = optional(hm, "替代前编码月均销量", "替代前月均销量")
        c_count = optional(hm, "替代前编码次数", "替代前次数")
        c_code2 = optional(hm, "零件编码", occurrence=1)
        rows = {}
        for row in _rows(ws):
            status = text(_cell(row, c_status)) if c_status is not None else ""
            if status and status not in ("生效", "正常"):
                continue
            new = text(_cell(row, c_new))
            if not new:
                continue
            candidates = [
                text(_cell(row, c_old)) if c_old is not None else "",
                text(_cell(row, c_code2)) if c_code2 is not None else "",
                text(_cell(row, c_code)),
            ]
            old = next((item for item in candidates if item and item != new), "")
            if not old:
                continue
            rows[(old, new)] = {
                "old_code": old,
                "new_code": new,
                "monthly_avg": number(_cell(row, c_avg)) if c_avg is not None else 0.0,
                "purchase_count": integer(_cell(row, c_count)) if c_count is not None else 0,
                "status": status,
            }
        return rows
    finally:
        wb.close()


# ---------------------------------------------------------------- 工具
def inspect_file(path):
    """上传后快速返回 sheet/行数/表头，便于前端确认文件类型。"""
    wb = _load(path)
    try:
        ws = wb.active
        ws.reset_dimensions()
        hm = header_map(ws)
        count = 0
        for _ in _rows(ws):
            count += 1
        return {
            "sheet": ws.title,
            "sheets": list(wb.sheetnames),
            "rows": count,
            "headers": list(hm.keys())[:40],
        }
    finally:
        wb.close()


#: 上传预校验：每个 kind 的必备列（表头归一化后命中任一候选名即可），与各 parse_* 的 need() 一致。
PRECHECK_REQUIRED = {
    "master": (("零件编码", "零件代码"),),
    "price": (("零件编码", "零件代码"), ("批售价", "销售价(门店)")),
    "supply": (("零件编码", "零件代码"),),
    "stock": (("仓库", "仓库名称"), ("零件代码", "零件编码"), ("可用数", "在库数")),
    "asn": (("单据类型",), ("零件编码", "零件代码"), ("记账数",), ("已上架数",)),
    "orders": (("一级仓库", "仓库", "仓库名称"), ("状态",), ("单据类型",), ("业务类型",),
               ("订单创建时间", "创建时间"), ("零件编码", "零件代码"), ("数量", "出库数量")),
    "substitution": (("零件编码", "零件代码"),
                     ("替换零件编码(新)", "替换零件编码（新）", "新零件编码")),
}

#: 上传预校验：每个 kind 的 sheet 偏好（与各 parse_* 的 _sheet() 调用一致）。
PRECHECK_SHEETS = {
    "master": ("备件主数据",),
    "price": ("价格表", "货品管理-销售信息1"),
    "supply": ("null1", "供应信息"),
    "stock": ("供应链库存1", "库存汇总"),
    "asn": ("ASN明细管理1", "ASN明细管理"),
    "orders": ("null1", "订单池明细"),
    "substitution": ("替代编码",),
}


def _preview_cell(value):
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def precheck(path, kind):
    """上传前预校验：列齐全性 / 行数 / 日期范围 + 前 20 行预览。

    不抛异常：无法打开、缺 sheet、缺列都收进 errors；缺数据行进 warnings。
    返回 {ok, warnings, errors, rows, headers, preview, date_min, date_max, sheet}。
    """
    result = {
        "ok": True,
        "warnings": [],
        "errors": [],
        "rows": 0,
        "headers": [],
        "preview": [],
        "date_min": "",
        "date_max": "",
        "sheet": "",
    }
    try:
        wb = _load(path)
    except PlanParseError as exc:
        result["ok"] = False
        result["errors"].append(str(exc))
        return result
    try:
        ws = _sheet(wb, PRECHECK_SHEETS.get(kind, ()))
        result["sheet"] = ws.title
        hm = header_map(ws)
        raw_header = []
        for row in ws.iter_rows(min_row=1, max_row=1, values_only=True):
            raw_header = list(row)
            break
        result["headers"] = [_preview_cell(v) for v in raw_header]
        for candidates in PRECHECK_REQUIRED.get(kind, ()):
            if not any(norm(name) in hm for name in candidates):
                result["errors"].append("缺少列：%s" % " / ".join(candidates))
        rows = list(_rows(ws))
        result["rows"] = len(rows)
        if not rows:
            result["warnings"].append("没有数据行（可能是空模板）")
        result["preview"] = [[_preview_cell(v) for v in row][:20] for row in rows[:20]]
        if kind == "orders":
            c_time = None
            for name in ("订单创建时间", "创建时间"):
                key = norm(name)
                if key in hm:
                    c_time = hm[key][0]
                    break
            dmin = dmax = None
            if c_time is not None:
                for row in rows:
                    dt = date_of(_cell(row, c_time))
                    if dt:
                        if dmin is None or dt < dmin:
                            dmin = dt
                        if dmax is None or dt > dmax:
                            dmax = dt
            if dmin:
                result["date_min"] = dmin.isoformat()
                result["date_max"] = dmax.isoformat()
            else:
                result["warnings"].append("未识别到订单创建时间，无法校验日期范围")
        result["ok"] = not result["errors"]
        return result
    except PlanParseError as exc:
        result["ok"] = False
        result["errors"].append(str(exc))
        return result
    finally:
        wb.close()


def monthly_keys(months, parts):
    """构造 (month, part) -> 0 的底座，避免引擎里反复 get。"""
    return {(month, part): 0.0 for month in months for part in parts}
