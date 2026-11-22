# -*- coding: utf-8 -*-
"""PMS 每日导出采集：派单监控表.xlsx -> pms_line 整行快照。

口径与踩坑记录见 `docs/03_指标监控接入方案_v1.0.md`，要点：

- 目录结构：``<root>/<YYYY>年/<M>月/<M>月<D>日/派单监控表.xlsx``，每天一个文件夹。
- PMS 导出的 xlsx **没有 sharedStrings**，字符串一律是 inlineStr，只处理
  ``t="s"`` 会把整表读成 None。
- 同一个 sheet 内**列名会重复**（出库时间 ×3、销售单号 ×2、销售时间 ×2），
  必须按列序号取值：销售时间取 AM（38），空了再退 AH（33）。
- ``(订单号, 备件编码, 提交日期)`` **不是唯一键**：一个订单行会被"部分满足"
  拆成多行（如数量 5 → 满足 1 本地库存 + 4 总部BO）。因此主键用整行快照
  ``line_key = sha1(...)``，绝不去重。
- ``派单监控表.xlsx`` 单表有 5 万行上限，超了会拆到 sheet_2，**两个 sheet 都要读**。
"""

import hashlib
import os
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime

from backend import paths  # noqa: F401  (保持与其它 collect 模块一致的导入面)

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

#: 销售时间有两列：AM(38) 优先，AH(33) 兜底。
SALES_TIME_FALLBACK = 33

SCHEMA = """
CREATE TABLE IF NOT EXISTS pms_line (
  line_key     TEXT PRIMARY KEY,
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

CREATE TABLE IF NOT EXISTS pms_meta (
  k TEXT PRIMARY KEY,
  v TEXT
);

-- 经销商负责人映射（初版从一期加工表导入，之后在系统里维护）
CREATE TABLE IF NOT EXISTS pms_dealer_owner (
  dealer_code  TEXT PRIMARY KEY,
  dealer_name  TEXT,
  region_group TEXT,
  owner        TEXT,
  updated_at   TEXT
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
  stat_month TEXT NOT NULL,
  stat_date  TEXT NOT NULL,
  metric     TEXT NOT NULL,
  denom      INTEGER,
  numer      INTEGER,
  PRIMARY KEY (stat_month, stat_date, metric)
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

def parse_file(path, export_date):
    """流式解析一个派单监控表.xlsx，yield dict 行。"""
    rows = 0
    for sheet, row_no, cells in iter_sheet_rows(path):
        if row_no == 0:
            continue
        order_no = (cells.get(COL["order_no"]) or "").strip()
        part_code = (cells.get(COL["part_code"]) or "").strip()
        if not order_no and not part_code:
            continue
        sales_time = _dt(cells.get(COL["sales_time"])) or _dt(
            cells.get(SALES_TIME_FALLBACK)
        )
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
        line_key = hashlib.sha1(key_src.encode("utf-8")).hexdigest()
        rows += 1
        yield {
            "line_key": line_key,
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


def pms_root(config):
    root = (config or {}).get("pms_root") or ""
    return root if root and os.path.isdir(root) else ""


def discover_latest(config):
    """返回 (export_date, file_path)，找不到返回 (None, None)。

    兼容两种落盘方式：
    1. 人工导出：``<月份>/<M>月<D>日/派单监控表.xlsx``（按文件夹名取导出日）
    2. 自动下载：``<月份>/派单监控表.xlsx``（平铺，按文件修改时间取导出日）
    """
    root = pms_root(config)
    if not root:
        return None, None
    best = None
    try:
        years = [d for d in os.listdir(root) if YEAR_DIR_RE.match(d)]
    except OSError:
        return None, None
    for ydir in years:
        y = int(YEAR_DIR_RE.match(ydir).group(1))
        ybase = os.path.join(root, ydir)
        try:
            months = [d for d in os.listdir(ybase) if MONTH_DIR_RE.match(d)]
        except OSError:
            continue
        for mdir in months:
            m = int(MONTH_DIR_RE.match(mdir).group(1))
            mbase = os.path.join(ybase, mdir)
            # 2) 平铺：自动下载器直接写到月份目录
            flat = os.path.join(mbase, TARGET_FILE)
            if os.path.isfile(flat):
                try:
                    iso = date.fromtimestamp(os.path.getmtime(flat)).isoformat()
                except (OSError, OverflowError, ValueError):
                    iso = None
                if iso and (best is None or iso >= best[0]):
                    best = (iso, flat)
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
                except ValueError:
                    continue
                if best is None or iso > best[0]:
                    best = (iso, path)
    return best if best else (None, None)


# ---------------------------------------------------------------- 入库

def ensure_schema(conn):
    conn.executescript(SCHEMA)


LINE_COLUMNS = [
    "line_key", "export_date", "sheet", "brand", "dealer_code", "dealer_name",
    "region", "sale_org", "order_no", "submit_date", "order_type", "part_code",
    "part_name", "qty", "amount", "buyer", "is_satisfied", "satisfy_mode",
    "satisfy_time", "satisfy_qty", "bo_qty", "bo_time", "close_qty",
    "close_time", "sales_time", "lc", "is_controlled", "days_to_sale",
]


def load_file(conn, path, export_date, chunk=2000):
    """整表替换：先清空 pms_line，再灌入本次导出（库内 = 最近一次导出状态）。"""
    ensure_schema(conn)
    insert = "INSERT OR REPLACE INTO pms_line (%s) VALUES (%s)" % (
        ",".join(LINE_COLUMNS),
        ",".join("?" * len(LINE_COLUMNS)),
    )
    buf = []
    total = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM pms_line")
        for row in parse_file(path, export_date):
            buf.append([row[c] for c in LINE_COLUMNS])
            if len(buf) >= chunk:
                conn.executemany(insert, buf)
                total += len(buf)
                buf = []
        if buf:
            conn.executemany(insert, buf)
            total += len(buf)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('export_date', ?)", (export_date,)
    )
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('source_file', ?)", (path,)
    )
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('line_count', ?)", (str(total),)
    )
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('loaded_at', ?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),),
    )
    return total


def meta(conn, key, default=""):
    ensure_schema(conn)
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
                        (item.get("list_month") or "2026-11").strip(),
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


def _stamp(path):
    """文件指纹：mtime+size。用来判断「有没有新的导出」，避免无谓重灌。"""
    try:
        return "%d|%d" % (int(os.path.getmtime(path)), os.path.getsize(path))
    except OSError:
        return ""


def scan(conn, config, force=False, src_db=None):
    """检查是否有更新的导出，有则整表重灌。返回状态 dict。"""
    ensure_schema(conn)
    seed_dimensions(conn, src_db)
    export_date, path = discover_latest(config)
    if not export_date:
        return {"skipped": True, "reason": "未找到 PMS 导出目录", "export_date": None, "changed": False}
    stamp = _stamp(path)
    changed = stamp != meta(conn, "source_stamp", "")
    current = meta(conn, "export_date")
    if not force and not changed and current == export_date and meta(conn, "line_count", "0") != "0":
        return {"skipped": True, "reason": "已是最新", "export_date": export_date, "changed": False}
    started = datetime.now()
    try:
        total = load_file(conn, path, export_date)
    except Exception as exc:  # noqa: BLE001
        set_meta(conn, "last_error", "%s: %s" % (type(exc).__name__, exc))
        raise
    seconds = (datetime.now() - started).total_seconds()
    set_meta(conn, "last_error", "")
    set_meta(conn, "source_stamp", stamp)
    return {
        "skipped": False,
        "changed": changed,
        "export_date": export_date,
        "path": path,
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
