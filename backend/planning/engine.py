# -*- coding: utf-8 -*-
"""分仓调拨计划的计算引擎（v1：华南 AWH03 复刻口径 + 新口径）。

计算只发生在后台线程里；本模块不碰 HTTP，也不改现有业务表。
输入全部来自 plan_source 指向的 xlsx，输出写入 plan_line。
"""
import json
import math
import os
import sqlite3
import calendar
from collections import defaultdict

from backend.core import db
from backend.planning import parsers, schema, sources
from backend.planning.common import zero_reason

WEIGHTS = (1, 2, 3, 4, 5, 6)
MONTHS = 6
NATIONAL_MONTHS = 3
#: 月度面板解析口径版本。改订单过滤/单据类型等会影响历史销量的规则时必须递增，
#: 否则已有缓存会被 ensure_sales_panel 当成可用而不再重算历史文件。
PANEL_VERSION = 3

#: 当前分析表只有这 6 个仓；西北分仓按 A8 暂不进分析表。
#: 与 schema.ANALYSIS_WAREHOUSES 同源，避免两处各写一份。
ANALYSIS_WAREHOUSES = {code for code, _region in schema.ANALYSIS_WAREHOUSES}


class PlanError(ValueError):
    """计算前置条件不满足（缺源文件/缺月度面板/缺编码）。"""


def months_before(period, count):
    """period=YYYY-MM，返回 count 个完整月份（最早在前，不含 period 本身）。"""
    year, month = [int(item) for item in str(period).split("-")[:2]]
    result = []
    for _ in range(count):
        month -= 1
        if month == 0:
            month = 12
            year -= 1
        result.append("%04d-%02d" % (year, month))
    return list(reversed(result))


def ceil_div(value, step):
    if step is None or step <= 0:
        return 0.0
    return int(math.ceil(value / step - 1e-9) * step)


def round_up(value):
    return math.ceil(value - 1e-9)


def _chunks(items, size=1000):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def write_plan_lines_chunked(conn, run_id, insert_sql, lines, chunk_size=3000, pause=0.01):
    """分片短事务写回 plan_line：每 3000 行提交一次并短暂让出写锁。

    单事务插入几万行会长时间占住 SQLite 写锁，导致在线看板/波次登记报
    database is locked；分片后写锁窗口控制在几十毫秒，批间 sleep 让主业务
    轻量写请求插队。清旧行单独一个短事务，随后逐批 INSERT。
    """
    import time as _time

    with db.transaction(conn):
        conn.execute("DELETE FROM plan_line WHERE run_id=?", (run_id,))
    for chunk in _chunks(lines, chunk_size):
        with db.transaction(conn):
            conn.executemany(insert_sql, chunk)
        if pause:
            _time.sleep(pause)


def _progress(callback, pct, message=""):
    if callback:
        callback(int(pct), message)


# ---------------------------------------------------------------- 读取
def load_cache(conn, warehouse=""):
    """把主数据/价格/替代关系/不做调拨/参数读进内存。

    参数走 schema.effective_params（代码默认 -> 全局 -> 单仓覆盖）。原先直接
    `SELECT key,value FROM plan_param` 不带 scope 过滤，任意一个单仓覆盖行都会
    污染全局，V1.5/V2 的参数口径因此不可控。
    """
    master = {}
    for row in conn.execute("SELECT * FROM plan_part"):
        master[row["part_code"]] = dict(row)

    price = {}
    for row in conn.execute("SELECT * FROM plan_price"):
        price[row["part_code"]] = dict(row)

    sub_by_new = {}
    for row in conn.execute(
        "SELECT old_code, new_code, monthly_avg, purchase_count, status "
        "FROM plan_substitution ORDER BY old_code"
    ):
        item = dict(row)
        # 同一新编码多条替代关系时，取月均销量最高的一条，避免低估需求。
        current = sub_by_new.get(item["new_code"])
        if current is None or item["monthly_avg"] > current["monthly_avg"]:
            sub_by_new[item["new_code"]] = item

    no_transfer = set()
    for row in conn.execute("SELECT part_code FROM plan_no_transfer"):
        no_transfer.add(row["part_code"])
    derived_count = len(no_transfer)
    manual = set()
    for row in conn.execute("SELECT part_code FROM plan_no_transfer_manual WHERE active=1"):
        manual.add(row["part_code"])
    no_transfer |= manual

    params = schema.effective_params(conn, warehouse)
    warehouses = [dict(row) for row in conn.execute("SELECT * FROM plan_warehouse ORDER BY sort, code")]
    return {
        "master": master,
        "price": price,
        "sub_by_new": sub_by_new,
        "no_transfer": no_transfer,
        "derived_no_transfer": derived_count,
        "manual_no_transfer": manual,
        "params": params,
        "warehouses": warehouses,
    }


def run_sources(conn, run_id):
    rows = conn.execute(
        "SELECT rs.kind, s.path, s.id, s.rows, s.uploaded_at "
        "FROM plan_run_source rs JOIN plan_source s ON s.id=rs.source_id "
        "WHERE rs.run_id=?",
        (run_id,),
    ).fetchall()
    return {row["kind"]: dict(row) for row in rows}


def _require(paths, kind):
    item = paths.get(kind)
    if not item or not item.get("path") or not os.path.exists(item["path"]):
        raise PlanError("缺少源文件：%s" % sources.KINDS.get(kind, kind))
    return item["path"]


# ---------------------------------------------------------------- 不做调拨
def refresh_master(conn, path):
    data = parsers.parse_master(path)
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_part")
        conn.executemany(
            "INSERT INTO plan_part(part_code, part_name, wrap_snp, transfer_snp, volume, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            [
                (code, item["part_name"], item["wrap_snp"], item["transfer_snp"], item["volume"], stamp)
                for code, item in data.items()
            ],
        )
    return {"parts": len(data)}


def refresh_price(conn, path):
    data, dup = parsers.parse_price(path)
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_price")
        conn.executemany(
            "INSERT INTO plan_price(part_code, part_name, price, sales_status, updated_at) "
            "VALUES(?,?,?,?,?)",
            [
                (code, item["part_name"], item["price"], item["sales_status"], stamp)
                for code, item in data.items()
            ],
        )
    return {"parts": len(data), "duplicates": dup}


def refresh_substitution(conn, path):
    data = parsers.parse_substitution(path)
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_substitution")
        conn.executemany(
            "INSERT INTO plan_substitution(old_code, new_code, monthly_avg, purchase_count, status, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            [
                (item["old_code"], item["new_code"], item["monthly_avg"],
                 item["purchase_count"], item["status"], stamp)
                for item in data.values()
            ],
        )
    return {"pairs": len(data)}


def refresh_no_transfer(conn, supply_path, price_path):
    """重算派生“不做调拨清单”：供应(状态≠停用) ∪ 价格(销售状态 否/空)。

    手工清单在 plan_no_transfer_manual，单独保留，不在这里重建。
    """
    supply, supply_rows = parsers.parse_supply(supply_path)
    price, price_dup = parsers.parse_price(price_path)
    derived = {}
    for code, item in supply.items():
        if parsers.supply_is_no_transfer(item):
            derived[code] = {"part_name": item.get("part_name") or "", "sources": "supply"}
    price_hit = 0
    for code, item in price.items():
        if item.get("sales_status") in ("否", ""):
            price_hit += 1
            current = derived.get(code)
            if current is None:
                derived[code] = {"part_name": item.get("part_name") or "", "sources": "price"}
            else:
                current["sources"] = "supply,price"
    hidden = set()
    try:
        hidden = {
            row["part_code"]
            for row in conn.execute("SELECT part_code FROM plan_no_transfer_hidden")
        }
    except sqlite3.OperationalError:
        # 旧库尚未建 hidden 表时由 ensure_schema 补建；这里不阻断刷新。
        hidden = set()
    if hidden:
        derived = {code: item for code, item in derived.items() if code not in hidden}
    stamp = db.now_str()
    with db.transaction(conn):
        conn.execute("DELETE FROM plan_no_transfer")
        conn.executemany(
            "INSERT INTO plan_no_transfer(part_code, part_name, sources, updated_at) VALUES(?,?,?,?)",
            [(code, item["part_name"], item["sources"], stamp) for code, item in derived.items()],
        )
        # 供应信息的 L/T（月）落到零件级提前期，默认 30 天；0/空按 30 天兜底。
        lead_rows = []
        for code, item in supply.items():
            lead = item.get("lead_months")
            days = float(lead) * 30.0 if lead and float(lead) > 0 else 30.0
            lead_rows.append((code, item.get("part_name") or "", days, stamp))
        conn.executemany(
            "INSERT INTO plan_part(part_code, part_name, lead_time_days, updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(part_code) DO UPDATE SET "
            "lead_time_days=excluded.lead_time_days, "
            "part_name=CASE WHEN excluded.part_name<>'' THEN excluded.part_name ELSE plan_part.part_name END, "
            "updated_at=excluded.updated_at",
            lead_rows,
        )
    return {
        "supply_rows": supply_rows,
        "price_rows": len(price),
        "price_dup": price_dup,
        "supply_parts": len(supply),
        "price_hit": price_hit,
        "total": len(derived),
    }


# ---------------------------------------------------------------- 月度面板
def _panel_months(conn, warehouse):
    rows = conn.execute(
        "SELECT DISTINCT month FROM plan_sales_month WHERE warehouse=?", (warehouse,)
    ).fetchall()
    return {row["month"] for row in rows}


def ensure_sales_panel(conn, config, months, warehouse, progress=None):
    """把历史订单池文件夹聚合成 plan_sales_month / plan_national_month。

    17 个文件只解析一次；后续计算直接读表。历史文件不限月份，全部入库，
    供 v1.5 预测和回测使用。v2 起写入全部分仓（不只目标仓），
    这样 V2 多仓计划与 V1.5 分仓预测都能复用同一份面板。
    """
    panel_version = 0
    try:
        panel_version = int(db.get_meta(conn, "plan_panel_version") or 0)
    except (TypeError, ValueError):
        panel_version = 0
    have = _panel_months(conn, warehouse)
    through = db.get_meta(conn, "plan_sales_panel_through:%s" % warehouse) or ""
    if panel_version >= PANEL_VERSION and through and str(max(months)) <= str(through):
        return {"parsed": 0, "months": len(have), "through": through}
    root = sources.history_root(config)
    files = sources.all_history_files(config)
    if not files:
        raise PlanError("历史订单池目录没有 xlsx：%s" % root)

    stamp = db.now_str()
    parsed = 0
    total_rows = 0
    max_month = ""
    for index, path in enumerate(files):
        _progress(progress, 5 + int(70 * index / max(1, len(files))), "解析历史订单池 %s" % os.path.basename(path))
        try:
            data = parsers.parse_orders(path)
        except parsers.PlanParseError as exc:
            # 历史目录里可能混入非订单池文件；只跳过明显不是订单池的表，
            # 文件名像订单池的仍按错误抛出，避免静默漏数。
            if "订单池" in os.path.basename(path):
                raise PlanError("历史订单池解析失败：%s（%s）" % (os.path.basename(path), exc))
            continue
        except Exception as exc:  # noqa: BLE001
            raise PlanError("历史订单池解析失败：%s（%s）" % (os.path.basename(path), exc))
        total_rows += data["rows"]
        # v2：全部分仓月销量都入库，V2 多仓计划不再只依赖华南。
        wh_rows = []
        for (month, wh, code), qty in data["month_warehouse"].items():
            count = data["month_warehouse_orders"].get((month, wh, code), 0)
            wh_rows.append((wh, month, code, qty, count, stamp))
        # 全国月销量
        nat_rows = [
            (month, code, qty, data["month_all_orders"].get((month, code), 0), stamp)
            for (month, code), qty in data["month_all"].items()
        ]
        months_touched = {row[1] for row in wh_rows} | {row[0] for row in nat_rows}
        if months_touched:
            max_month = max([max_month] + list(months_touched))
        with db.transaction(conn):
            for month in months_touched:
                conn.execute("DELETE FROM plan_sales_month WHERE month=?", (month,))
                conn.execute("DELETE FROM plan_national_month WHERE month=?", (month,))
            conn.executemany(
                "INSERT OR REPLACE INTO plan_sales_month"
                "(warehouse, month, part_code, qty, order_count, updated_at) VALUES(?,?,?,?,?,?)",
                wh_rows,
            )
            conn.executemany(
                "INSERT OR REPLACE INTO plan_national_month"
                "(month, part_code, qty, order_count, updated_at) VALUES(?,?,?,?,?)",
                nat_rows,
            )
        parsed += 1
    _progress(progress, 80, "已聚合 %d 个历史文件" % parsed)
    if max_month:
        db.set_meta(conn, "plan_sales_panel_through:%s" % warehouse, max_month)
        db.set_meta(conn, "plan_panel_version", str(PANEL_VERSION))
    return {"parsed": parsed, "files": len(files), "rows": total_rows, "through": max_month}


# ---------------------------------------------------------------- 计算
def _sales_map(conn, warehouse, months):
    result = defaultdict(float)
    placeholders = ",".join("?" * len(months))
    rows = conn.execute(
        "SELECT month, part_code, qty FROM plan_sales_month "
        "WHERE warehouse=? AND month IN (%s)" % placeholders,
        tuple([warehouse] + list(months)),
    )
    for row in rows:
        result[(row["part_code"], row["month"])] = float(row["qty"] or 0)
    return result


def _national_map(conn, months):
    result = defaultdict(float)
    counts = defaultdict(int)
    placeholders = ",".join("?" * len(months))
    rows = conn.execute(
        "SELECT month, part_code, qty, order_count FROM plan_national_month "
        "WHERE month IN (%s)" % placeholders,
        tuple(months),
    )
    for row in rows:
        result[(row["part_code"], row["month"])] = float(row["qty"] or 0)
        counts[(row["part_code"], row["month"])] = int(row["order_count"] or 0)
    return result, counts


def _pack(item, mode):
    if not item:
        # 模板 AC 用 IFERROR(VLOOKUP(...),1)：主数据缺失时按 1 个/箱，不能按 0。
        return 1.0
    transfer = float(item.get("transfer_snp") or 0)
    wrap = float(item.get("wrap_snp") or 0)
    if mode == "parity":
        return wrap if wrap > 0 else 1.0
    # 新口径：调拨SNP > 翻包SNP > 1
    if transfer > 0:
        return transfer
    if wrap > 0:
        return wrap
    return 1.0




def compute_run(conn, run, config, progress=None):
    """按 plan_run.strategy 分派到具体策略。

    延迟导入：strategies 里的模块要 import engine 的共享工具，顶层导入会成环。
    """
    from backend.planning import strategies

    return strategies.dispatch(conn, run, config, progress)
