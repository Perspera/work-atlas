# -*- coding: utf-8 -*-
"""数据接入：扫描导出目录 → 解析 xlsx/xlsm/csv → 归一并写入 SQLite。

目录契约
    任意文件名.xlsx / .xlsm / .csv
    靠表头识别类型，不依赖文件名：
      发运表：含 订单日期、波次号、订单组号、备件编码、出库时间
      收货上架跟踪：含 收货单号、备件编码、收货人、上架人、收货日期、上架时间
      运输单：含 外部单号（波次号）、状态、承运商、订单组号
              （已停止导入，扫描时识别后跳过；历史 tms_status 数据保留）

命令行
    python ingest.py --scan                  # 扫描一次
    python ingest.py --check                 # 打印最近业务日的复算结果（回归用）
    python ingest.py --import-dealers F.csv  # 导入经销商映射
    python ingest.py --register-waves F.txt --date 2026-09-05   # 批量登记波次
"""
import csv
import hashlib
import io
import json
import os
import re
import sys
import threading
from datetime import date, datetime, time, timedelta

from backend import dm_ledger
from backend.core import db
from backend.archives import outbound_archive

from backend import paths

BASE_DIR = paths.BASE_DIR
EXCEL_EPOCH = datetime(1899, 12, 30)

# 后台扫描线程与「立即扫描」可能同时触发；用模块级锁串行化，避免同一文件
# 被两个线程同时"先查后插"而撞 UNIQUE 约束（线上真实报错）。
_SCAN_LOCK = threading.Lock()

# ---------------------------------------------------------------- 表头字典
SHIP_HEADERS = {
    "order_date": ["订单日期"],
    "wave_no": ["波次号"],
    "wms_no": ["wms单号"],
    "line_no": ["wms单行号"],
    "group_no": ["订单组号"],
    "dealer_full": ["交货地"],
    "zone": ["区"],
    "doc_type": ["订单类型"],
    "freight_free": ["是否免运费"],
    "part_code": ["备件编码"],
    "part_name": ["备件名称"],
    "qty": ["订单数量"],
    "amount": ["金额"],
    "status": ["状态"],
    "wave_time": ["波次号生成时间"],
    "pick_time": ["拣货时间"],
    "check_time": ["复核时间"],
    "out_time": ["出库时间"],
    "pick_qty": ["拣货数量"],
    "out_qty": ["出库数量"],
    "mode": ["发运方式"],
    "warehouse": ["出库仓库名称"],
    "pick_person": ["拣货人"],
    "check_person": ["复核人"],
    "wave_person": ["组波人"],
    "erp_required": ["是否需要回传erp", "是否需要回传ERP"],
    "erp_status": ["回传erp状态", "回传ERP状态"],
    "erp_message": ["回传erp信息", "回传ERP信息"],
    "erp_time": ["回传erp时间", "回传ERP时间"],
}

TMS_HEADERS = {
    "wave_no": ["外部单号（波次号）", "外部单号(波次号)", "外部单号"],
    "status": ["状态"],
    "carrier": ["承运商"],
    "group_no": ["订单组号"],
}

DEALER_HEADERS = {
    "full_name": ["全称", "经销商全称"],
    "short_name": ["简称", "经销商简称"],
    "region": ["区域"],
    "route": ["承运商", "线路", "承运商/线路"],
}

BATTERY_DEALER_HEADERS = {
    "dealer": ["经销商", "经销商全称"],
    "dealer_short": ["简称", "经销商简称"],
    "doc_type": ["单据类型"],
    "freight_free": ["是否免运费"],
    "region": ["区域"],
    "carrier": ["承运商", "线路"],
    "dest_city": ["送达城市"],
    "address": ["地址"],
}

# 收货上架跟踪（WMS「【入库】收货上架跟踪」导出）：一行 = 收货单的一个备件行，
# 同一行同时带「收货」与「上架」两段作业；虚拟库会按 erp仓库名称 拆成多行。
INBOUND_HEADERS = {
    "recv_no": ["收货单号"],
    "batch_no": ["批次号"],
    "part_code": ["备件编码"],
    "part_name": ["备件名称"],
    "lpn": ["lpn", "LPN"],
    "erp_wh": ["erp仓库名称", "ERP仓库名称"],
    "order_type": ["订单类型"],
    "qty_recv": ["收货量"],
    "qty_put": ["上架量"],
    "recv_person": ["收货人"],
    "recv_time": ["收货日期"],
    "recv_day": ["收货日期按天"],
    "put_person": ["上架人"],
    "put_time": ["上架时间"],
    "put_day": ["上架日期"],
    "put_location": ["上架库位"],
    "pms_no": ["pms单号", "PMS单号"],
    "erp_status": ["erp回传状态", "ERP回传状态"],
}

# 备件主数据（ERP 导出）：用「调拨价」当单价，收货/上架金额 = 数量 × 调拨价。
# 实际文件 60MB / 6 个 sheet / 约 28 万个 SKU，且 <dimension> 声明是错的（A1），
# 所以走流式读取，不整表 materialize。
PART_HEADERS = {
    "sku": ["备件编码", "SKU", "物料编码"],
    "part_name": ["备件名称", "物料名称"],
    "price": ["调拨价", "单价", "含税单价", "价格"],
}


def norm_header(value):
    if value is None:
        return ""
    s = str(value).strip().replace("\u3000", " ")
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"\s+", "", s)
    return s.lower()


def num(value, default=0.0):
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "").replace("，", "")
    s = s.replace("¥", "").replace("￥", "").replace("元", "").replace(" ", "")
    if s.endswith("%"):
        try:
            return float(s[:-1]) / 100.0
        except ValueError:
            return default
    try:
        return float(s)
    except ValueError:
        return default


def norm_date(value):
    """归一为 'YYYY-MM-DD'；无法识别返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)):
        try:
            return (EXCEL_EPOCH + timedelta(days=float(value))).strftime("%Y-%m-%d")
        except Exception:
            return None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return "%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    return None


def norm_dt(value):
    """归一为 'YYYY-MM-DD HH:MM:SS'；无法识别返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d 00:00:00")
    if isinstance(value, time):
        return value.strftime("1970-01-01 %H:%M:%S")
    if isinstance(value, (int, float)):
        try:
            return (EXCEL_EPOCH + timedelta(days=float(value))).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    m = re.match(
        r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", s
    )
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4) or 0)
        mm = int(m.group(5) or 0)
        ss = int(m.group(6) or 0)
        return "%04d-%02d-%02d %02d:%02d:%02d" % (y, mo, d, hh, mm, ss)
    # 纯时间 10:24:52 -> 无日期，忽略
    return None


def text(value):
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


# ---------------------------------------------------------------- 文件读取
def _calamine_workbook(path):
    """尝试加载 python-calamine（Rust 解析器，5 万行约 <1s）；未安装返回 None。"""
    try:
        from python_calamine import CalamineWorkbook
    except Exception:  # noqa: BLE001 - 可选依赖缺失/导入失败走 openpyxl
        return None
    try:
        return CalamineWorkbook.from_path(path)
    except Exception:  # noqa: BLE001
        return None


def _calamine_sheet_rows(sheet):
    try:
        rows = sheet.to_python(skip_empty_area=False)
    except TypeError:
        rows = sheet.to_python()
    return rows or []


def _read_xlsx(path):
    """返回 [(sheetname, rows)]，rows 为二维列表。

    优先 python-calamine（快 10×–30×）；未安装或解析异常时回退 openpyxl。
    """
    wb_cal = _calamine_workbook(path)
    if wb_cal is not None:
        try:
            out = []
            for name in wb_cal.sheet_names:
                rows = _calamine_sheet_rows(wb_cal.get_sheet_by_name(name))
                out.append((name, [list(row) for row in rows[:200000]]))
            return out
        except Exception:  # noqa: BLE001 - 特殊文件回退 openpyxl，保证兼容
            pass
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # 依赖没装：给可执行的修复命令，别只报 No module
        raise RuntimeError(
            "缺少 Excel 解析依赖 openpyxl，xlsx/xlsm 文件无法读取。"
            "修复：\"%s\" -m pip install -r requirements.txt" % sys.executable
        ) from exc

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        out = []
        for ws in wb.worksheets:
            # 有些系统导出的 xlsx 把 <dimension> 写成 A1，openpyxl read_only 会
            # 据此只返回表头一行；reset_dimensions 后才会按实际 XML 流式返回。
            try:
                ws.reset_dimensions()
            except AttributeError:
                pass
            rows = []
            for row in ws.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) > 200000:
                    break
            out.append((ws.title, rows))
        return out
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _read_csv(path):
    raw = None
    for enc in ("utf-8-sig", "gbk", "utf-8", "latin-1"):
        try:
            with open(path, "r", encoding=enc, newline="") as fh:
                raw = fh.read()
            break
        except UnicodeDecodeError:
            continue
    if raw is None:
        raise ValueError("无法识别文件编码")
    delimiter = ","
    sample = raw[:4096]
    for candidate in (",", "\t", ";", "|"):
        if sample.count(candidate) > sample.count(delimiter):
            delimiter = candidate
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    return [("csv", [row for row in reader])]


def read_any(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xlsx", ".xlsm"):
        return _read_xlsx(path)
    if ext == ".csv":
        return _read_csv(path)
    raise ValueError("不支持的文件类型：%s" % ext)


def find_header(rows, wanted_groups):
    """在前 15 行里找表头行，返回 (行号, {字段: 列号}, 命中数)。"""
    best = (None, {}, 0)
    for r_idx, row in enumerate(rows[:15]):
        mapping = {}
        for field, aliases in wanted_groups.items():
            alias_norm = {norm_header(a) for a in aliases}
            for c_idx, cell in enumerate(row):
                if norm_header(cell) in alias_norm:
                    mapping[field] = c_idx
                    break
        if len(mapping) > best[2]:
            best = (r_idx, mapping, len(mapping))
    return best


def detect_kind(rows):
    """返回 ('ship'|'tms'|'dealer'|'inbound'|None, header_row, mapping, hits)。"""
    candidates = []
    for kind, spec, must in (
        ("ship", SHIP_HEADERS, ("order_date", "wave_no", "group_no")),
        ("inbound", INBOUND_HEADERS, ("recv_no", "part_code")),
        ("tms", TMS_HEADERS, ("wave_no", "status")),
        ("dealer", DEALER_HEADERS, ("full_name",)),
        ("battery_dealer", BATTERY_DEALER_HEADERS, ("dealer",)),
    ):
        hdr, mapping, hits = find_header(rows, spec)
        if kind == "battery_dealer" and hdr is not None and "dealer" in mapping and "zone" not in mapping:
            # 「动力电池」sheet 第二列没有表头，固定为库区
            mapping["zone"] = 1
        wanted = sum(1 for f in must if f in mapping)
        candidates.append((wanted, hits, kind, hdr, mapping))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    wanted, hits, kind, hdr, mapping = candidates[0]
    if wanted >= 1 and hits >= 2:
        return kind, hdr, mapping, hits
    return None, None, {}, 0


# ---------------------------------------------------------------- 解析
def row_get(row, mapping, field):
    idx = mapping.get(field)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def is_repeated_header(row, header_row, mapping, need=3):
    """导出文件中间可能夹着重复的表头行（分页/分表），不能当成数据。"""
    hits = 0
    for idx in mapping.values():
        if idx is None or idx >= len(row) or idx >= len(header_row):
            continue
        left = norm_header(row[idx])
        if left and left == norm_header(header_row[idx]):
            hits += 1
            if hits >= need:
                return True
    return False


def parse_ship(rows, header_idx, mapping):
    parsed = []
    header_row = rows[header_idx] if 0 <= header_idx < len(rows) else []
    for offset, row in enumerate(rows[header_idx + 1 :]):
        if is_repeated_header(row, header_row, mapping):
            continue
        wave_no = text(row_get(row, mapping, "wave_no"))
        group_no = text(row_get(row, mapping, "group_no")) or ""
        if not wave_no and not group_no:
            # 待组波行（波次号为空）也必须入库；只跳过完全空行
            probes = [
                text(row_get(row, mapping, "wms_no")),
                text(row_get(row, mapping, "part_code")),
                text(row_get(row, mapping, "order_date")),
                text(row_get(row, mapping, "amount")),
            ]
            if not any(probes):
                continue
        wms_no = text(row_get(row, mapping, "wms_no"))
        line_no = text(row_get(row, mapping, "line_no"))
        if not wms_no:
            wms_no = "AUTO-%s-%s-%s-%s" % (
                wave_no or "",
                group_no or "",
                text(row_get(row, mapping, "part_code")) or "",
                line_no or offset,
            )
        parsed.append(
            {
                "order_date": norm_date(row_get(row, mapping, "order_date")),
                "wave_no": wave_no,
                "wms_no": wms_no,
                "line_no": line_no or "",
                "group_no": group_no,
                "dealer_full": text(row_get(row, mapping, "dealer_full")),
                "zone": text(row_get(row, mapping, "zone")),
                "doc_type": text(row_get(row, mapping, "doc_type")),
                "freight_free": text(row_get(row, mapping, "freight_free")),
                "part_code": text(row_get(row, mapping, "part_code")),
                "part_name": text(row_get(row, mapping, "part_name")),
                "qty": num(row_get(row, mapping, "qty")),
                "amount": num(row_get(row, mapping, "amount")),
                "status": text(row_get(row, mapping, "status")),
                "wave_time": norm_dt(row_get(row, mapping, "wave_time")),
                "pick_time": norm_dt(row_get(row, mapping, "pick_time")),
                "check_time": norm_dt(row_get(row, mapping, "check_time")),
                "out_time": norm_dt(row_get(row, mapping, "out_time")),
                "pick_qty": num(row_get(row, mapping, "pick_qty")),
                "out_qty": num(row_get(row, mapping, "out_qty")),
                "mode": text(row_get(row, mapping, "mode")),
                "warehouse": text(row_get(row, mapping, "warehouse")),
                "pick_person": text(row_get(row, mapping, "pick_person")),
                "check_person": text(row_get(row, mapping, "check_person")),
                "wave_person": text(row_get(row, mapping, "wave_person")),
                "erp_required": text(row_get(row, mapping, "erp_required")),
                "erp_status": text(row_get(row, mapping, "erp_status")),
                "erp_message": text(row_get(row, mapping, "erp_message")),
                "erp_time": norm_dt(row_get(row, mapping, "erp_time")),
            }
        )
    return parsed


# ---------------------------------------------------------------- 写入
def _inbound_line_key(item):
    raw = "|".join(
        [
            str(item.get("recv_no") or ""),
            str(item.get("batch_no") or ""),
            str(item.get("part_code") or ""),
            str(item.get("lpn") or ""),
            str(item.get("erp_wh") or ""),
            str(item.get("recv_time") or ""),
            "%.4f" % float(item.get("qty_recv") or 0.0),
        ]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def parse_inbound(rows, header_idx, mapping):
    """解析「收货上架跟踪」：一行同时带收货与上架两段作业。

    行数口径按报表行数照算（虚拟库按 erp仓库名称 拆成多行也照算），
    但 line_key 保证重复下载同一行只更新、不重复计数。
    """
    parsed = []
    header_row = rows[header_idx] if 0 <= header_idx < len(rows) else []
    for row in rows[header_idx + 1 :]:
        if is_repeated_header(row, header_row, mapping):
            continue
        recv_no = text(row_get(row, mapping, "recv_no"))
        part_code = text(row_get(row, mapping, "part_code"))
        if not recv_no and not part_code:
            continue
        recv_time = norm_dt(row_get(row, mapping, "recv_time")) or norm_date(
            row_get(row, mapping, "recv_day")
        )
        put_time = norm_dt(row_get(row, mapping, "put_time")) or norm_date(
            row_get(row, mapping, "put_day")
        )
        item = {
            "recv_no": recv_no,
            "batch_no": text(row_get(row, mapping, "batch_no")),
            "part_code": part_code,
            "part_name": text(row_get(row, mapping, "part_name")),
            "lpn": text(row_get(row, mapping, "lpn")),
            "erp_wh": text(row_get(row, mapping, "erp_wh")),
            "order_type": text(row_get(row, mapping, "order_type")),
            "qty_recv": num(row_get(row, mapping, "qty_recv")),
            "qty_put": num(row_get(row, mapping, "qty_put")),
            "recv_person": text(row_get(row, mapping, "recv_person")),
            "recv_time": recv_time,
            "recv_date": (recv_time or "")[:10] or None,
            "put_person": text(row_get(row, mapping, "put_person")),
            "put_time": put_time,
            "put_date": (put_time or "")[:10] or None,
            "put_location": text(row_get(row, mapping, "put_location")),
            "pms_no": text(row_get(row, mapping, "pms_no")),
            "erp_status": text(row_get(row, mapping, "erp_status")),
        }
        item["line_key"] = _inbound_line_key(item)
        parsed.append(item)
    return parsed


SHIP_UPSERT = """
INSERT INTO ship_lines(
  order_date, wave_no, wms_no, line_no, group_no, dealer_full, zone, doc_type,
  freight_free, part_code, part_name, qty, amount, status,
  wave_time, pick_time, check_time, out_time, pick_qty, out_qty, mode, warehouse,
  pick_person, check_person, wave_person,
  erp_required, erp_status, erp_message, erp_time,
  src_file_id, updated_at, warehouse_code, source, authority, fact_key, biz_date)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(warehouse_code, fact_key) DO UPDATE SET
  order_date=excluded.order_date, wave_no=excluded.wave_no, group_no=excluded.group_no,
  dealer_full=excluded.dealer_full, zone=excluded.zone, doc_type=excluded.doc_type,
  freight_free=excluded.freight_free, part_code=excluded.part_code, part_name=excluded.part_name,
  qty=excluded.qty, amount=excluded.amount, status=excluded.status,
  wave_time=excluded.wave_time, pick_time=excluded.pick_time, check_time=excluded.check_time,
  out_time=excluded.out_time, pick_qty=excluded.pick_qty, out_qty=excluded.out_qty,
  mode=excluded.mode, warehouse=excluded.warehouse,
  pick_person=excluded.pick_person, check_person=excluded.check_person,
  wave_person=excluded.wave_person,
  erp_required=excluded.erp_required, erp_status=excluded.erp_status,
  erp_message=excluded.erp_message, erp_time=excluded.erp_time,
  src_file_id=excluded.src_file_id, updated_at=excluded.updated_at,
  source=excluded.source, authority=excluded.authority, biz_date=excluded.biz_date
"""

# 变更检测：只关心会影响台账/进度/人效/ERP 的字段
SHIP_FP_FIELDS = (
    "order_date", "wave_no", "group_no", "dealer_full", "zone", "doc_type", "freight_free",
    "qty", "amount", "status", "wave_time", "pick_time", "check_time", "out_time",
    "pick_person", "check_person", "wave_person",
    "erp_required", "erp_status", "erp_message", "erp_time", "mode", "warehouse",
)


def _fp(values):
    out = []
    for value in values:
        if isinstance(value, float):
            out.append(round(value, 4))
        elif value is None:
            out.append("")
        else:
            out.append(str(value))
    return tuple(out)


def _row_key(row):
    # 发运行身份：WMS 单号 + 行号。订单组号是这一行的属性，不是身份的一部分；
    # 重导后组号变化时覆盖原行，避免“空组 + 正式组”重复。
    return (
        str(row["wms_no"] or ""),
        str(row["line_no"] or ""),
    )


def _date_part(value):
    text = str(value or "")
    return text[:10] if len(text) >= 10 and text[4:5] == "-" else None


def _existing_ship_map(conn, rows):
    wms_nos = sorted({r["wms_no"] for r in rows if r["wms_no"]})
    existing = {}
    columns = ", ".join(SHIP_FP_FIELDS)
    for start in range(0, len(wms_nos), 400):
        part = wms_nos[start : start + 400]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
            "SELECT wms_no, line_no, group_no, authority, %s FROM ship_lines "
            "WHERE warehouse_code='WMWHSE1' AND wms_no IN (%s)"
            % (columns, marks),
            part,
        ):
            existing[_row_key(row)] = (
                _fp([row[c] for c in SHIP_FP_FIELDS]),
                row["authority"],
            )
    return existing


def _upsert_ship(conn, rows, file_id):
    now = db.now_str()
    existing = _existing_ship_map(conn, rows)
    changes = {"added": 0, "changed": 0, "waves": set(), "pick_dates": set(), "check_dates": set()}
    payload = []
    for r in rows:
        key = _row_key(r)
        fingerprint = _fp([r[c] for c in SHIP_FP_FIELDS])
        current_existing = existing.get(key)
        authority = current_existing[1] if current_existing else None
        if authority == "dm":
            # 已被 DM 接管的行只能由 DM 更新，旧下载文件不得再覆盖。
            continue
        previous = current_existing[0] if current_existing else None
        is_new = previous is None
        is_changed = previous is not None and previous != fingerprint
        if is_new or is_changed:
            changes["added" if is_new else "changed"] += 1
            if r["wave_no"]:
                changes["waves"].add(r["wave_no"])
            for field, bucket in (("pick_time", "pick_dates"), ("check_time", "check_dates")):
                day = _date_part(r[field])
                if day:
                    changes[bucket].add(day)
        fact_key = None
        if r.get("wms_no") and r.get("line_no"):
            fact_key = dm_ledger.legacy_ship_fact_key(r["wms_no"], r["line_no"])
        payload.append(
            (
                r["order_date"], r["wave_no"], r["wms_no"], r["line_no"], r["group_no"],
                r["dealer_full"], r["zone"], r["doc_type"], r["freight_free"],
                r["part_code"], r["part_name"], r["qty"], r["amount"], r["status"],
                r["wave_time"], r["pick_time"], r["check_time"], r["out_time"],
                r["pick_qty"], r["out_qty"], r["mode"], r["warehouse"],
                r["pick_person"], r["check_person"], r["wave_person"],
                r["erp_required"], r["erp_status"], r["erp_message"], r["erp_time"],
                file_id, now, "WMWHSE1", "wms_file", "legacy", fact_key,
                _date_part(r.get("order_date")),
            )
        )
    conn.executemany(SHIP_UPSERT, payload)
    return changes


INBOUND_UPSERT = """
INSERT INTO inbound_lines(
  src_file_id, recv_no, batch_no, part_code, part_name, lpn, erp_wh, order_type,
  qty_recv, qty_put, recv_person, recv_time, recv_date,
  put_person, put_time, put_date, put_location, pms_no, erp_status, line_key, warehouse_code)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(warehouse_code, line_key) DO UPDATE SET
  src_file_id=excluded.src_file_id, recv_no=excluded.recv_no, batch_no=excluded.batch_no,
  part_code=excluded.part_code, part_name=excluded.part_name, lpn=excluded.lpn,
  erp_wh=excluded.erp_wh, order_type=excluded.order_type, qty_recv=excluded.qty_recv,
  qty_put=excluded.qty_put, recv_person=excluded.recv_person, recv_time=excluded.recv_time,
  recv_date=excluded.recv_date, put_person=excluded.put_person, put_time=excluded.put_time,
  put_date=excluded.put_date, put_location=excluded.put_location, pms_no=excluded.pms_no,
  erp_status=excluded.erp_status
"""


def _existing_inbound_map(conn, rows):
    keys = sorted({r["line_key"] for r in rows})
    existing = {}
    for start in range(0, len(keys), 400):
        part = keys[start : start + 400]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
            "SELECT line_key, recv_person, put_person, put_time, put_location, qty_put, erp_status, authority "
            "FROM inbound_lines WHERE warehouse_code='WMWHSE1' AND line_key IN (%s)" % marks,
            part,
        ):
            existing[row["line_key"]] = (
                row["recv_person"],
                row["put_person"],
                row["put_time"],
                row["put_location"],
                round(float(row["qty_put"] or 0.0), 4),
                row["erp_status"],
                row["authority"],
            )
    return existing


def _upsert_inbound(conn, rows, file_id):
    """按 line_key UPSERT；同一行后续下载补上上架信息时覆盖原行（不新增行）。"""
    existing = _existing_inbound_map(conn, rows)
    changes = {"added": 0, "changed": 0, "dates": set()}
    payload = []
    for r in rows:
        current = (
            r["recv_person"],
            r["put_person"],
            r["put_time"],
            r["put_location"],
            round(float(r["qty_put"] or 0.0), 4),
            r["erp_status"],
        )
        previous_full = existing.get(r["line_key"])
        if previous_full is not None and previous_full[6] == "dm":
            continue
        previous = previous_full[:6] if previous_full is not None else None
        if previous is None:
            changes["added"] += 1
        elif previous != current:
            changes["changed"] += 1
        else:
            continue
        for field in ("recv_date", "put_date"):
            if r.get(field):
                changes["dates"].add(r[field])
        payload.append(
            (
                file_id, r["recv_no"], r["batch_no"], r["part_code"], r["part_name"],
                r["lpn"], r["erp_wh"], r["order_type"], r["qty_recv"], r["qty_put"],
                r["recv_person"], r["recv_time"], r["recv_date"],
                r["put_person"], r["put_time"], r["put_date"], r["put_location"],
                r["pms_no"], r["erp_status"], r["line_key"], "WMWHSE1",
            )
        )
    if payload:
        conn.executemany(INBOUND_UPSERT, payload)
    return changes


# ---------------------------------------------------------------- 扫描
def resolve_dirs(config):
    dirs = []
    base = BASE_DIR

    def add(p):
        if not p:
            return
        full = p if os.path.isabs(p) else os.path.join(base, p)
        if os.path.isdir(full) and full not in dirs:
            dirs.append(full)

    for p in config.get("source_dirs", []):
        add(p)
    # 主目录不可达时用 UNC 回退
    if not any(os.path.isdir(p) for p in config.get("source_dirs", []) or []):
        for p in config.get("source_dir_fallbacks", []) or []:
            add(p)
    for p in config.get("sample_dirs", []) or []:
        add(p)
    return dirs


def iter_files(dirs):
    files = []
    for root in dirs:
        try:
            for name in sorted(os.listdir(root)):
                if name.startswith("~$") or name.startswith("."):
                    continue
                path = os.path.join(root, name)
                if os.path.isfile(path) and os.path.splitext(name)[1].lower() in (
                    ".xlsx",
                    ".xlsm",
                    ".csv",
                ):
                    files.append(path)
        except OSError:
            continue
    return files


def scan(conn, config, force=False, verbose=True, wait=True):
    """扫描入口：串行化，避免后台线程与手动刷新同时导入。

    wait=False 时拿不到锁直接返回 {"busy": True}（后台线程用）；
    wait=True 时最多等 120 秒（手动「立即扫描」用）。
    """
    acquired = _SCAN_LOCK.acquire(blocking=wait, timeout=120 if wait else -1)
    if not acquired:
        return {
            "busy": True,
            "dirs": resolve_dirs(config),
            "scanned": 0,
            "imported": 0,
            "updated": 0,
            "skipped": 0,
            "skipped_tms": 0,
            "errors": [],
            "kinds": {},
        }
    try:
        return _scan_locked(conn, config, force=force, verbose=verbose)
    finally:
        _SCAN_LOCK.release()


PART_MASTER_NAME_HINTS = ("备件主数据", "主数据")


def is_part_master_name(name):
    """备件主数据不是业务报表，扫描时跳过（由数据源页的「导入备件主数据」处理）。"""
    base = str(name or "")
    return any(hint in base for hint in PART_MASTER_NAME_HINTS) and base.lower().endswith((".xlsx", ".xlsm"))


def legacy_wms_blocked(conn):
    """旧 WMS 旧文件写入口保护。

    旧下载文件只对应历史广州仓 WMWHSE1；一旦该仓在统一账本中已有 DM 权威行，
    旧下载机文件不得再写船运/收货账本（M4 试点切换后自动生效）。返回 True 时
    扫描器跳过旧 ship/inbound 文件，但经销商映射、主数据等非 WMS 文件仍照常处理。
    """
    row = conn.execute(
        "SELECT 1 FROM main.ship_lines WHERE warehouse_code='WMWHSE1' AND authority='dm' LIMIT 1"
    ).fetchone()
    if row:
        return True
    row = conn.execute(
        "SELECT 1 FROM main.inbound_lines WHERE warehouse_code='WMWHSE1' AND authority='dm' LIMIT 1"
    ).fetchone()
    return row is not None


def _scan_locked(conn, config, force=False, verbose=True):
    dirs = resolve_dirs(config)
    report = {
        "dirs": dirs,
        "reachable": [d for d in dirs if os.path.isdir(d)],
        "scanned": 0,
        "imported": 0,
        "updated": 0,
        "skipped": 0,
        "skipped_tms": 0,
        "errors": [],
        "kinds": {},
        "added_rows": 0,
        "changed_rows": 0,
        "affected_waves": [],
        "affected_pick_dates": [],
        "affected_check_dates": [],
        "archived_files": [],
        "archive_errors": [],
        "skipped_legacy": 0,
        "removed_stale_rows": 0,
        "files": [],
    }
    change_acc = {"added": 0, "changed": 0, "waves": set(), "pick_dates": set(), "check_dates": set()}

    # 每个业务日期保留最新完整文件中的行；旧版本中已不存在的行在扫描末尾清理
    ship_snapshots = {}
    if not dirs:
        report["errors"].append("没有可用的数据源目录")
        return report

    entries = []
    seen = set()
    for path in iter_files(dirs):
        try:
            stat = os.stat(path)
        except OSError:
            continue
        if is_part_master_name(os.path.basename(path)):
            report["skipped"] += 1
            continue
        # 同一份文件被拷到多个目录时只导入一次（按 名称+大小+修改时间 去重）
        key = (os.path.basename(path), stat.st_size, round(stat.st_mtime, 3))
        if key in seen:
            continue
        seen.add(key)
        entries.append((path, stat.st_size, stat.st_mtime))
    entries.sort(key=lambda item: item[2])  # 旧文件先写，新文件后写覆盖

    for path, size, mtime in entries:
        report["scanned"] += 1
        row = conn.execute("SELECT * FROM source_files WHERE path=?", (path,)).fetchone()
        unchanged = (
            row is not None
            and row["size"] == size
            and abs((row["mtime"] or 0) - mtime) < 0.001
            and row["status"] == "ok"
        )
        if unchanged and not force:
            report["skipped"] += 1
            continue
        try:
            sheets = read_any(path)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append("%s：读取失败 %s" % (os.path.basename(path), exc))
            _save_file_row(conn, path, size, mtime, None, 0, "error", "读取失败：%s" % exc, row)
            continue

        total = 0
        kinds = set()
        problems = []
        file_dates = set()
        ship_keys_by_date = {}
        tms_seen = False
        legacy_blocked_kinds = set()
        for sheet_name, rows in sheets:
            if not rows:
                continue
            kind, header_idx, mapping, hits = detect_kind(rows)
            if not kind:
                continue
            if kind in ("dealer", "battery_dealer"):
                # 经销商/动力电池等本地文件已停扫（2026-12-26），不再写入映射表或文件台账。
                continue
            if kind in ("ship", "inbound") and legacy_wms_blocked(conn):
                legacy_blocked_kinds.add(kind)
                continue
            try:
                if kind == "ship":
                    parsed = parse_ship(rows, header_idx, mapping)
                    changes = _upsert_ship(conn, parsed, 0)
                    change_acc["added"] += changes["added"]
                    change_acc["changed"] += changes["changed"]
                    change_acc["waves"] |= changes["waves"]
                    change_acc["pick_dates"] |= changes["pick_dates"]
                    change_acc["check_dates"] |= changes["check_dates"]
                    for item in parsed:
                        if item.get("order_date"):
                            file_dates.add(item["order_date"])
                            ship_keys_by_date.setdefault(item["order_date"], set()).add(_row_key(item))
                elif kind == "tms":
                    # 运输单状态表已停止导入；历史 tms_status 数据继续保留。
                    tms_seen = True
                    continue
                elif kind == "inbound":
                    parsed = parse_inbound(rows, header_idx, mapping)
                    changes = _upsert_inbound(conn, parsed, 0)
                    change_acc["added"] += changes["added"]
                    change_acc["changed"] += changes["changed"]
                    file_dates |= changes["dates"]
                else:
                    continue
                total += len(parsed)
                kinds.add(kind)
            except Exception as exc:  # noqa: BLE001
                problems.append("%s 解析失败：%s" % (sheet_name, exc))

        if not kinds:
            if legacy_blocked_kinds:
                report["skipped_legacy"] += 1
                report["files"].append({
                    "name": os.path.basename(path),
                    "kind": "+".join(sorted(legacy_blocked_kinds)),
                    "rows": 0,
                    "biz_dates": [],
                    "status": "blocked",
                })
                if verbose:
                    print("  已拒绝 %-38s 旧 WMS 文件（WMWHSE1 已切换为 DM）" % os.path.basename(path))
                continue
            if tms_seen:
                report["skipped_tms"] += 1
                if verbose:
                    print("  已跳过 %-40s 运输单状态表（停止导入）" % os.path.basename(path))
                continue
            # 未识别文件 / 经销商、电池等非 WMS 文件：静默跳过，不再记错误或写文件台账。
            report["skipped"] += 1
            continue

        kind_str = "+".join(sorted(kinds))
        file_id = _save_file_row(
            conn, path, size, mtime, kind_str, total,
            "ok" if not problems else "partial",
            "；".join(problems) or None, row,
            ",".join(sorted(file_dates)),
        )
        for day, keys in ship_keys_by_date.items():
            previous = ship_snapshots.get(day)
            if previous is None or mtime >= previous[0]:
                ship_snapshots[day] = (mtime, keys)
        # 回填 src_file_id
        if "ship" in kinds:
            conn.execute(
                "UPDATE ship_lines SET src_file_id=? WHERE src_file_id=0", (file_id,)
            )
        if "inbound" in kinds:
            conn.execute(
                "UPDATE inbound_lines SET src_file_id=? WHERE src_file_id=0", (file_id,)
            )
        try:
            if "ship" in kinds and "出库流程节点时间跟踪" in os.path.basename(path):
                info = outbound_archive.save_from_sheets(
                    conn, path, sheets, biz_date=(max(file_dates) if file_dates else None)
                )
                if info.get("archived"):
                    report["archived_files"].append(info.get("name"))
                elif info.get("error"):
                    report["archive_errors"].append("%s：%s" % (os.path.basename(path), info["error"]))
        except Exception as exc:  # noqa: BLE001
            report["archive_errors"].append("%s：归档失败 %s" % (os.path.basename(path), exc))
        report["kinds"][kind_str] = report["kinds"].get(kind_str, 0) + total
        report["files"].append({
            "name": os.path.basename(path),
            "kind": kind_str,
            "rows": total,
            "biz_dates": sorted(file_dates),
            "status": "partial" if problems else "ok",
        })
        if row is None:
            report["imported"] += 1
        else:
            report["updated"] += 1
        if verbose:
            print("  已导入 %-40s %-10s %6d 行" % (os.path.basename(path), kind_str, total))

    for day, (mtime, wanted_keys) in ship_snapshots.items():
        rows = conn.execute(
            "SELECT id, wms_no, line_no FROM ship_lines WHERE order_date=?", (day,)
        ).fetchall()
        stale = [r["id"] for r in rows if _row_key(r) not in wanted_keys]
        for start in range(0, len(stale), 400):
            part = stale[start:start + 400]
            marks = ",".join("?" * len(part))
            conn.execute("DELETE FROM ship_lines WHERE id IN (%s)" % marks, part)
        report["removed_stale_rows"] += len(stale)

    report["added_rows"] = change_acc["added"]
    report["changed_rows"] = change_acc["changed"]
    report["affected_waves"] = sorted(change_acc["waves"])
    report["affected_pick_dates"] = sorted(change_acc["pick_dates"])
    report["affected_check_dates"] = sorted(change_acc["check_dates"])

    if report["imported"] or report["updated"] or force:
        db.bump_version(conn)
        try:
            from backend.domain import rules

            rules.rebuild_snapshots(conn)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append("快照重建失败：%s" % exc)
    return report


def _save_file_row(conn, path, size, mtime, kind, rows, status, error, existing, biz_dates=""):
    """幂等写入文件台账：并发扫描时也不会撞 UNIQUE(path)。"""
    now = db.now_str()
    conn.execute(
        "INSERT INTO source_files(path, name, size, mtime, kind, rows, status, error, imported_at, biz_dates) "
        "VALUES(?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(path) DO UPDATE SET name=excluded.name, size=excluded.size, mtime=excluded.mtime, "
        "kind=excluded.kind, rows=excluded.rows, status=excluded.status, error=excluded.error, "
        "imported_at=excluded.imported_at, biz_dates=excluded.biz_dates",
        (path, os.path.basename(path), size, mtime, kind, rows, status, error, now, biz_dates),
    )
    row = conn.execute("SELECT id FROM source_files WHERE path=?", (path,)).fetchone()
    return row["id"] if row else None


# ---------------------------------------------------------------- 经销商映射
def _import_dealer_rows(conn, rows, header_idx, mapping, warehouse_code="WMWHSE1"):
    """把经销商映射行写入 dealer_map，返回占位列表（长度=条数）。

    已存在的经销商只覆盖非空字段：空单元格保持原值（简称空时保留原简称，
    区域/线路空时保留原值），与 CSV 导入路径及 README 的口径一致。
    """
    now = db.now_str()
    warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
    count = 0
    for row in rows[header_idx + 1 :]:
        full = text(row_get(row, mapping, "full_name"))
        if not full:
            continue
        short = text(row_get(row, mapping, "short_name"))
        region = text(row_get(row, mapping, "region"))
        route = text(row_get(row, mapping, "route"))
        existing = conn.execute(
            "SELECT short_name, region, route FROM dealer_map WHERE warehouse_code=? AND full_name=?",
            (warehouse_code, full),
        ).fetchone()
        if existing:
            new_short = short or existing["short_name"] or full
            new_region = region or existing["region"]
            new_route = route or existing["route"]
            if (new_short, new_region, new_route) != (
                existing["short_name"],
                existing["region"],
                existing["route"],
            ):
                conn.execute(
                    "UPDATE dealer_map SET short_name=?, region=?, route=?, updated_at=? "
                    "WHERE warehouse_code=? AND full_name=?",
                    (new_short, new_region, new_route, now, warehouse_code, full),
                )
        else:
            conn.execute(
                "INSERT INTO dealer_map(warehouse_code, full_name, short_name, region, route, updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (warehouse_code, full, short or full, region or None, route or None, now),
            )
        count += 1
    db.refresh_dealer_lookup(conn)
    return [None] * count


def _import_battery_dealer_rows(conn, rows, header_idx, mapping, warehouse_code="WMWHSE1"):
    now = db.now_str()
    warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
    count = 0
    for row in rows[header_idx + 1:]:
        dealer = text(row_get(row, mapping, "dealer"))
        if not dealer:
            continue
        conn.execute(
            "INSERT INTO battery_dealer_map(warehouse_code, dealer_full, dealer_short, zone, doc_type, "
            "freight_free, region, carrier, dest_city, address, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(warehouse_code, dealer_full) DO UPDATE SET "
            "dealer_short=COALESCE(NULLIF(excluded.dealer_short,''), battery_dealer_map.dealer_short), "
            "zone=COALESCE(NULLIF(excluded.zone,''), battery_dealer_map.zone), "
            "doc_type=COALESCE(NULLIF(excluded.doc_type,''), battery_dealer_map.doc_type), "
            "freight_free=COALESCE(NULLIF(excluded.freight_free,''), battery_dealer_map.freight_free), "
            "region=COALESCE(NULLIF(excluded.region,''), battery_dealer_map.region), "
            "carrier=COALESCE(NULLIF(excluded.carrier,''), battery_dealer_map.carrier), "
            "dest_city=COALESCE(NULLIF(excluded.dest_city,''), battery_dealer_map.dest_city), "
            "address=COALESCE(NULLIF(excluded.address,''), battery_dealer_map.address), "
            "updated_at=excluded.updated_at",
            (
                warehouse_code,
                dealer,
                text(row_get(row, mapping, "dealer_short")),
                text(row_get(row, mapping, "zone")),
                text(row_get(row, mapping, "doc_type")),
                text(row_get(row, mapping, "freight_free")),
                text(row_get(row, mapping, "region")),
                text(row_get(row, mapping, "carrier")),
                text(row_get(row, mapping, "dest_city")),
                text(row_get(row, mapping, "address")),
                now,
            ),
        )
        count += 1
    return [None] * count


def import_dealer_workbook(conn, path, warehouse_code="WMWHSE1"):
    """导入 dealers.xlsx：普通经销商 + 动力电池地址映射。"""
    sheets = read_any(path)
    base = battery = 0
    for _name, rows in sheets:
        hdr, mapping, hits = find_header(rows, DEALER_HEADERS)
        if hdr is not None and "full_name" in mapping:
            base += len(_import_dealer_rows(conn, rows, hdr, mapping, warehouse_code=warehouse_code))
            continue
        bhdr, bmapping, bhits = find_header(rows, BATTERY_DEALER_HEADERS)
        if bhdr is not None and "dealer" in bmapping:
            if "zone" not in bmapping:
                bmapping["zone"] = 1
            battery += len(_import_battery_dealer_rows(
                conn, rows, bhdr, bmapping, warehouse_code=warehouse_code
            ))
    db.bump_version(conn)
    return {"base": base, "battery": battery, "total": base + battery}


def import_dealers(conn, path, warehouse_code="WMWHSE1"):
    result = import_dealer_workbook(conn, path, warehouse_code=warehouse_code)
    return result["base"]


# ---------------------------------------------------------------- 备件主数据（调拨价）
PART_UPSERT = (
    "INSERT INTO part_master(sku, part_name, price, updated_at) VALUES(?,?,?,?) "
    "ON CONFLICT(sku) DO UPDATE SET part_name=excluded.part_name, "
    "price=excluded.price, updated_at=excluded.updated_at"
)


def _part_header_mapping(row):
    """从一行表头里解析 {字段: 列号}，至少要有 sku + price。"""
    cells = [norm_header(cell) for cell in row]
    mapping = {}
    for field, aliases in PART_HEADERS.items():
        for alias in aliases:
            key = norm_header(alias)
            if key and key in cells:
                mapping[field] = cells.index(key)
                break
    return mapping


def find_part_master_file(dirs):
    """在源目录里找最新的「备件主数据*.xlsx」（按修改时间）。"""
    best = None
    for directory in dirs or []:
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith((".xlsx", ".xlsm")):
                continue
            if "备件主数据" not in name and "主数据" not in name:
                continue
            path = os.path.join(directory, name)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, path)
    return best[1] if best else None


def iter_part_master(path):
    """流式产出 {"sku","part_name","price"}（只保留当前行）。

    主数据文件 60MB / 6 个 sheet / 约 28 万 SKU，且 <dimension> 声明错误，
    整表 materialize 会吃掉几个 GB 内存，必须逐行读。优先 python-calamine
    （逐 sheet 转 Python 行后立即产出，内存峰值远低于 openpyxl）。
    """
    def _emit_sheet(row_iter):
        mapping = None
        scanned = 0
        for row in row_iter:
            if mapping is None:
                scanned += 1
                if scanned > 15:
                    break
                mapping = _part_header_mapping(row)
                if "sku" not in mapping or "price" not in mapping:
                    mapping = None
                continue
            values = list(row)
            sku = text(values[mapping["sku"]]) if mapping["sku"] < len(values) else None
            if not sku:
                continue
            price = num(values[mapping["price"]]) if mapping["price"] < len(values) else None
            name = (
                text(values[mapping["part_name"]])
                if "part_name" in mapping and mapping["part_name"] < len(values)
                else None
            )
            yield {"sku": sku, "part_name": name, "price": price}

    wb_cal = _calamine_workbook(path)
    if wb_cal is not None:
        try:
            for sheet_name in wb_cal.sheet_names:
                rows = _calamine_sheet_rows(wb_cal.get_sheet_by_name(sheet_name))
                yield from _emit_sheet(rows)
            return
        except Exception:  # noqa: BLE001 - 回退 openpyxl
            pass
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError(
            "缺少 Excel 解析依赖 openpyxl，xlsx 文件无法读取。"
            "修复：\"%s\" -m pip install -r requirements.txt" % sys.executable
        ) from exc

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            try:
                ws.reset_dimensions()
            except AttributeError:
                pass
            yield from _emit_sheet(ws.iter_rows(values_only=True))
    finally:
        try:
            wb.close()
        except Exception:
            pass


def import_part_master(conn, path, progress=None):
    """导入备件主数据（upsert by sku）。progress(dict) 用于前端轮询进度。

    两处防「database is locked」：
    - 与后台扫描串行化（共用 _SCAN_LOCK），避免同进程两个长写入互抢写锁；
    - 每 2000 行一个显式事务，撞上锁由 db.retry_locked 退避重试。
    """
    now = db.now_str()
    imported = 0
    skipped = 0
    buffer = []

    def flush():
        if not buffer:
            return
        batch = list(buffer)

        def _write():
            with db.transaction(conn):
                conn.executemany(PART_UPSERT, batch)

        db.retry_locked(_write, label="备件导入")
        buffer.clear()

    acquired = _SCAN_LOCK.acquire(timeout=300)
    if not acquired:
        raise db.DatabaseBusy("备件导入等待后台扫描结束超过 300 秒，请稍后重试")
    try:
        for item in iter_part_master(path):
            price = item.get("price")
            if price is None or price < 0:
                skipped += 1
                continue
            buffer.append((item["sku"], item.get("part_name"), float(price), now))
            imported += 1
            if len(buffer) >= 2000:
                flush()
                if progress:
                    progress({"imported": imported, "skipped": skipped})
        flush()
        if progress:
            progress({"imported": imported, "skipped": skipped})
        total = conn.execute("SELECT COUNT(*) AS n FROM part_master").fetchone()["n"]
        return {"imported": imported, "skipped": skipped, "total_skus": int(total or 0)}
    finally:
        _SCAN_LOCK.release()


# ---------------------------------------------------------------- CLI
def _print_report(report):
    print("数据源目录：")
    for d in report.get("dirs") or []:
        print("  %s %s" % ("OK " if os.path.isdir(d) else "不可达", d))
    print(
        "扫描 %d 个文件：新导入 %d，更新 %d，未变 %d"
        % (
            report.get("scanned", 0),
            report.get("imported", 0),
            report.get("updated", 0),
            report.get("skipped", 0),
        )
    )
    for kind, rows in (report.get("kinds") or {}).items():
        print("  类型 %-10s %d 行" % (kind, rows))
    for err in report.get("errors") or []:
        print("  ! %s" % err)


def check(conn):
    from backend.domain import rules

    dates = [
        r["biz_date"]
        for r in conn.execute(
            "SELECT DISTINCT biz_date FROM wave_registry WHERE deleted_at IS NULL ORDER BY biz_date"
        )
    ]
    all_dates = [
        r["order_date"]
        for r in conn.execute(
            "SELECT DISTINCT order_date FROM ship_lines WHERE order_date IS NOT NULL ORDER BY order_date"
        )
    ]
    print("发运表日期：", ", ".join(all_dates[-8:]) or "（空）")
    print("已登记业务日：", ", ".join(dates[-8:]) or "（空）")
    target = dates[-1] if dates else (all_dates[-1] if all_dates else db.today_str())
    data = rules.dashboard_bundle(conn, target, None)
    kpi = data["kpi"]
    print("\n业务日 %s 复算结果：" % target)
    print("  登记波次      %d" % kpi["waves"])
    print("  订单组        %d" % kpi["groups"])
    print("  行数          %d" % kpi["lines"])
    print("  金额(万元)    %.2f" % ((kpi.get("amount") or 0) / 10000.0))
    print("  已拣行数      %d" % kpi["picked"])
    print("  已复核行数    %d" % kpi["checked"])
    print("  已出库行数    %d" % kpi["out"])
    print("  出库完成率    %.1f%%" % (kpi["out_rate"] * 100))
    print("  发货完成组    %d (%.1f%%)" % (kpi["ship_groups"], kpi["ship_rate"] * 100))
    print("  状态分布：")
    for item in data["status"]:
        print("    %-8s %d" % (item["label"], item["value"]))


def register_waves(conn, path, biz_date, user_id=None, warehouse_code="WMWHSE1"):
    with open(path, "r", encoding="utf-8-sig") as fh:
        raw = fh.read()
    waves = [w for w in re.split(r"[\s,，;；]+", raw) if w]
    added = 0
    warehouse_code = str(warehouse_code or "").strip() or "WMWHSE1"
    for wave in waves:
        cur = conn.execute(
            "INSERT INTO wave_registry(biz_date, wave_no, warehouse_code, created_by, created_at, "
            "updated_by, updated_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(biz_date, warehouse_code, wave_no) DO UPDATE SET deleted_at=NULL, "
            "updated_at=excluded.updated_at",
            (biz_date, wave, warehouse_code, user_id, db.now_str(), user_id, db.now_str()),
        )
        added += 1 if cur.rowcount else 0
    db.bump_version(conn)
    from backend.domain import rules

    rules.rebuild_snapshots(conn)
    return added


def main(argv):
    from backend import config_loader

    config = config_loader.load()
    conn = db.init_db()
    if "--scan" in argv or len(argv) == 1:
        report = scan(conn, config)
        _print_report(report)
    if "--check" in argv:
        check(conn)
    if "--import-dealers" in argv:
        path = argv[argv.index("--import-dealers") + 1]
        print("导入经销商映射：%d 条" % import_dealers(conn, path))
    if "--register-waves" in argv:
        path = argv[argv.index("--register-waves") + 1]
        biz_date = db.today_str()
        if "--date" in argv:
            biz_date = argv[argv.index("--date") + 1]
        print("登记波次 %s：%d 条" % (biz_date, register_waves(conn, path, biz_date)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
