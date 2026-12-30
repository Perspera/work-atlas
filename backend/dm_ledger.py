# -*- coding: utf-8 -*-
"""统一账本的终态判定、事实键、DM 行映射与逐行接管（M2）。

口径来源（M0 已由业务确认）：
- 发运作业完成：状态仅 `已全部发运` / `关闭`；
- 发运 ERP：`是否需要回传erp=是` 时必须 `回传erp状态=回传ERP成功`；
  `否` 视为无需回传、ERP 条件满足；NULL/空 视为旧数据缺失、不算完成；
- 收货上架完成：`上架量 >= 收货量` 且 `上架时间` 非空；
  长安备件直发库、南宁托管库属无需上架（但 ERP 仍需 `全部成功`）；
- 收货 ERP：仅 `全部成功` 算完成，`部分回传` / NULL 都不算。

旧行只标记、不物理删除；旧已完成行冻结（DM 即使同键也不更新业务字段）。
"""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

from backend.core import db

SHIP_TABLE = "ship_lines"
INBOUND_TABLE = "inbound_lines"
QUERY_SHIP = "ship_tracking"
QUERY_INBOUND = "receipt_putaway"
_TABLES = {QUERY_SHIP: SHIP_TABLE, QUERY_INBOUND: INBOUND_TABLE}

SHIP_OP_DONE = ("已全部发运", "关闭")
SHIP_ERP_REQUIRED_YES = "是"
SHIP_ERP_REQUIRED_NO = "否"
SHIP_ERP_OK = "回传ERP成功"
INBOUND_ERP_OK = "全部成功"
# 按业务确认：直发库、托管库属无需上架；ERP 回传完成条件仍按 Q5。
INBOUND_EXEMPT_WAREHOUSES = ("长安备件直发库", "南宁托管库")

# 规范列名（manifest columns）→ 旧账本 SQLite 列名。
SHIP_FIELD_MAP = {
    "订单日期": "order_date",
    "外部单号": "external_no",
    "外部单号2": "external_no2",
    "外部行号": "external_line_no",
    "客户编码": "customer_code",
    "是否免运费": "freight_free",
    "客户类型": "customer_type",
    "wms单号": "wms_no",
    "订单组号": "group_no",
    "区": "zone",
    "wms单行号": "line_no",
    "交货地": "dealer_full",
    "状态": "status",
    "订单生成日期": "order_created_date",
    "备件编码": "part_code",
    "备件名称": "part_name",
    "订单类型": "doc_type",
    "订单数量": "qty",
    "波次号": "wave_no",
    "波次号生成时间": "wave_time",
    "拣货时间": "pick_time",
    "拣货数量": "pick_qty",
    "拣货人": "pick_person",
    "复核时间": "check_time",
    "复核人": "check_person",
    "出库时间": "out_time",
    "出库数量": "out_qty",
    "是否bo": "is_bo",
    "发运方式": "mode",
    "金额": "amount",
    "出库仓库编码": "out_warehouse_code",
    "出库仓库名称": "warehouse",
    "是否需要回传erp": "erp_required",
    "是否托管库例外": "custody_exempt",
    "组波人": "wave_person",
    "是否调整": "is_adjust",
    "回传erp状态": "erp_status",
    "回传erp信息": "erp_message",
    "回传erp时间": "erp_time",
}

INBOUND_FIELD_MAP = {
    "备件编码": "part_code",
    "备件名称": "part_name",
    "收货单号": "recv_no",
    "erp仓库名称": "erp_wh",
    "订单类型": "order_type",
    "批次号": "batch_no",
    "收货人": "recv_person",
    "lpn": "lpn",
    "收货量": "qty_recv",
    "收货日期按天": "recv_date",
    "收货日期按月": "recv_month",
    "收货日期": "recv_time",
    "上架量": "qty_put",
    "上架时间": "put_time",
    "上架日期": "put_date",
    "上架库位": "put_location",
    "上架人": "put_person",
    "推荐库位": "suggest_loc",
    "pms单号": "pms_no",
    "发出单位": "supplier",
    "erp回传状态": "erp_status",
    "erp响应信息": "erp_resp",
    "回传erp时间": "erp_dt",
    "发运单号": "ship_no",
    "发票号": "invoice_no",
    "外部单号": "ext_no",
    "库区编码": "zone_code",
    "库区": "zone_name",
}

SHIP_NUMERIC = {"订单数量": "qty", "拣货数量": "pick_qty", "出库数量": "out_qty", "金额": "amount"}
SHIP_DATETIME = {
    "波次号生成时间": "wave_time", "拣货时间": "pick_time", "复核时间": "check_time",
    "出库时间": "out_time", "回传erp时间": "erp_time",
}
SHIP_DATE = {"订单日期": "order_date", "订单生成日期": "order_created_date"}
INBOUND_NUMERIC = {"收货量": "qty_recv", "上架量": "qty_put"}
INBOUND_DATETIME = {"收货日期": "recv_time", "上架时间": "put_time", "回传erp时间": "erp_dt"}
INBOUND_DATE = {"收货日期按天": "recv_date", "上架日期": "put_date"}


class LedgerError(ValueError):
    pass


# ---------------------------------------------------------------- 基础转换
def _text(value):
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _raw_text(value):
    """保留展示原值，用于 LPN 等业务明确要求不改展示的列。"""
    if value is None:
        return None
    return str(value)


def _num(value, default=0.0):
    """旧账本数值口径：空/不可解析→0.0，成功→float。"""
    if value is None or value == "":
        return default
    try:
        s = str(value).strip().replace(",", "").replace("，", "")
        if s.endswith("%"):
            return float(s[:-1]) / 100.0
        return float(s)
    except (TypeError, ValueError):
        return default


def _dec(value):
    """严格十进制（终态比较用）；空→0，非法→None。"""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return Decimal(0)
    try:
        return Decimal(str(value).strip().replace(",", "").replace("，", ""))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _norm_dt(value, date_only=False):
    """与旧 ingest.norm_dt/norm_date 保持同一展示格式。"""
    if value is None or value == "":
        return None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    m = re.match(
        r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?",
        s,
    )
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if date_only:
            return "%04d-%02d-%02d" % (y, mo, d)
        hh = int(m.group(4) or 0)
        mm = int(m.group(5) or 0)
        ss = int(m.group(6) or 0)
        return "%04d-%02d-%02d %02d:%02d:%02d" % (y, mo, d, hh, mm, ss)
    if date_only and len(s) >= 10:
        return s[:10]
    return s


def _key_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _hex_text(value):
    return str(value or "").encode("utf-8").hex().upper()


def _same_value(stored, incoming):
    """账本现值与本次 DM 值是否等价（数值 int/float 视为相等）。"""
    if stored is None and incoming is None:
        return True
    if isinstance(stored, bool) or isinstance(incoming, bool):
        return stored == incoming
    if isinstance(stored, (int, float)) and isinstance(incoming, (int, float)):
        return float(stored) == float(incoming)
    return stored == incoming


def _changed_columns(columns, data, existing):
    """返回与现值不同、需要写回的列；空列表表示整行无需更新。

    增量每 5 分钟重放整个滚动窗口，其中绝大多数非终态行没有任何字段变化；
    旧实现每轮把约 5,000 行整行重写（45 列、7 个索引），写事务长达 20–40 秒。
    跳过未变化行后，写锁只覆盖真正有变化的行。
    """
    return [c for c in columns if not _same_value(existing.get(c), data.get(c))]


# ---------------------------------------------------------------- 终态判定
def is_ship_terminal(row):
    """发运：作业完成且 ERP 条件满足（或明确无需回传）。"""
    status = _text(row.get("status"))
    required = _text(row.get("erp_required"))
    erp_status = _text(row.get("erp_status"))
    if status not in SHIP_OP_DONE:
        return False
    if required == SHIP_ERP_REQUIRED_NO:
        return True
    if required == SHIP_ERP_REQUIRED_YES:
        return erp_status == SHIP_ERP_OK
    return False


def is_inbound_terminal(row):
    """收货上架：ERP 全部成功，且（上架达标+有时间 或 直发/托管豁免）。"""
    erp_status = _text(row.get("erp_status"))
    if erp_status != INBOUND_ERP_OK:
        return False
    erp_wh = _text(row.get("erp_wh"))
    if erp_wh in INBOUND_EXEMPT_WAREHOUSES:
        return True
    if not _text(row.get("put_time")):
        return False
    recv = _dec(row.get("qty_recv"))
    put = _dec(row.get("qty_put"))
    if recv is None or put is None:
        return False
    return put >= recv


def is_terminal_row(query_code, row):
    if query_code == QUERY_SHIP:
        return is_ship_terminal(row)
    if query_code == QUERY_INBOUND:
        return is_inbound_terminal(row)
    raise LedgerError("未知查询：%s" % query_code)


# ---------------------------------------------------------------- 事实键
def dm_fact_key(warehouse_code, manifest, row):
    """正式 DM 键 = sha256(JSON[warehouse_code] + manifest.key_fields 值)。"""
    fields = manifest.get("key_fields") if isinstance(manifest, dict) else manifest
    if not fields:
        raise LedgerError("manifest 缺少 key_fields")
    values = [_key_text(warehouse_code)] + [_key_text(row.get(f)) for f in fields]
    raw = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return "dm:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def legacy_ship_fact_key(wms_no, line_no, row_id=None):
    if _key_text(wms_no) == "" or _key_text(line_no) == "":
        if row_id is None:
            raise LedgerError("旧发运行缺少 wms_no/line_no 且无 id")
        return "legacy:ship:id:%s" % row_id
    return "legacy:ship:%s:%s" % (_hex_text(_key_text(wms_no)), _hex_text(_key_text(line_no)))


def legacy_inbound_fact_key(line_key, row_id=None):
    if line_key is not None and str(line_key) != "":
        return "legacy:inbound:%s" % _hex_text(str(line_key))
    if row_id is None:
        raise LedgerError("旧收货行缺少 line_key 且无 id")
    return "legacy:inbound:id:%s" % row_id


def legacy_inbound_line_key(row):
    """按旧 ingest._inbound_line_key 完全一致的口径，从规范行算旧 line_key。"""
    def t(v):
        s = None if v is None else str(v).strip()
        return s or None

    recv_time = _norm_dt(t(row.get("收货日期")))
    if not recv_time:
        recv_time = _norm_dt(t(row.get("收货日期按天")), date_only=True)
    parts = [
        t(row.get("收货单号")) or "",
        t(row.get("批次号")) or "",
        t(row.get("备件编码")) or "",
        t(row.get("lpn")) or "",
        t(row.get("erp仓库名称")) or "",
        recv_time or "",
        "%.4f" % _num(row.get("收货量"), 0.0),
    ]
    raw = "|".join(parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 行映射
def normalized_to_db_row(query_code, row):
    """规范化 manifest 行 → 旧 ship_lines/inbound_lines 列 dict（不含新元数据列）。"""
    if query_code == QUERY_SHIP:
        out = {}
        for canonical, col in SHIP_FIELD_MAP.items():
            value = row.get(canonical)
            if canonical in SHIP_NUMERIC:
                out[col] = _num(value, 0.0)
            elif canonical in SHIP_DATE:
                out[col] = _norm_dt(value, date_only=True)
            elif canonical in SHIP_DATETIME:
                out[col] = _norm_dt(value)
            elif canonical == "lpn":
                out[col] = _raw_text(value)
            else:
                out[col] = _text(value)
        # 入库规格里 Q9 的订单日期来自 o.ENTRYDT；订单生成日期仍为 od.ENTRYDT。
        out["biz_date"] = (out.get("order_date") or "")[:10] or None
        return out
    if query_code == QUERY_INBOUND:
        out = {}
        for canonical, col in INBOUND_FIELD_MAP.items():
            value = row.get(canonical)
            if canonical in INBOUND_NUMERIC:
                out[col] = _num(value, 0.0)
            elif canonical in INBOUND_DATETIME:
                out[col] = _norm_dt(value)
            elif canonical in INBOUND_DATE:
                out[col] = _norm_dt(value, date_only=True)
            elif canonical == "lpn":
                out[col] = _raw_text(value)
            else:
                out[col] = _text(value)
        if not out.get("recv_time"):
            fallback = _norm_dt(row.get("收货日期按天"), date_only=True)
            out["recv_time"] = fallback
        if not out.get("recv_date"):
            out["recv_date"] = (out.get("recv_time") or "")[:10] or None
        if not out.get("put_date"):
            out["put_date"] = (out.get("put_time") or "")[:10] or None
        if not out.get("recv_month"):
            out["recv_month"] = (out.get("recv_time") or "")[:7] or None
        out["biz_date"] = out.get("recv_date")
        zone_code = (out.get("zone_code") or "").strip()
        zone_name = (out.get("zone_name") or "").strip()
        if (str(out.get("suggest_loc") or "").strip().upper() == "UNKNOWN"
                or not zone_code or zone_name.upper() in ("OTHER", "UNKONWNZONE")):
            out["zone_code"] = None
            out["zone_name"] = None
        else:
            out["zone_code"] = zone_code
            out["zone_name"] = zone_name
        return out
    raise LedgerError("未知查询：%s" % query_code)


def _ship_columns():
    return [
        "order_date", "wave_no", "wms_no", "line_no", "group_no", "dealer_full",
        "zone", "doc_type", "freight_free", "part_code", "part_name", "qty", "amount",
        "status", "wave_time", "pick_time", "check_time", "out_time", "pick_qty",
        "out_qty", "mode", "warehouse", "pick_person", "check_person", "wave_person",
        "erp_required", "erp_status", "erp_message", "erp_time", "external_no",
        "external_no2", "external_line_no", "customer_code", "customer_type",
        "order_created_date", "is_bo", "out_warehouse_code", "custody_exempt",
        "is_adjust", "warehouse_code", "source", "authority", "fact_key", "biz_date",
        "updated_at",
    ]


def _inbound_columns():
    return [
        "recv_no", "batch_no", "part_code", "part_name", "lpn", "erp_wh", "order_type",
        "qty_recv", "qty_put", "recv_person", "recv_time", "recv_date", "put_person",
        "put_time", "put_date", "put_location", "pms_no", "erp_status", "line_key",
        "warehouse_code", "source", "authority", "fact_key", "biz_date", "recv_month",
        "suggest_loc", "supplier", "erp_resp", "erp_dt", "ship_no", "invoice_no",
        "ext_no", "zone_code", "zone_name",
        "updated_at",
    ]


# ---------------------------------------------------------------- 接管 / 冻结
def _load_existing(conn, table, warehouse_code, keys):
    """按 fact_key 批量读现有行（同一仓库）。"""
    result = {}
    keys = [k for k in keys if k]
    for start in range(0, len(keys), 400):
        part = keys[start : start + 400]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
            "SELECT * FROM %s WHERE warehouse_code=? AND fact_key IN (%s)" % (table, marks),
            [warehouse_code] + part,
        ):
            result[row["fact_key"]] = dict(row)
    return result


def _load_inbound_by_line_key(conn, warehouse_code, line_keys):
    result = {}
    line_keys = [k for k in line_keys if k]
    for start in range(0, len(line_keys), 400):
        part = line_keys[start : start + 400]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
            "SELECT * FROM inbound_lines WHERE warehouse_code=? AND line_key IN (%s)" % marks,
            [warehouse_code] + part,
        ):
            result[row["line_key"]] = dict(row)
    return result


def prepare_dm_apply(conn, warehouse_code, query_code, rows, manifest, now=None, dry_run=False,
                     takeover_legacy=True):
    """M1 两阶段落账的第 1 阶段（只读）：算差异、生成带并发守卫的写入计划。

    - 旧完成行（legacy terminal）冻结不动；
    - 默认（切换时）旧未完成行同键匹配后复用原 id，写 DM 当前值并把 authority 改为 dm；
      ``takeover_legacy=False`` 时所有旧行只读，不接管（线上切换完成后的增量落账使用）；
    - 旧账本没有的 DM 新行直接插入；
    - DM 已接管且已达到终态的行冻结；未达终态的下轮继续更新；
    - 未达终态、但本次 DM 值与库里现值完全相同的行**不写**（计 ``unchanged``）；
    - 旧窗口外行不会被本函数触碰（只处理传入行匹配到的键）。

    本函数不持有主库写锁：读取现值、逐行算差异等重活都在这里完成。返回的 plan
    交给 write_dm_plan 在 BEGIN IMMEDIATE 事务内分批执行；写入时每行带并发守卫
    （发运按 updated_at、收货按 line_key、都按 authority），守卫不匹配则整批回滚。
    """
    if query_code not in _TABLES:
        raise LedgerError("未知查询：%s" % query_code)
    table = _TABLES[query_code]
    warehouse_code = _key_text(warehouse_code)
    if query_code == QUERY_SHIP:
        key_fields = manifest.get("key_fields", [])
        if key_fields != ["wms单号", "wms单行号"]:
            # 允许调用方传任意 manifest，但记账至少需要 key_fields
            if not key_fields:
                raise LedgerError("manifest 缺少 key_fields")
    now = now or db.now_str()
    prepared = []
    dm_keys = set()
    legacy_by_dm = {}
    for row in rows:
        if not isinstance(row, dict):
            raise LedgerError("DM 行必须是 dict")
        dm_key = dm_fact_key(warehouse_code, manifest, row)
        if dm_key in dm_keys:
            raise LedgerError("DM 批次内存在重复 fact_key，拒绝写入：%s" % dm_key)
        dm_keys.add(dm_key)
        if query_code == QUERY_SHIP:
            legacy_key = legacy_ship_fact_key(row.get("wms单号"), row.get("wms单行号"))
            line_key = None
        else:
            line_key = legacy_inbound_line_key(row)
            legacy_key = legacy_inbound_fact_key(line_key)
        legacy_by_dm[dm_key] = legacy_key
        prepared.append((dm_key, legacy_key, line_key, row))

    # 一次查询匹配 DM 键 + 旧键
    all_keys = set(dm_keys) | set(legacy_by_dm.values())
    existing_by_fact = _load_existing(conn, table, warehouse_code, list(all_keys))
    existing_by_line = {}
    if query_code == QUERY_INBOUND:
        line_keys = [p[2] for p in prepared if p[2]]
        existing_by_line = _load_inbound_by_line_key(conn, warehouse_code, line_keys)

    counts = {
        "query_code": query_code,
        "warehouse_code": warehouse_code,
        "incoming_rows": len(rows),
        "inserted": 0,
        "taken_over": 0,
        "updated": 0,
        "unchanged": 0,
        "frozen_legacy": 0,
        "frozen_dm": 0,
        "skipped_legacy": 0,
        "skipped_other": 0,
        "conflicts": [],
    }
    operations = []
    for dm_key, legacy_key, line_key, row in prepared:
        dm_existing = existing_by_fact.get(dm_key)
        legacy_existing = None
        if query_code == QUERY_SHIP:
            legacy_existing = existing_by_fact.get(legacy_key)
        else:
            legacy_existing = existing_by_fact.get(legacy_key)
            if legacy_existing is None and line_key:
                legacy_existing = existing_by_line.get(line_key)
        # 切换完成后的增量（takeover_legacy=False）只读旧行：旧文件行与已接管的
        # DM 行可能长期并存，不能把它们当成键冲突整批拒绝。此时 DM 行是唯一可写
        # 权威行，优先按 DM 行冻结/更新；旧行保持原样。切换接管时仍保留冲突闸门。
        if (takeover_legacy and dm_existing is not None and legacy_existing is not None
                and dm_existing["id"] != legacy_existing["id"]):
            counts["conflicts"].append({
                "dm_key": dm_key, "legacy_key": legacy_key,
                "dm_id": dm_existing["id"], "legacy_id": legacy_existing["id"],
                "reason": "DM 行与旧行同时存在",
            })
            continue
        existing = dm_existing if (dm_existing is not None and not takeover_legacy) else (dm_existing or legacy_existing)
        if existing is not None and existing["authority"] == "legacy":
            # 旧行命中：终态永远冻结；切换已完成后的增量落账（takeover_legacy=False）
            # 也不再接管任何旧行，避免把业务已确认只读的旧行改成 DM 行。
            if is_terminal_row(query_code, existing):
                counts["frozen_legacy"] += 1
                continue
            if not takeover_legacy:
                counts["skipped_legacy"] += 1
                continue
            operations.append(("takeover", existing, dm_key, line_key, row))
            continue
        if existing is not None:
            if is_terminal_row(query_code, existing):
                counts["frozen_dm"] += 1
                continue
            operations.append(("update", existing, dm_key, line_key, row))
            continue
        operations.append(("insert", None, dm_key, line_key, row))

    if counts["conflicts"] and not dry_run:
        raise LedgerError("接管存在 %d 个键冲突，本次不写入" % len(counts["conflicts"]))
    writes = []
    for op, existing, dm_key, line_key, row in operations:
        mapped = normalized_to_db_row(query_code, row)
        meta = {
            "warehouse_code": warehouse_code,
            "source": "dm",
            "authority": "dm",
            "fact_key": dm_key,
        }
        if query_code == QUERY_SHIP:
            cols = _ship_columns()
            data = dict(mapped)
            data.update(meta)
            data["updated_at"] = now
            if op == "insert":
                writes.append(("insert", "ship_lines", tuple(cols), tuple(data.get(c) for c in cols)))
            else:
                set_cols = [c for c in cols if c != "updated_at"]
                changed = _changed_columns(set_cols, data, existing)
                if not changed:
                    counts["unchanged"] += 1
                    continue
                writes.append((
                    "update", "ship_lines", changed,
                    [data.get(c) for c in changed] + [now],
                    existing["id"], existing.get("authority") or "", existing.get("updated_at") or "",
                    "ship",
                ))
            counts["inserted" if op == "insert" else ("taken_over" if op == "takeover" else "updated")] += 1
        else:
            mapped["line_key"] = line_key
            cols = _inbound_columns()
            data = dict(mapped)
            data.update(meta)
            data["updated_at"] = now
            if op == "insert":
                writes.append(("insert", "inbound_lines", tuple(cols), tuple(data.get(c) for c in cols)))
            else:
                set_cols = [c for c in cols if c != "updated_at"]
                changed = _changed_columns(set_cols, data, existing)
                if not changed:
                    counts["unchanged"] += 1
                    continue
                writes.append((
                    "update", "inbound_lines", changed + ["updated_at"],
                    [data.get(c) for c in changed] + [now],
                    existing["id"], existing.get("authority") or "", existing.get("line_key") or "",
                    "inbound",
                ))
            counts["inserted" if op == "insert" else ("taken_over" if op == "takeover" else "updated")] += 1
    return {
        "query_code": query_code, "warehouse_code": warehouse_code, "now": now,
        "counts": counts, "writes": writes, "dry_run": bool(dry_run),
    }


def write_dm_plan(conn, plan):
    """M1 两阶段落账的第 2 阶段：在调用方的写事务里分批执行写入计划。

    插入按表 executemany（500 行/批）；更新按“表 + 变更列集合 + 守卫类型”分组
    executemany；用连接级 total_changes 核对受影响行数，任何一行守卫不匹配
    （期间被其他写入改了 authority/updated_at/line_key）都抛错让整批回滚。
    """
    counts = plan["counts"]
    if plan.get("dry_run"):
        return counts
    inserts = {}
    updates = {}
    for w in plan.get("writes") or []:
        if w[0] == "insert":
            _, table, cols, values = w
            inserts.setdefault((table, cols), []).append(values)
        else:
            _, table, changed, values, rid, authority, guard, kind = w
            updates.setdefault((table, tuple(changed), authority, kind), []).append((values, rid, guard))
    for (table, cols), batch in inserts.items():
        sql = "INSERT INTO %s(%s) VALUES(%s)" % (table, ", ".join(cols), ", ".join("?" * len(cols)))
        for start in range(0, len(batch), 500):
            conn.executemany(sql, batch[start:start + 500])
    for (table, changed, authority, kind), batch in updates.items():
        set_sql = ", ".join("%s=?" % c for c in changed)
        if kind == "ship":
            sql = ("UPDATE ship_lines SET %s, updated_at=? "
                   "WHERE id=? AND authority=? AND IFNULL(updated_at,'')=?" % set_sql)
        else:
            sql = ("UPDATE inbound_lines SET %s "
                   "WHERE id=? AND authority=? AND IFNULL(line_key,'')=?" % set_sql)
        params = [tuple(values) + (rid, authority, guard) for values, rid, guard in batch]
        for start in range(0, len(params), 500):
            part = params[start:start + 500]
            before = conn.total_changes
            conn.executemany(sql, part)
            if (conn.total_changes - before) != len(part):
                raise LedgerError("落账期间行被并发修改（%s），本次整批回滚，请重试" % table)
    return counts


def apply_dm_rows(conn, warehouse_code, query_code, rows, manifest, now=None, dry_run=False,
                  manage_transaction=True, takeover_legacy=True):
    """逐行接管 DM 规范化行（兼容旧入口/切换脚本；内部 = prepare + write）。"""
    plan = prepare_dm_apply(conn, warehouse_code, query_code, rows, manifest, now=now,
                            dry_run=dry_run, takeover_legacy=takeover_legacy)
    counts = plan["counts"]
    if dry_run:
        return counts
    # 写入（默认单事务；manage_transaction=False 时由调用方包裹事务，便于跨查询原子切换）
    class _NoTx:
        def __enter__(self_inner):
            return conn

        def __exit__(self_inner, exc_type, exc, tb):
            return False

    tx_ctx = db.transaction(conn) if manage_transaction else _NoTx()
    with tx_ctx:
        write_dm_plan(conn, plan)
    return counts


def reconciliation_report(conn, warehouse_code=None, query_code=None, window_start=None, window_end=None):
    """只读对账：按仓/查询统计行数与终态，供预检和回归使用。"""
    queries = [query_code] if query_code else [QUERY_SHIP, QUERY_INBOUND]
    out = {}
    for qcode in queries:
        if qcode not in _TABLES:
            raise LedgerError("未知查询：%s" % qcode)
        table = _TABLES[qcode]
        where = []
        params = []
        if warehouse_code:
            where.append("warehouse_code=?")
            params.append(warehouse_code)
        if window_start:
            where.append("biz_date >= ?")
            params.append(str(window_start)[:10])
        if window_end:
            where.append("biz_date < ?")
            params.append(str(window_end)[:10])
        sql = "SELECT * FROM %s%s" % (table, (" WHERE " + " AND ".join(where)) if where else "")
        stats = {
            "total": 0,
            "terminal": 0,
            "open": 0,
            "by_authority": {},
            "terminal_by_authority": {},
            "open_by_authority": {},
        }
        for raw in conn.execute(sql, params):
            row = dict(raw)
            stats["total"] += 1
            auth = row["authority"] or ""
            stats["by_authority"][auth] = stats["by_authority"].get(auth, 0) + 1
            if is_terminal_row(qcode, row):
                stats["terminal"] += 1
                stats["terminal_by_authority"][auth] = stats["terminal_by_authority"].get(auth, 0) + 1
            else:
                stats["open"] += 1
                stats["open_by_authority"][auth] = stats["open_by_authority"].get(auth, 0) + 1
        out[qcode] = stats
    return out
