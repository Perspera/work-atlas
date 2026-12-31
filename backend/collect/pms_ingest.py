# -*- coding: utf-8 -*-
"""PMS 每日导出采集：派单监控表.xlsx -> pms_line 整行快照。

口径与踩坑记录见 `docs/03_指标监控接入方案_v1.0.md`，要点：

- 目录结构：``<root>/<YYYY>年/<M>月/<M>月<D>日/派单监控表.xlsx``，每天一个文件夹。
- PMS 导出的 xlsx **没有 sharedStrings**，字符串一律是 inlineStr，只处理
  ``t="s"`` 会把整表读成 None。
- 同一个 sheet 内**列名会重复**（出库时间 ×3、销售单号 ×2、销售时间 ×2），
  必须按列序号取值：销售时间只取 AM（38）。AH（33）虽然表头也是「销售时间」，
  但那是另一张单据的时间，兜底会把「在途满足」这类尚未实际销售的行错算成已拦截，
  与指标监控表口径不一致，因此不再回退。
- ``(订单号, 备件编码, 提交日期)`` **不是唯一键**：一个订单行会被"部分满足"
  拆成多行（如数量 5 → 满足 1 本地库存 + 4 总部BO）。因此主键用整行快照
  ``line_key = sha1(...)``，绝不去重。
- ``派单监控表.xlsx`` 单表有 5 万行上限，超了会拆到 sheet_2，**两个 sheet 都要读**。
"""

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta

from backend import paths  # noqa: F401  (保持与其它 collect 模块一致的导入面)
from backend.core import db

#: 只用标准库解析：部署环境的 .venv 里只有 openpyxl，没有 lxml。
M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"

#: PMS 导出的 56 列（0 基），列名见方案文档 §2。
COL = {
    "dealer_code": 0,
    "dealer_name": 1,
    "region": 2,
    "sale_org": 3,
    "order_no": 4,
    "submit_date": 5,
    "order_type": 6,
    "part_code": 8,
    "part_name": 9,
    "qty": 11,
    "amount": 12,
    "buyer": 13,
    "is_satisfied": 18,
    "satisfy_mode": 19,
    "satisfy_time": 22,
    "satisfy_qty": 23,
    "bo_qty": 25,
    "bo_time": 26,
    "close_qty": 27,
    "close_time": 29,
    "sales_time": 38,
    "lc": 45,
    "is_controlled": 46,
    "brand": 44,
}

DEFAULT_WAREHOUSE = "WMWHSE1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS pms_line (
  line_key     TEXT PRIMARY KEY,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  export_date  TEXT NOT NULL,
  sheet        TEXT,
  brand        TEXT,
  dealer_code  TEXT,
  dealer_name  TEXT,
  region       TEXT,
  sale_org     TEXT,
  order_no     TEXT,
  submit_date  TEXT,
  order_type   TEXT,
  part_code    TEXT,
  part_name    TEXT,
  qty          REAL,
  amount       REAL,
  buyer        TEXT,
  is_satisfied TEXT,
  satisfy_mode TEXT,
  satisfy_time TEXT,
  satisfy_qty  REAL,
  bo_qty       REAL,
  bo_time      TEXT,
  close_qty    REAL,
  close_time   TEXT,
  sales_time   TEXT,
  lc           TEXT,
  is_controlled TEXT,
  days_to_sale INTEGER
);
CREATE INDEX IF NOT EXISTS idx_pms_line_submit ON pms_line(submit_date);
CREATE INDEX IF NOT EXISTS idx_pms_line_order  ON pms_line(order_no);
CREATE INDEX IF NOT EXISTS idx_pms_line_dealer ON pms_line(dealer_code);
CREATE INDEX IF NOT EXISTS idx_pms_line_export ON pms_line(export_date);

CREATE TABLE IF NOT EXISTS pms_meta (
  k TEXT PRIMARY KEY,
  v TEXT
);

-- 经销商负责人映射（按仓库隔离；初版从一期加工表导入，之后在系统里维护）
CREATE TABLE IF NOT EXISTS pms_dealer_owner (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  dealer_code  TEXT NOT NULL,
  dealer_name  TEXT,
  region_group TEXT,
  owner        TEXT,
  updated_at   TEXT,
  PRIMARY KEY(warehouse_code, dealer_code)
);

-- 新品清单（按月导入，系统记录清单月份）
CREATE TABLE IF NOT EXISTS pms_newpart (
  part_code  TEXT PRIMARY KEY,
  part_name  TEXT,
  list_month TEXT,
  updated_at TEXT
);

-- 指标趋势（每天一个快照，明细表整表替换后历史只能从这里取）
CREATE TABLE IF NOT EXISTS pms_metric_daily (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  stat_month TEXT NOT NULL,
  stat_date  TEXT NOT NULL,
  metric     TEXT NOT NULL,
  denom      INTEGER,
  numer      INTEGER,
  PRIMARY KEY (warehouse_code, stat_month, stat_date, metric)
);
"""


# ---------------------------------------------------------------- xlsx 读取

def col_idx(ref):
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n - 1


def _shared(zf):
    """PMS 导出一般没有 sharedStrings；有就顺手读一下。"""
    try:
        data = zf.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ET.fromstring(data)
    return [
        "".join(t.text or "" for t in si.iter(M + "t"))
        for si in root.findall(M + "si")
    ]


def _sheet_targets(zf):
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    rmap = {r.get("Id"): r.get("Target") for r in rels}
    out = []
    for sh in wb.find(M + "sheets"):
        target = rmap.get(sh.get(RID), "")
        if target.startswith("/xl/"):
            target = target[1:]
        elif not target.startswith("xl/"):
            target = "xl/" + target.lstrip("/")
        out.append((sh.get("name"), target))
    return out


def _cell_val(cell, sst):
    ctype = cell.get("t")
    if ctype == "inlineStr":
        node = cell.find(M + "is")
        if node is None:
            return None
        return "".join(x.text or "" for x in node.iter(M + "t")) or None
    v = cell.find(M + "v")
    if v is None or v.text is None:
        return None
    if ctype == "s":
        try:
            return sst[int(v.text)]
        except (ValueError, IndexError):
            return v.text
    return v.text


def iter_sheet_rows(path, max_rows=None, only_sheet=None):
    """逐行 yield (sheet 名, 行号, {列序号: 值})。行号 0 = 表头。

    用标准库 ElementTree 流式解析（.venv 里没有 lxml），每行处理完立刻
    ``elem.clear()``，92k 行 × 56 列的内存占用仍然很低。
    """
    row_tag = M + "row"
    with zipfile.ZipFile(path) as zf:
        sst = _shared(zf)
        targets = _sheet_targets(zf)
        for name, target in targets:
            if only_sheet and name != only_sheet:
                continue
            row_no = -1
            with zf.open(target) as fh:
                for _event, elem in ET.iterparse(fh, events=("end",)):
                    if elem.tag != row_tag:
                        continue
                    cells = {}
                    for cell in elem:
                        idx = col_idx(cell.get("r") or "")
                        val = _cell_val(cell, sst)
                        if val is not None:
                            cells[idx] = val
                    row_no += 1
                    elem.clear()
                    yield name, row_no, cells
                    if max_rows is not None and row_no >= max_rows - 1:
                        break


# ---------------------------------------------------------------- 值归一化

NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")


def _num(val):
    if val is None:
        return None
    text = str(val).strip().replace(",", "")
    if not text or not NUM_RE.match(text):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _dt(val):
    """统一成 ``YYYY-MM-DD HH:MM:SS``（纯日期补 00:00:00），非法返回 None。"""
    if val is None:
        return None
    text = str(val).strip()
    if not text:
        return None
    text = text.replace("/", "-").replace("T", " ")
    if len(text) == 10:
        text += " 00:00:00"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19] if len(text) >= 19 else text, fmt).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            continue
    return None


def _day(val):
    text = _dt(val)
    return text[:10] if text else None


def _days_between(start, end):
    if not start or not end:
        return None
    try:
        d1 = datetime.strptime(start[:10], "%Y-%m-%d").date()
        d2 = datetime.strptime(end[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return (d2 - d1).days


# ---------------------------------------------------------------- 解析

def parse_file(path, export_date, warehouse_code=None):
    """流式解析一个派单监控表.xlsx，yield dict 行。"""
    rows = 0
    for sheet, row_no, cells in iter_sheet_rows(path):
        if row_no == 0:
            continue
        order_no = (cells.get(COL["order_no"]) or "").strip()
        part_code = (cells.get(COL["part_code"]) or "").strip()
        if not order_no and not part_code:
            continue
        # 只取 AM(38)。AH(33) 表头同为「销售时间」但属另一张单据，回退会让
        # 「本地配送中心在途满足」这类尚未实际销售的行被错算成已拦截。
        sales_time = _dt(cells.get(COL["sales_time"]))
        # 指标全部按自然日算（源表用 LEFT(Q,10)），提交日期只保留到日。
        submit = _day(cells.get(COL["submit_date"]))
        satisfy_time = _dt(cells.get(COL["satisfy_time"]))
        qty = _num(cells.get(COL["qty"]))
        amount = _num(cells.get(COL["amount"]))
        satisfy_qty = _num(cells.get(COL["satisfy_qty"]))
        satisfy_mode = (cells.get(COL["satisfy_mode"]) or "").strip() or None
        key_src = "|".join(
            [
                order_no,
                part_code,
                submit or "",
                satisfy_mode or "",
                str(satisfy_qty if satisfy_qty is not None else ""),
                satisfy_time or "",
                str(qty if qty is not None else ""),
                str(amount if amount is not None else ""),
                sheet,
                str(row_no),
            ]
        )
        wh_code = str(warehouse_code or DEFAULT_WAREHOUSE).strip() or DEFAULT_WAREHOUSE
        if wh_code != DEFAULT_WAREHOUSE:
            key_src = wh_code + "|" + key_src
        line_key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()
        rows += 1
        yield {
            "line_key": line_key,
            "warehouse_code": wh_code,
            "export_date": export_date,
            "sheet": sheet,
            "brand": (cells.get(COL["brand"]) or "").strip() or None,
            "dealer_code": (cells.get(COL["dealer_code"]) or "").strip() or None,
            "dealer_name": (cells.get(COL["dealer_name"]) or "").strip() or None,
            "region": (cells.get(COL["region"]) or "").strip() or None,
            "sale_org": (cells.get(COL["sale_org"]) or "").strip() or None,
            "order_no": order_no or None,
            "submit_date": submit,
            "order_type": (cells.get(COL["order_type"]) or "").strip() or None,
            "part_code": part_code or None,
            "part_name": (cells.get(COL["part_name"]) or "").strip() or None,
            "qty": qty,
            "amount": amount,
            "buyer": (cells.get(COL["buyer"]) or "").strip() or None,
            "is_satisfied": (cells.get(COL["is_satisfied"]) or "").strip() or None,
            "satisfy_mode": satisfy_mode,
            "satisfy_time": satisfy_time,
            "satisfy_qty": satisfy_qty,
            "bo_qty": _num(cells.get(COL["bo_qty"])),
            "bo_time": _dt(cells.get(COL["bo_time"])),
            "close_qty": _num(cells.get(COL["close_qty"])),
            "close_time": _dt(cells.get(COL["close_time"])),
            "sales_time": sales_time,
            "lc": (cells.get(COL["lc"]) or "").strip() or None,
            "is_controlled": (cells.get(COL["is_controlled"]) or "").strip() or None,
            "days_to_sale": _days_between(submit, sales_time),
        }


# ---------------------------------------------------------------- 目录发现

DAY_DIR_RE = re.compile(r"^(\d{1,2})月(\d{1,2})日$")
MONTH_DIR_RE = re.compile(r"^(\d{1,2})月$")
YEAR_DIR_RE = re.compile(r"^(\d{4})年$")
TARGET_FILE = "派单监控表.xlsx"


#: 页面上传文件的默认保留天数（只清本机 upload 根，不碰 Z 盘）
UPLOAD_KEEP_DAYS = 14


def pms_root(config):
    root = (config or {}).get("pms_root") or ""
    return root if root and os.path.isdir(root) else ""


_BIZ_TZ_WARNED = set()


def biz_today(config=None):
    """业务日：优先用 config 的 biz_tz（IANA 时区名），否则退回服务器本地时区。

    服务器跑在 UTC 时 date.today() 在北京时间 08:00 前会算成昨天，
    discover_source 会把已放好的当天导出当成「未来文件」直接忽略掉。
    """
    name = str((config or {}).get("biz_tz") or "").strip()
    if not name:
        return date.today()
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(name)).date()
    except Exception as exc:  # noqa: BLE001  缺 tzdata 或时区名写错
        if name not in _BIZ_TZ_WARNED:
            _BIZ_TZ_WARNED.add(name)
            db._log(
                "biz_tz=%s 不生效，仍用服务器本地时区（%s: %s）。"
                "Windows/精简容器需先 pip install tzdata。" % (name, type(exc).__name__, exc)
            )
        return date.today()


def upload_root(config):
    """页面直传的落盘根：默认 data/pms_upload，可用 pms_upload_dir 覆盖。"""
    raw = str((config or {}).get("pms_upload_dir") or "").strip()
    if raw:
        return raw if os.path.isabs(raw) else os.path.join(paths.BASE_DIR, raw)
    return os.path.join(paths.DATA_DIR, "pms_upload")


def _candidates(root, source):
    """列出一个根下的全部《派单监控表.xlsx》候选（日期子目录 + 月目录平铺）。"""
    out = []
    if not root or not os.path.isdir(root):
        return out
    try:
        years = [d for d in os.listdir(root) if YEAR_DIR_RE.match(d)]
    except OSError:
        return out
    for ydir in years:
        y = int(YEAR_DIR_RE.match(ydir).group(1))
        ybase = os.path.join(root, ydir)
        try:
            months = [d for d in os.listdir(ybase) if MONTH_DIR_RE.match(d)]
        except OSError:
            continue
        for mdir in months:
            mbase = os.path.join(ybase, mdir)
            # 1) 平铺：自动下载器直接写到月份目录，导出日取文件修改时间
            flat = os.path.join(mbase, TARGET_FILE)
            if os.path.isfile(flat):
                try:
                    mtime = os.path.getmtime(flat)
                    iso = date.fromtimestamp(mtime).isoformat()
                except (OSError, OverflowError, ValueError):
                    iso = None
                if iso:
                    out.append(
                        {
                            "export_date": iso,
                            "path": flat,
                            "source": source,
                            "kind": "month_file",
                            "mtime": mtime,
                        }
                    )
            # 2) 日期子目录：导出日取文件夹名
            try:
                days = [d for d in os.listdir(mbase) if DAY_DIR_RE.match(d)]
            except OSError:
                continue
            for ddir in days:
                mm, dd = DAY_DIR_RE.match(ddir).groups()
                path = os.path.join(mbase, ddir, TARGET_FILE)
                if not os.path.isfile(path):
                    continue
                try:
                    iso = date(y, int(mm), int(dd)).isoformat()
                    mtime = os.path.getmtime(path)
                except (OSError, OverflowError, ValueError):
                    continue
                out.append(
                    {
                        "export_date": iso,
                        "path": path,
                        "source": source,
                        "kind": "day_dir",
                        "mtime": mtime,
                    }
                )
    return out


def discover_source(config, today=None):
    """扫 Z 盘 pms_root 与本机 upload 根，返回应入库的那一份导出（或 None）。

    选优顺序：当天日期优先 → 当天里 mtime 最新 → Z 盘优先；当天没有则
    回退最近一次（日期 ≤ 今天）。候选全部晚于今天时返回 None —— 不能回退
    到未来日期的导出，那会让 data_date 跳到未来、month_bounds 跟着跳月。
    """
    today = today or biz_today(config).isoformat()
    pool = _candidates(pms_root(config), "pms") + _candidates(upload_root(config), "upload")
    if not pool:
        return None
    todays = [c for c in pool if c["export_date"] == today]
    if todays:
        pool = todays
    else:
        past = [c for c in pool if c["export_date"] <= today]
        if not past:
            return None
        pool = past
    return max(
        pool,
        key=lambda c: (c["export_date"], c["mtime"], 1 if c["source"] == "pms" else 0),
    )


# ---------------------------------------------------------------- 本机上传


def upload_target(config, day=None, warehouse_code=None):
    """上传文件的落点：<upload>/[<warehouse_code>/]<YYYY>年/<M>月/<M月D日>/派单监控表.xlsx。"""
    day = day or biz_today(config).isoformat()
    y, m, d = (int(x) for x in day.split("-"))
    parts = [upload_root(config)]
    wh_code = str(warehouse_code or "").strip()
    if wh_code:
        parts.append(wh_code)
    parts.extend(["%04d年" % y, "%d月" % m, "%d月%d日" % (m, d), TARGET_FILE])
    return os.path.join(*parts)


def save_upload(config, raw, day=None, warehouse_code=None):
    """保存页面直传的 xlsx（只写本机 upload 根），返回落盘路径。"""
    if not raw:
        raise ValueError("上传的文件是空的")
    if raw[:4] != b"PK\x03\x04":
        raise ValueError("只支持 PMS 导出的 .xlsx 文件（当前文件不是 xlsx）")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as handle:
            handle.namelist()
    except zipfile.BadZipFile:
        raise ValueError("文件不是有效的 xlsx（压缩包损坏）")
    target = upload_target(config, day, warehouse_code=warehouse_code)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = "%s.tmp-%d" % (target, os.getpid())
    try:
        with open(tmp, "wb") as handle:
            handle.write(raw)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    prune_uploads(config)
    return target


def prune_uploads(config, keep_days=None):
    """清掉 upload 根下超过保留期的日期目录（只动本机上传，不碰 Z 盘）。"""
    try:
        keep = int(
            keep_days
            if keep_days is not None
            else (config or {}).get("pms_upload_keep_days") or UPLOAD_KEEP_DAYS
        )
    except (TypeError, ValueError):
        keep = UPLOAD_KEEP_DAYS
    keep = max(1, keep)
    root = upload_root(config)
    if not os.path.isdir(root):
        return 0
    cutoff = biz_today(config) - timedelta(days=keep)
    removed = 0
    try:
        years = [d for d in os.listdir(root) if YEAR_DIR_RE.match(d)]
    except OSError:
        return 0
    for ydir in years:
        y = int(YEAR_DIR_RE.match(ydir).group(1))
        ybase = os.path.join(root, ydir)
        if not os.path.isdir(ybase):
            continue
        try:
            months = [d for d in os.listdir(ybase) if MONTH_DIR_RE.match(d)]
        except OSError:
            continue
        for mdir in months:
            mbase = os.path.join(ybase, mdir)
            if not os.path.isdir(mbase):
                continue
            try:
                days = [d for d in os.listdir(mbase) if DAY_DIR_RE.match(d)]
            except OSError:
                continue
            for ddir in days:
                mm, dd = (int(x) for x in DAY_DIR_RE.match(ddir).groups())
                try:
                    folder_day = date(y, mm, dd)
                except ValueError:
                    continue
                if folder_day >= cutoff:
                    continue
                try:
                    shutil.rmtree(os.path.join(mbase, ddir))
                    removed += 1
                except OSError:
                    continue
            try:
                if not os.listdir(mbase):
                    os.rmdir(mbase)
            except OSError:
                pass
        try:
            if not os.listdir(ybase):
                os.rmdir(ybase)
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------- 入库

def _migrate_pms_warehouse_scope(conn):
    """幂等升级旧库 pms_line / pms_metric_daily 补 warehouse_code 与复合主键。"""
    line_cols = {r[1] for r in conn.execute("PRAGMA table_info(pms_line)")}
    if line_cols and "warehouse_code" not in line_cols:
        conn.execute("ALTER TABLE pms_line ADD COLUMN warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1'")
    conn.execute("UPDATE pms_line SET warehouse_code='WMWHSE1' WHERE warehouse_code IS NULL OR TRIM(warehouse_code)=''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pms_line_wh_submit ON pms_line(warehouse_code, submit_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pms_line_wh_export ON pms_line(warehouse_code, export_date)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pms_line_wh_export_cover "
        "ON pms_line(warehouse_code, export_date, dealer_code, satisfy_mode, qty, satisfy_qty)"
    )
    daily_info = list(conn.execute("PRAGMA table_info(pms_metric_daily)"))
    if daily_info:
        pk_cols = [r[1] for r in sorted([x for x in daily_info if x[5] > 0], key=lambda x: x[5])]
        if "warehouse_code" not in pk_cols:
            has_wh = any(r[1] == "warehouse_code" for r in daily_info)
            wh_expr = "COALESCE(NULLIF(TRIM(warehouse_code),''), 'WMWHSE1')" if has_wh else "'WMWHSE1'"
            conn.executescript(
                "DROP TABLE IF EXISTS pms_metric_daily_new;"
                "CREATE TABLE pms_metric_daily_new ("
                "  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',"
                "  stat_month TEXT NOT NULL,"
                "  stat_date TEXT NOT NULL,"
                "  metric TEXT NOT NULL,"
                "  denom INTEGER,"
                "  numer INTEGER,"
                "  PRIMARY KEY (warehouse_code, stat_month, stat_date, metric)"
                ");"
                "INSERT OR REPLACE INTO pms_metric_daily_new "
                "(warehouse_code, stat_month, stat_date, metric, denom, numer) "
                "SELECT " + wh_expr + ", stat_month, stat_date, metric, denom, numer FROM pms_metric_daily;"
                "DROP TABLE pms_metric_daily;"
                "ALTER TABLE pms_metric_daily_new RENAME TO pms_metric_daily;"
            )
    owner_info = list(conn.execute("PRAGMA table_info(pms_dealer_owner)"))
    owner_new_exists = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pms_dealer_owner_new'"
    ).fetchone())
    if owner_new_exists:
        # 上次迁移中断遗留：旧视图 v_pms_calc 引用 pms_dealer_owner，重建表前必须先删视图，
        # 否则 DROP/ALTER RENAME 会因视图校验失败；数据已转换到 _new，这里补回正式表。
        conn.execute("DROP VIEW IF EXISTS v_pms_calc")
        owner_pk = [r[1] for r in sorted([x for x in owner_info if x[5] > 0], key=lambda x: x[5])]
        if owner_info and "warehouse_code" in owner_pk:
            conn.execute(
                "INSERT OR IGNORE INTO pms_dealer_owner "
                "(warehouse_code, dealer_code, dealer_name, region_group, owner, updated_at) "
                "SELECT warehouse_code, dealer_code, dealer_name, region_group, owner, updated_at "
                "FROM pms_dealer_owner_new"
            )
            conn.execute("DROP TABLE pms_dealer_owner_new")
        else:
            if owner_info:
                conn.execute("DROP TABLE pms_dealer_owner")
            conn.execute("ALTER TABLE pms_dealer_owner_new RENAME TO pms_dealer_owner")
            owner_info = list(conn.execute("PRAGMA table_info(pms_dealer_owner)"))
    if owner_info:
        pk_cols = [r[1] for r in sorted([x for x in owner_info if x[5] > 0], key=lambda x: x[5])]
        if "warehouse_code" not in pk_cols:
            conn.execute("DROP VIEW IF EXISTS v_pms_calc")
            has_wh = any(r[1] == "warehouse_code" for r in owner_info)
            wh_expr = "COALESCE(NULLIF(TRIM(warehouse_code),''), 'WMWHSE1')" if has_wh else "'WMWHSE1'"
            conn.executescript(
                "DROP TABLE IF EXISTS pms_dealer_owner_new;"
                "CREATE TABLE pms_dealer_owner_new ("
                "  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',"
                "  dealer_code TEXT NOT NULL,"
                "  dealer_name TEXT,"
                "  region_group TEXT,"
                "  owner TEXT,"
                "  updated_at TEXT,"
                "  PRIMARY KEY(warehouse_code, dealer_code)"
                ");"
                "INSERT OR REPLACE INTO pms_dealer_owner_new "
                "(warehouse_code, dealer_code, dealer_name, region_group, owner, updated_at) "
                "SELECT " + wh_expr + ", dealer_code, dealer_name, region_group, owner, updated_at "
                "FROM pms_dealer_owner;"
                "DROP TABLE pms_dealer_owner;"
                "ALTER TABLE pms_dealer_owner_new RENAME TO pms_dealer_owner;"
            )


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    _migrate_pms_warehouse_scope(conn)


LINE_COLUMNS = [
    "line_key", "warehouse_code", "export_date", "sheet", "brand", "dealer_code", "dealer_name",
    "region", "sale_org", "order_no", "submit_date", "order_type", "part_code",
    "part_name", "qty", "amount", "buyer", "is_satisfied", "satisfy_mode",
    "satisfy_time", "satisfy_qty", "bo_qty", "bo_time", "close_qty",
    "close_time", "sales_time", "lc", "is_controlled", "days_to_sale",
]


def _stage_rows(path, export_date, stage_path, warehouse_code=None):
    """事务外解析整份导出到 JSONL 暂存，返回行数。

    解析一份 60MB 的 PMS 导出要几十秒（还要应对 inlineStr、重复列名），
    绝不能放在写事务里——旧实现正是因此在解析期间一直持有写锁。
    """
    total = 0
    with open(stage_path, "w", encoding="utf-8", newline="\n") as fh:
        for row in parse_file(path, export_date, warehouse_code=warehouse_code):
            fh.write(json.dumps([row[c] for c in LINE_COLUMNS], ensure_ascii=False))
            fh.write("\n")
            total += 1
    return total


def _replace_from_stage(conn, stage_path, source_path, export_date, insert, chunk=2000, warehouse_code=None):
    """调用方已开着事务：按 warehouse_code 分区清空 pms_line → 分块灌入暂存行 → 写 pms_meta。"""
    wh_code = str(warehouse_code or DEFAULT_WAREHOUSE).strip() or DEFAULT_WAREHOUSE
    total = 0
    buf = []
    with open(stage_path, "r", encoding="utf-8") as fh:
        conn.execute("DELETE FROM pms_line WHERE warehouse_code = ?", (wh_code,))
        for line in fh:
            line = line.strip()
            if not line:
                continue
            buf.append(json.loads(line))
            if len(buf) >= chunk:
                conn.executemany(insert, buf)
                total += len(buf)
                buf = []
        if buf:
            conn.executemany(insert, buf)
            total += len(buf)
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('export_date', ?)", (export_date,)
    )
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('source_file', ?)", (source_path,)
    )
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('line_count', ?)", (str(total),)
    )
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('loaded_at', ?)", (now_str,))
    conn.execute("INSERT OR REPLACE INTO pms_meta (k, v) VALUES (?, ?)", ("export_date:" + wh_code, export_date))
    conn.execute("INSERT OR REPLACE INTO pms_meta (k, v) VALUES (?, ?)", ("source_file:" + wh_code, source_path))
    conn.execute("INSERT OR REPLACE INTO pms_meta (k, v) VALUES (?, ?)", ("line_count:" + wh_code, str(total)))
    conn.execute("INSERT OR REPLACE INTO pms_meta (k, v) VALUES (?, ?)", ("loaded_at:" + wh_code, now_str))
    return total


def load_file(conn, path, export_date, chunk=2000, warehouse_code=None):
    """整表替换：先清空 pms_line，再灌入本次导出（库内 = 最近一次导出状态）。

    写锁窗口只有真正的替换阶段（秒级）：解析先落到 DATA_DIR 下的临时 JSONL，
    再用单个事务 + 锁重试完成替换；解析/删除暂存文件都在事务外。
    """
    ensure_schema(conn)
    insert = "INSERT OR REPLACE INTO pms_line (%s) VALUES (%s)" % (
        ",".join(LINE_COLUMNS),
        ",".join("?" * len(LINE_COLUMNS)),
    )
    os.makedirs(db.DATA_DIR, exist_ok=True)
    fd, stage_path = tempfile.mkstemp(prefix="pms_stage_", suffix=".jsonl", dir=db.DATA_DIR)
    os.close(fd)
    try:
        wh_code = str(warehouse_code or DEFAULT_WAREHOUSE).strip() or DEFAULT_WAREHOUSE
        total = _stage_rows(path, export_date, stage_path, warehouse_code=wh_code)

        def _apply():
            with db.transaction(conn):
                return _replace_from_stage(
                    conn, stage_path, path, export_date, insert, chunk, warehouse_code=wh_code
                )

        db.retry_locked(_apply, label="PMS 入库")
    finally:
        try:
            os.remove(stage_path)
        except OSError:
            pass
    return total


def meta(conn, key, default=""):
    # 不调 ensure_schema：那是 8 条 DDL，会拿写锁。调用方（summary / scan /
    # import_newpart）都已先建好表。
    row = conn.execute("SELECT v FROM pms_meta WHERE k = ?", (key,)).fetchone()
    return (row["v"] if row else None) or default


def set_meta(conn, key, value):
    ensure_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES (?, ?)", (key, "" if value is None else str(value))
    )


def seed_dimensions(conn, src_db):
    """首次导入经销商负责人映射与新品清单（只补空表，不覆盖手工维护）。

    数据来源优先级：
    1. ``src_db``（一期加工库，仅历史过渡用，现在默认不传）；
    2. ``data/seed/pms_dealer_owner.csv`` 与 ``data/seed/pms_newpart.csv``（随仓库保存的种子）。
    """
    ensure_schema(conn)
    out = {"dealer": 0, "newpart": 0}
    if src_db and os.path.isfile(src_db):
        conn.execute("ATTACH DATABASE ? AS src", (src_db,))
        try:
            if not conn.execute("SELECT COUNT(*) AS c FROM pms_dealer_owner").fetchone()["c"]:
                cur = conn.execute(
                    """
                    INSERT OR REPLACE INTO pms_dealer_owner
                        (dealer_code, dealer_name, region_group, owner, updated_at)
                    SELECT "PMS账号", "经销商名称", "区域组", "区域负责人", datetime('now')
                    FROM src.dim_dealer
                    WHERE "PMS账号" IS NOT NULL AND TRIM("PMS账号") <> ''
                    """
                )
                out["dealer"] = cur.rowcount or 0
            if not conn.execute("SELECT COUNT(*) AS c FROM pms_newpart").fetchone()["c"]:
                cur = conn.execute(
                    """
                    INSERT OR REPLACE INTO pms_newpart (part_code, part_name, list_month, updated_at)
                    SELECT "备件编码", "备件名称", '2026-11', datetime('now')
                    FROM src.dim_part_new
                    WHERE "备件编码" IS NOT NULL AND TRIM("备件编码") <> ''
                    """
                )
                out["newpart"] = cur.rowcount or 0
        finally:
            conn.execute("DETACH DATABASE src")
        return out
    return seed_from_csv(conn)


def seed_from_csv(conn):
    """从 data/seed/*.csv 导入两个维表（只补空表）。"""
    import csv

    ensure_schema(conn)
    out = {"dealer": 0, "newpart": 0}
    # 种子放在仓库根 seeds/，随发布包一起上服务器；data/ 目录不进发布包（旧位置仅作兼容）
    seed_dirs = [os.path.join(paths.BASE_DIR, "seeds"), os.path.join(paths.DATA_DIR, "seed")]
    seed_dir = next((d for d in seed_dirs if os.path.isdir(d)), seed_dirs[0])
    dealer_csv = os.path.join(seed_dir, "pms_dealer_owner.csv")
    newpart_csv = os.path.join(seed_dir, "pms_newpart.csv")
    if os.path.isfile(dealer_csv) and not conn.execute(
        "SELECT COUNT(*) AS c FROM pms_dealer_owner"
    ).fetchone()["c"]:
        rows = []
        with open(dealer_csv, "r", encoding="utf-8-sig", newline="") as handle:
            for item in csv.DictReader(handle):
                code = (item.get("dealer_code") or "").strip()
                if not code:
                    continue
                rows.append(
                    (
                        code,
                        (item.get("dealer_name") or "").strip(),
                        (item.get("region_group") or "").strip(),
                        (item.get("owner") or "").strip(),
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    )
                )
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO pms_dealer_owner "
                "(dealer_code, dealer_name, region_group, owner, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            out["dealer"] = len(rows)
    if os.path.isfile(newpart_csv) and not conn.execute(
        "SELECT COUNT(*) AS c FROM pms_newpart"
    ).fetchone()["c"]:
        rows = []
        with open(newpart_csv, "r", encoding="utf-8-sig", newline="") as handle:
            for item in csv.DictReader(handle):
                code = (item.get("part_code") or "").strip()
                if not code:
                    continue
                rows.append(
                    (
                        code,
                        (item.get("part_name") or "").strip(),
                        (item.get("list_month") or date.today().strftime("%Y-%m")).strip(),
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    )
                )
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO pms_newpart (part_code, part_name, list_month, updated_at) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )
            out["newpart"] = len(rows)
    return out


# ---------------------------------------------------------------- 新品清单

NEWPART_HEADERS = {
    "part_code": ("备件编码", "配件编码", "备件编号", "配件编号", "备件代码", "配件代码"),
    "part_name": ("备件名称", "配件名称", "备件全称", "配件全称"),
    "list_month": ("清单月份", "月份", "新品月份", "明细月份"),
}


def normalize_month(value, default=None):
    """把 2026-11 / 2026/11 / 202611 / 2026年11月 / 11月 归一成 YYYY-MM。"""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m")
    text = str(value or "").strip()
    if not text:
        return default
    text = text.replace("年", "-").replace("月", "-").replace("/", "-")
    text = text.replace(".", "-").replace("日", "").strip("- ")
    text = re.sub(r"\s+", "", text)
    match = re.match(r"^(\d{4})-(\d{1,2})(?:-\d{1,2})?$", text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12:
            return "%04d-%02d" % (year, month)
    match = re.match(r"^(\d{4})(\d{2})$", text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12:
            return "%04d-%02d" % (year, month)
    match = re.match(r"^(\d{1,2})$", text)
    if match and 1 <= int(match.group(1)) <= 12:
        return "%04d-%02d" % (date.today().year, int(match.group(1)))
    return default


def import_newpart(conn, path, month=None, source_name=None):
    """导入新品清单：整表替换 pms_newpart，并记录清单月份。

    表头需含「备件编码」；「备件名称」「清单月份」可选。没有有效数据行时
    抛 ValueError，库里的旧清单保持不动。
    """
    from backend.collect import ingest as file_ingest

    ensure_schema(conn)
    if not os.path.isfile(path):
        raise ValueError("上传的文件不存在")
    sheets = file_ingest.read_any(path)
    rows_by_code = {}
    for _sheet, rows in sheets:
        if not rows:
            continue
        hdr, mapping, _hits = file_ingest.find_header(rows, NEWPART_HEADERS)
        if hdr is None or "part_code" not in mapping:
            continue
        code_idx = mapping["part_code"]
        name_idx = mapping.get("part_name")
        month_idx = mapping.get("list_month")
        for raw in rows[hdr + 1:]:
            if not raw:
                continue
            code = ""
            if code_idx < len(raw) and raw[code_idx] is not None:
                code = str(raw[code_idx]).strip()
            if not code or code in ("合计", "小计"):
                continue
            name = ""
            if name_idx is not None and name_idx < len(raw) and raw[name_idx] is not None:
                name = str(raw[name_idx]).strip()
            raw_month = raw[month_idx] if month_idx is not None and month_idx < len(raw) else None
            rows_by_code[code] = (code, name, normalize_month(raw_month, None))
    if not rows_by_code:
        wanted = "、".join(NEWPART_HEADERS["part_code"])
        raise ValueError("没读到新品明细行：请确认表头含「%s」，且至少有一行数据" % wanted)

    fallback = (
        normalize_month(month, None)
        or (meta(conn, "export_date") or "")[:7]
        or date.today().strftime("%Y-%m")
    )
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    imported = [
        (code, name, imp_month or fallback, stamp)
        for code, name, imp_month in rows_by_code.values()
    ]
    all_months = sorted({row[2] for row in imported})
    meta_rows = [
        ("newpart_month", all_months[-1]),
        ("newpart_months", ",".join(all_months)),
        ("newpart_count", str(len(imported))),
        ("newpart_imported_at", stamp),
        ("newpart_source_name", source_name or os.path.basename(path)),
    ]
    with db.transaction(conn):
        conn.execute("DELETE FROM pms_newpart")
        conn.executemany(
            "INSERT OR REPLACE INTO pms_newpart (part_code, part_name, list_month, updated_at) "
            "VALUES (?, ?, ?, ?)",
            imported,
        )
        # 直接写 pms_meta：set_meta() 会先 ensure_schema()，而 executescript() 会隐式
        # 提交当前事务，meta 就不再和清单替换同生共死了。
        conn.executemany("INSERT OR REPLACE INTO pms_meta (k, v) VALUES (?, ?)", meta_rows)
    return {
        "count": len(imported),
        "list_month": all_months[-1],
        "list_months": all_months,
        "imported_at": stamp,
    }


def newpart_status(conn):
    """当前库里的新品清单：条数 / 清单月份 / 最近导入时间。"""
    # 不调 ensure_schema：summary() 是只读接口，跑 9 条 DDL 会去抢写锁。
    # 调用方（metrics.summary）已通过 ensure_view 建好表。
    row = conn.execute(
        "SELECT COUNT(*) AS c, MAX(list_month) AS month FROM pms_newpart"
    ).fetchone()
    months = [
        r["list_month"]
        for r in conn.execute(
            "SELECT DISTINCT list_month FROM pms_newpart "
            "WHERE list_month IS NOT NULL AND TRIM(list_month) <> '' ORDER BY list_month"
        ).fetchall()
    ]
    count = int(row["c"] or 0) if row else 0
    list_month = (
        (row["month"] if row and row["month"] else "")
        or meta(conn, "newpart_month")
        or None
    )
    return {
        "count": count,
        "list_month": list_month,
        "list_months": months,
        "imported_at": meta(conn, "newpart_imported_at") or None,
    }


def _stamp(path):
    """文件指纹：mtime+size。用来判断「有没有新的导出」，避免无谓重灌。"""
    try:
        return "%d|%d" % (int(os.path.getmtime(path)), os.path.getsize(path))
    except OSError:
        return ""


def scan(conn, config, force=False, src_db=None, warehouse_code=None, upload_path=None, export_date=None):
    """检查是否有更新的导出，有则按 warehouse_code 分区重灌。返回状态 dict。"""
    ensure_schema(conn)
    seed_dimensions(conn, src_db)
    wh_code = str(warehouse_code or DEFAULT_WAREHOUSE).strip() or DEFAULT_WAREHOUSE
    if upload_path:
        picked = {
            "export_date": export_date or biz_today(config).isoformat(),
            "path": upload_path,
            "source": "upload",
            "kind": "upload",
        }
    else:
        picked = discover_source(config)
    if not picked:
        return {
            "skipped": True,
            "reason": "未找到派单监控表（Z 盘当天文件夹或本机上传）",
            "export_date": None,
            "warehouse_code": wh_code,
            "changed": False,
        }
    exp_date, path = picked["export_date"], picked["path"]
    stamp = _stamp(path)
    stamp_key = "source_stamp:" + wh_code
    changed = stamp != meta(conn, stamp_key, meta(conn, "source_stamp", ""))
    current = meta(conn, "export_date:" + wh_code, meta(conn, "export_date"))
    if not force and not changed and current == exp_date and meta(conn, "line_count:" + wh_code, meta(conn, "line_count", "0")) != "0":
        return {"skipped": True, "reason": "已是最新", "export_date": exp_date, "warehouse_code": wh_code, "changed": False}
    started = datetime.now()
    try:
        total = load_file(conn, path, exp_date, warehouse_code=wh_code)
    except Exception as exc:  # noqa: BLE001
        set_meta(conn, "last_error", "%s: %s" % (type(exc).__name__, exc))
        raise
    seconds = (datetime.now() - started).total_seconds()
    set_meta(conn, "last_error", "")
    set_meta(conn, "source_stamp", stamp)
    set_meta(conn, stamp_key, stamp)
    set_meta(conn, "source_kind", "upload" if picked["source"] == "upload" else "z")
    return {
        "skipped": False,
        "changed": changed,
        "export_date": exp_date,
        "warehouse_code": wh_code,
        "path": path,
        "source": picked["source"],
        "kind": picked["kind"],
        "lines": total,
        "seconds": round(seconds, 1),
    }


MIN_SCAN_GAP_SEC = 600


def maybe_scan(conn, config, src_db=None):
    """后台线程调用：距上次检查不足 10 分钟就跳过，避免频繁扫网络盘。"""
    ensure_schema(conn)
    last = meta(conn, "checked_at")
    if last:
        try:
            gap = (datetime.now() - datetime.strptime(last, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except ValueError:
            gap = MIN_SCAN_GAP_SEC + 1
        if gap < MIN_SCAN_GAP_SEC:
            return {"skipped": True, "reason": "未到检查间隔"}
    set_meta(conn, "checked_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return scan(conn, config, src_db=src_db)
