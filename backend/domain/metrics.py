# -*- coding: utf-8 -*-
"""指标监控：三个运营指标的 SQL 口径与聚合。

指标（目标值）：
- 非新品拦截率 96.5%（行级；事业部与凯程分别算，再按固定 75/25 合并）
- 新品拦截率 90.0%（行级，同样要求 采购数量 = 满足数量）
- BO 订单七天满足率 70.0%（销售时间−提交日期 > 1 天的订单里，7 天内的占比）

拦截率分子条件（复刻源表 F/H 列）：
    订单行未被剔除 且 提交→满足 ≤ 1 个自然日 且 采购数量 = 满足数量
    且 满足方式 ∈ 本地配送中心（含在途/替代件）
剔除条件（复刻源表 E/G 列）：LC ∈ {O,T}、受控件=是、已关闭、满足方式为空；
    新品另加"件号在新品清单内"，非新品反之。

BO 七天满足率（复刻源表 I/J 列）：
    分母 = 剔除 中心库库存满足（含替代件）、满足方式空、LC∈{O,T}、已关闭、
           受控件=是 之后，再要求 提交→销售 > 1 天（销售时间为空按源表 IFERROR
           语义仍进分母、永不算满足）；
    分子 = 其中 提交→销售 ≤ 7 天的。
    成熟窗口 = 提交日期 ≤ 数据日 − 7（数据日 = 最近一次导出日）。
"""

import hashlib
import os
import sqlite3
from datetime import datetime, timedelta

from backend.collect import pms_ingest

TARGET_REGULAR = 0.965
TARGET_NEW = 0.90
TARGET_BO = 0.70
WEIGHT_HQ = 0.75
WEIGHT_KC = 0.25
MATURE_DAYS = 7

LOCAL_MODES = (
    "本地配送中心库存满足",
    "本地配送中心库存满足(替代件)",
    "本地配送中心在途满足",
    "本地配送中心在途满足（替代件)",
    "本地配送中心在途满足（替代件）",
    "本地配送中心满足(替换件)",
)
CENTRAL_MODES = ("中心库库存满足", "中心库库存满足(替代件)")

LOCAL_SQL = "(" + ",".join("'%s'" % m for m in LOCAL_MODES) + ")"
CENTRAL_SQL = "(" + ",".join("'%s'" % m for m in CENTRAL_MODES) + ")"

#: 与新品/非新品无关的公共剔除项
BASE_OK = (
    "COALESCE(TRIM(lc),'') NOT IN ('O','T') "
    "AND COALESCE(TRIM(is_controlled),'') <> '是' "
    "AND COALESCE(TRIM(is_satisfied),'') <> '已关闭' "
    "AND COALESCE(TRIM(satisfy_mode),'') <> ''"
)
#: 拦截成功的公共条件（不含 e_denom/g_denom 前置）
HIT_OK = (
    "days_to_sale IS NOT NULL AND days_to_sale <= 1 "
    "AND qty IS NOT NULL AND satisfy_qty IS NOT NULL AND qty = satisfy_qty "
    "AND TRIM(COALESCE(satisfy_mode,'')) IN " + LOCAL_SQL
)
#: BO 分母的公共剔除项（政策三条 + 源表两条）
BO_BASE = (
    "COALESCE(TRIM(satisfy_mode),'') <> '' "
    "AND TRIM(COALESCE(satisfy_mode,'')) NOT IN " + CENTRAL_SQL + " "
    "AND COALESCE(TRIM(lc),'') NOT IN ('O','T') "
    "AND COALESCE(TRIM(is_controlled),'') <> '是' "
    "AND COALESCE(TRIM(is_satisfied),'') <> '已关闭'"
)

VIEW_SQL = """
-- v3: pms_dealer_owner scoped by warehouse_code
DROP VIEW IF EXISTS v_pms_calc;
CREATE VIEW v_pms_calc AS
WITH base AS (
  SELECT
    l.*,
    CASE WHEN TRIM(COALESCE(l.sale_org,'')) = '凯程'
         THEN '凯程汽车' ELSE '品牌事业部' END               AS brand_group,
    CASE WHEN n.part_code IS NOT NULL THEN 1 ELSE 0 END     AS is_new,
    CASE WHEN COALESCE(TRIM(l.satisfy_mode),'') = '' THEN 1 ELSE 0 END AS mode_blank,
    CASE WHEN COALESCE(TRIM(d.owner),'') = '' THEN '未分配' ELSE TRIM(d.owner) END AS owner_name,
    COALESCE(NULLIF(TRIM(d.region_group),''),'未分配')       AS region_group
  FROM pms_line l
  LEFT JOIN pms_newpart n ON n.part_code = l.part_code
  LEFT JOIN pms_dealer_owner d
    ON d.dealer_code = l.dealer_code AND d.warehouse_code = l.warehouse_code
),
flagged AS (
  SELECT
    base.*,
    CASE WHEN ({base_ok}) AND is_new = 0 THEN 1 ELSE 0 END AS e_denom,
    CASE WHEN ({base_ok}) AND is_new = 1 THEN 1 ELSE 0 END AS g_denom,
    CASE WHEN ({bo_base}) AND (days_to_sale IS NULL OR days_to_sale > 1)
         THEN 1 ELSE 0 END                                 AS i_denom
  FROM base
)
SELECT
  flagged.*,
  CASE WHEN e_denom = 1 AND ({hit_ok}) THEN 1 ELSE 0 END    AS f_hit,
  CASE WHEN g_denom = 1 AND ({hit_ok}) THEN 1 ELSE 0 END    AS h_hit,
  CASE WHEN i_denom = 1 AND days_to_sale IS NOT NULL AND days_to_sale <= {mature}
       THEN 1 ELSE 0 END                                   AS j_hit
FROM flagged
""".format(
    base_ok=BASE_OK,
    bo_base=BO_BASE,
    hit_ok=HIT_OK,
    mature=MATURE_DAYS,
)


_VIEW_VERSION = hashlib.sha1(VIEW_SQL.encode("utf-8")).hexdigest()[:16]


def ensure_view(conn):
    """视图只在缺失或口径变更时重建。

    读接口绝不能每次跑 DROP VIEW + CREATE VIEW：那要拿写锁，会和 load_file
    的长写事务抢锁，且 DROP 与 CREATE 之间存在视图不存在的窗口。
    """
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='view' AND name='v_pms_calc'"
    ).fetchone():
        try:
            row = conn.execute("SELECT v FROM pms_meta WHERE k='view_version'").fetchone()
        except sqlite3.Error:
            row = None
        if row and row["v"] == _VIEW_VERSION:
            return
    pms_ingest.ensure_schema(conn)
    conn.executescript(VIEW_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO pms_meta (k, v) VALUES ('view_version', ?)",
        (_VIEW_VERSION,),
    )


# ------------------------------------------------------------------ 小工具

def _f(value):
    return float(value) if value is not None else 0.0


def _i(value):
    return int(round(_f(value)))


def _rate(numer, denom):
    return (numer / denom) if denom else None


def _pp(rate, target):
    return None if rate is None else (rate - target) * 100.0


def gap_diff(numer, denom, target):
    """满足差额 = 分母×目标 − 分子。负数 = 已超额，与源表 J12 同号。"""
    return int(round(denom * target - numer)) if denom else 0


def wilson(numer, denom, z=1.96):
    """95% Wilson 区间（比例不用正态近似，小样本也能看）。"""
    if not denom:
        return None, None
    p = numer / denom
    div = 1 + z * z / denom
    center = (p + z * z / (2 * denom)) / div
    half = z * ((p * (1 - p) / denom + z * z / (4 * denom * denom)) ** 0.5) / div
    return max(0.0, center - half), min(1.0, center + half)


def shift_day(day, delta):
    return (datetime.strptime(day[:10], "%Y-%m-%d") + timedelta(days=delta)).strftime("%Y-%m-%d")


def month_bounds(day):
    return day[:7] + "-01", day


def _wh_clause(warehouse_codes):
    """把可选仓库范围转成 SQL 条件与参数：None=不限，[]=恒假，非空=按 warehouse_code 过滤。"""
    if warehouse_codes is None:
        return "", []
    if isinstance(warehouse_codes, str):
        codes = [warehouse_codes.strip()] if warehouse_codes.strip() else []
    else:
        codes = [str(c).strip() for c in warehouse_codes if str(c or "").strip()]
    if not codes:
        return "1=0", []
    if len(codes) == 1:
        return "warehouse_code = ?", [codes[0]]
    return "warehouse_code IN (%s)" % ",".join("?" for _ in codes), codes


def _wh_and(warehouse_codes):
    clause, params = _wh_clause(warehouse_codes)
    return ((" AND " + clause) if clause else ""), params


def data_date(conn, warehouse_codes=None):
    """数据日 = 最近一次导出的日期（用户明确：不额外做 T+1 硬规则）。"""
    ensure_view(conn)
    clause, params = _wh_clause(warehouse_codes)
    where = (" WHERE " + clause) if clause else ""
    row = conn.execute("SELECT MAX(export_date) AS d FROM pms_line" + where, params).fetchone()
    return row["d"] if row and row["d"] else None


# ------------------------------------------------------------------ 聚合

def daily(conn, start, end, mature_until, warehouse_codes=None):
    """按提交日期一行，三段指标全在里面。

    BO 有两套口径：bo_i/bo_j 只统计成熟窗口内的提交日（卡片与合计行用），
    bo_i_all/bo_j_all 不过滤（未成熟日展示用，不进卡片）。
    """
    from backend.domain import pms_rollup

    if pms_rollup.ensure(conn):
        try:
            return [dict(r) for r in pms_rollup.daily_rows(conn, start, end, mature_until, warehouse_codes)]
        except Exception:  # noqa: BLE001
            pass
    wh_sql, wh_params = _wh_and(warehouse_codes)
    rows = conn.execute(
        """
        SELECT submit_date,
               SUM(CASE WHEN brand_group = '品牌事业部' THEN e_denom ELSE 0 END) AS hq_e,
               SUM(CASE WHEN brand_group = '品牌事业部' THEN f_hit ELSE 0 END)   AS hq_f,
               SUM(CASE WHEN brand_group = '凯程汽车' THEN e_denom ELSE 0 END)   AS kc_e,
               SUM(CASE WHEN brand_group = '凯程汽车' THEN f_hit ELSE 0 END)     AS kc_f,
               SUM(g_denom) AS new_g, SUM(h_hit) AS new_h,
               SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END) AS bo_i,
               SUM(CASE WHEN submit_date <= ? THEN j_hit   ELSE 0 END) AS bo_j,
               SUM(i_denom) AS bo_i_all,
               SUM(j_hit)   AS bo_j_all,
               COUNT(*) AS lines
        FROM v_pms_calc
        WHERE submit_date >= ? AND submit_date <= ?""" + wh_sql + """
        GROUP BY submit_date ORDER BY submit_date
        """,
        [mature_until, mature_until, start, end] + wh_params,
    ).fetchall()
    return [dict(r) for r in rows]


def owners(conn, start, end, mature_until, warehouse_codes=None):
    from backend.domain import pms_rollup

    wh_sql, wh_params = _wh_and(warehouse_codes)
    rows = None
    if pms_rollup.ensure(conn):
        try:
            rows = pms_rollup.owners_rows(conn, start, end, mature_until, warehouse_codes)
        except Exception:  # noqa: BLE001
            rows = None
    if rows is None:
        rows = conn.execute(
            """
            SELECT owner_name AS owner,
                   SUM(e_denom) AS e_denom, SUM(f_hit) AS f_hit,
                   SUM(g_denom) AS new_denom, SUM(h_hit) AS new_hit,
                   SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END) AS bo_denom,
                   SUM(CASE WHEN submit_date <= ? THEN j_hit   ELSE 0 END) AS bo_hit,
                   COUNT(*) AS lines
            FROM v_pms_calc
            WHERE submit_date >= ? AND submit_date <= ?""" + wh_sql + """
            GROUP BY owner_name
            ORDER BY e_denom DESC
            """,
            [mature_until, mature_until, start, end] + wh_params,
        ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["rate"] = _rate(_i(r["f_hit"]), _i(r["e_denom"]))
        item["new_rate"] = _rate(_i(r["new_hit"]), _i(r["new_denom"]))
        item["bo_rate"] = _rate(_i(r["bo_hit"]), _i(r["bo_denom"]))
        out.append(item)
    return out


def modes(conn, start, end, warehouse_codes=None):
    from backend.domain import pms_rollup

    wh_sql, wh_params = _wh_and(warehouse_codes)
    rows = None
    if pms_rollup.ensure(conn):
        try:
            rows = pms_rollup.modes_rows(conn, start, end, warehouse_codes)
        except Exception:  # noqa: BLE001
            rows = None
    if rows is None:
        rows = conn.execute(
            """
            SELECT COALESCE(NULLIF(TRIM(satisfy_mode),''),'(空)') AS mode,
                   COUNT(*) AS lines, SUM(e_denom) AS denom, SUM(f_hit) AS hit,
                   SUM(amount) AS amount
            FROM v_pms_calc
            WHERE submit_date >= ? AND submit_date <= ?""" + wh_sql + """
            GROUP BY 1 ORDER BY lines DESC
            """,
            [start, end] + wh_params,
        ).fetchall()
    return [
        {
            "mode": r["mode"],
            "lines": _i(r["lines"]),
            # 拦截率的分母（仅非新品且通过公共剔除项的行），不能拿 lines 顶替
            "denom": _i(r["denom"]),
            "hit": _i(r["hit"]),
            # 采购金额合计（元），展示端换算成万元
            "amount": round(float(r["amount"] or 0), 2),
        }
        for r in rows
    ]


def quality(conn, start, end, warehouse_codes=None):
    # 每项质量检查原来各跑一条 COUNT，等于对 v_pms_calc 做 7 次全窗口扫描；
    # 合成一次 SUM(CASE) 扫描后，页面首屏的 summary 从 ~620ms 降到 1/3 左右。
    from backend.domain import pms_rollup

    wh_sql, wh_params = _wh_and(warehouse_codes)
    c = None
    if pms_rollup.ensure(conn):
        try:
            c = pms_rollup.quality_counts(conn, start, end, warehouse_codes)
        except Exception:  # noqa: BLE001
            c = None
    if c is None:
        row = conn.execute(
            "SELECT"
            " SUM(CASE WHEN qty IS NOT NULL AND satisfy_qty IS NOT NULL AND qty <> satisfy_qty"
            "          THEN 1 ELSE 0 END) AS q01,"
            " SUM(CASE WHEN mode_blank = 1 THEN 1 ELSE 0 END) AS q02,"
            " SUM(CASE WHEN TRIM(COALESCE(is_satisfied,'')) = '已关闭' THEN 1 ELSE 0 END) AS q03,"
            " SUM(CASE WHEN TRIM(COALESCE(satisfy_mode,'')) IN " + CENTRAL_SQL + " THEN 1 ELSE 0 END) AS q04,"
            " SUM(CASE WHEN owner_name = '未分配' THEN 1 ELSE 0 END) AS q05,"
            " SUM(CASE WHEN COALESCE(TRIM(lc),'') IN ('O','T')"
            "           OR COALESCE(TRIM(is_controlled),'') = '是' THEN 1 ELSE 0 END) AS q06,"
            " SUM(CASE WHEN days_to_sale IS NULL AND e_denom = 1 THEN 1 ELSE 0 END) AS q07"
            " FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?" + wh_sql,
            [start, end] + wh_params,
        ).fetchone()
        c = {key: _i(row[key]) for key in ("q01", "q02", "q03", "q04", "q05", "q06", "q07")} if row else {}

    return [
        {
            "code": "Q01",
            "name": "采购数量 ≠ 满足数量",
            "value": c.get("q01", 0),
            "note": "新品与非新品都要求数量一致才算拦截成功，这些行只算半个满足",
            "level": "INFO",
        },
        {
            "code": "Q02",
            "name": "满足方式为空",
            "value": c.get("q02", 0),
            "note": "政策第三条：不纳入评价；拦截率分母和 BO 分母都不进",
            "level": "INFO",
        },
        {
            "code": "Q03",
            "name": "经销商关闭的订单行",
            "value": c.get("q03", 0),
            "note": "政策第二条：不纳入评价",
            "level": "INFO",
        },
        {
            "code": "Q04",
            "name": "中心库满足的订单行",
            "value": c.get("q04", 0),
            "note": "政策第一条：不进 BO 七天满足率分母，但仍计入拦截率分母",
            "level": "INFO",
        },
        {
            "code": "Q05",
            "name": "未匹配负责人",
            "value": c.get("q05", 0),
            "note": "经销商负责人映射缺这条编码，负责人维度会少算",
            "level": "WARN",
        },
        {
            "code": "Q06",
            "name": "LC=O/T 或受控件",
            "value": c.get("q06", 0),
            "note": "订单已取消/受控，按源表规则整行剔除",
            "level": "INFO",
        },
        {
            "code": "Q07",
            "name": "无销售时间但有分母",
            "value": c.get("q07", 0),
            "note": "源表 IFERROR 语义：进拦截率分母但永远不算拦截成功，会压低约 0.5pp",
            "level": "WARN",
        },
        {
            "code": "Q08",
            "name": "提交日期晚于数据日",
            # 不能套 one()：它的窗口上界 end 就是数据日，加了 submit_date > end 恒为 0。
            "value": _i(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM pms_line WHERE submit_date > ?" + wh_sql,
                    [end] + wh_params,
                ).fetchone()["c"]
            ),
            "note": "导出里混进了未来日期的行（时区/补录），已于窗口外不参与统计",
            "level": "WARN",
        },
    ]


# ------------------------------------------------------------------ 本地拦截分析

#: 未拦截 SKU 的行数分档（SKU 维度：一个零件被拦了多少行）
ESCAPE_BUCKETS = (("1 行", 1, 1), ("2-3 行", 2, 3), ("4-9 行", 4, 9), ("≥10 行", 10, None))

ESCAPE_SQL = "e_denom = 1 AND f_hit = 0"


def escape_analysis(conn, warehouse_codes=None):
    """本地拦截分析页：KPI + 满足方式分布 + 未拦截 SKU/Top12 + 每日拦截率。

    口径（与指标监控同源，均来自 v_pms_calc）：
    - 分母 base = 非新品且通过公共剔除项的行（SUM(e_denom)）
    - 命中 hit = 本地拦截成功（SUM(f_hit)），未拦截 miss = e_denom=1 AND f_hit=0
    - 满足方式分布按「全部提交行」统计，未拦截图只画 miss 行
    """
    ensure_view(conn)
    day = data_date(conn, warehouse_codes=warehouse_codes)
    if not day:
        return {"ready": False, "message": "还没有采集到 PMS 导出。"}
    start, end = month_bounds(day)
    mature_until = shift_day(day, -MATURE_DAYS)
    wh_sql, wh_params = _wh_and(warehouse_codes)
    window = [start, end] + wh_params

    totals = conn.execute(
        "SELECT SUM(e_denom) AS base, SUM(f_hit) AS hit,"
        " SUM(CASE WHEN {esc} THEN 1 ELSE 0 END) AS miss,"
        " COUNT(DISTINCT CASE WHEN {esc} THEN part_code END) AS sku,"
        " COUNT(DISTINCT CASE WHEN {esc} THEN dealer_code END) AS dealers,"
        " COUNT(DISTINCT CASE WHEN {esc} THEN order_no END) AS orders"
        " FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?".format(esc=ESCAPE_SQL) + wh_sql,
        window,
    ).fetchone()
    base, hit, miss = _i(totals["base"]), _i(totals["hit"]), _i(totals["miss"])

    escape_modes = [
        {"mode": r["mode"], "rows": _i(r["rows"])}
        for r in conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(satisfy_mode),''),'(空)') AS mode, COUNT(*) AS rows"
            " FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?" + wh_sql + " AND " + ESCAPE_SQL +
            " GROUP BY 1 ORDER BY rows DESC",
            window,
        ).fetchall()
    ]

    # 一次扫描按零件聚合：分档（SKU 维度）与 TopN 都从这里来，省掉一次全表扫描
    part_rows = conn.execute(
        "SELECT part_code, MAX(part_name) AS part_name, COUNT(*) AS rows"
        " FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?" + wh_sql + " AND " + ESCAPE_SQL +
        " GROUP BY part_code",
        window,
    ).fetchall()
    bucket_skus = [0, 0, 0, 0]
    bucket_rows_sum = [0, 0, 0, 0]
    ranked = []
    for r in part_rows:
        rows = _i(r["rows"])
        idx = 0 if rows == 1 else (1 if rows <= 3 else (2 if rows <= 9 else 3))
        bucket_skus[idx] += 1
        bucket_rows_sum[idx] += rows
        ranked.append((rows, r["part_code"], r["part_name"] or r["part_code"]))
    buckets = [
        {"label": ESCAPE_BUCKETS[i][0], "skus": bucket_skus[i], "rows": bucket_rows_sum[i]}
        for i in range(len(ESCAPE_BUCKETS))
    ]
    ranked.sort(key=lambda item: (-item[0], item[1]))
    top = [{"code": code, "name": name, "rows": rows} for rows, code, name in ranked[:20]]
    top10_share = (sum(item["rows"] for item in top[:10]) / miss) if miss else None

    # 满足方式分布的分母用「全部提交行」，不能用拦截率分母 base（e_denom 只含非新品），
    # 否则各方式行数占比之和会超过 100%。未拦截占比同样以全部未拦截行为分母。
    mode_items = modes(conn, start, end, warehouse_codes=warehouse_codes)
    total_mode_lines = sum(_i(item["lines"]) for item in mode_items)
    total_mode_amount = sum(float(item["amount"] or 0) for item in mode_items)
    miss_by_mode = {item["mode"]: _i(item["rows"]) for item in escape_modes}
    total_miss = sum(_i(item["rows"]) for item in escape_modes)
    modes_out = []
    for item in mode_items:
        miss_rows = miss_by_mode.get(item["mode"], 0)
        modes_out.append(
            {
                "mode": item["mode"],
                "rows": item["lines"],
                "share": (item["lines"] / total_mode_lines) if total_mode_lines else None,
                "amount": item["amount"],
                "amount_share": (
                    (float(item["amount"] or 0) / total_mode_amount) if total_mode_amount else None
                ),
                "local": item["mode"] in LOCAL_MODES,
                "rate": _rate(item["hit"], item["denom"]),
                "miss_rows": miss_rows,
                "miss_share": (miss_rows / total_miss) if total_miss else None,
            }
        )

    daily_out = [
        {
            "date": r["submit_date"],
            "rate": _rate(_i(r["hq_f"]) + _i(r["kc_f"]), _i(r["hq_e"]) + _i(r["kc_e"])),
            "new_rate": _rate(_i(r["new_h"]), _i(r["new_g"])),
            # 折线看全部提交日的满足率（含未满 7 天的订单），不按成熟窗口过滤
            "bo_rate": _rate(_i(r["bo_j_all"]), _i(r["bo_i_all"])),
        }
        for r in daily(conn, start, end, mature_until, warehouse_codes=warehouse_codes)
    ]

    return {
        "ready": True,
        "date": day,
        "start": start,
        "end": end,
        "target_regular": TARGET_REGULAR,
        "target_new": TARGET_NEW,
        "target_bo": TARGET_BO,
        "kpi": {
            "base": base,
            "hit": hit,
            "rate": _rate(hit, base),
            "escape": miss,
            "sku": _i(totals["sku"]),
            "dealers": _i(totals["dealers"]),
            "orders": _i(totals["orders"]),
            "top10_share": top10_share,
        },
        "modes": modes_out,
        "escape_modes": escape_modes,
        "buckets": buckets,
        "top": top,
        "daily": daily_out,
    }


def summary(conn, config=None, warehouse_codes=None):
    ensure_view(conn)
    day = data_date(conn, warehouse_codes=warehouse_codes)
    if not day:
        return {
            "ready": False,
            "message": "还没有采集到 PMS 导出，请确认 config.json 的 pms_root，或点「重新采集」。",
        }
    start, end = month_bounds(day)
    mature_until = shift_day(day, -MATURE_DAYS)
    wh_sql, wh_params = _wh_and(warehouse_codes)
    wh_only_sql, wh_only_params = _wh_clause(warehouse_codes)
    wh_only_where = (" WHERE " + wh_only_sql) if wh_only_sql else ""

    from backend.domain import pms_rollup

    rows = None
    try:
        if pms_rollup.ensure(conn):
            rows = pms_rollup.brand_totals(conn, start, end, mature_until, warehouse_codes)
    except Exception:  # noqa: BLE001
        rows = None
    if rows is None:
        rows = conn.execute(
            """
            SELECT brand_group,
                   SUM(e_denom) AS e_denom, SUM(f_hit) AS f_hit,
                   SUM(g_denom) AS g_denom, SUM(h_hit) AS h_hit,
                   SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END) AS i_denom,
                   SUM(CASE WHEN submit_date <= ? THEN j_hit   ELSE 0 END) AS j_hit
            FROM v_pms_calc
            WHERE submit_date >= ? AND submit_date <= ?""" + wh_sql + """
            GROUP BY brand_group
            """,
            [mature_until, mature_until, start, end] + wh_params,
        ).fetchall()
    per_brand = {r["brand_group"]: dict(r) for r in rows}

    def pack(brand):
        d = per_brand.get(brand) or {}
        numer, denom = _i(d.get("f_hit")), _i(d.get("e_denom"))
        rate = _rate(numer, denom)
        lo, hi = wilson(numer, denom)
        return {
            "name": brand,
            "numer": numer,
            "denom": denom,
            "rate": rate,
            "gap_pp": _pp(rate, TARGET_REGULAR),
            "diff": gap_diff(numer, denom, TARGET_REGULAR),
            "ci_low": lo,
            "ci_high": hi,
        }

    hq, kc = pack("品牌事业部"), pack("凯程汽车")
    mix_rate = None
    if hq["rate"] is not None and kc["rate"] is not None:
        mix_rate = WEIGHT_HQ * hq["rate"] + WEIGHT_KC * kc["rate"]
    mix_diff = None
    mix_gap_lines = None
    if mix_rate is not None:
        # 考核口径的加权缺口（75/25 合成后还差多少），量纲是「加权行数」，不能当行数读
        mix_gap_lines = int(
            round(
                WEIGHT_HQ * gap_diff(hq["numer"], hq["denom"], TARGET_REGULAR)
                + WEIGHT_KC * gap_diff(kc["numer"], kc["denom"], TARGET_REGULAR)
            )
        )
        # 真正缺多少行：两个品牌的差额直接相加
        mix_diff = gap_diff(hq["numer"], hq["denom"], TARGET_REGULAR) + gap_diff(
            kc["numer"], kc["denom"], TARGET_REGULAR
        )

    new_numer = sum(_i(v.get("h_hit")) for v in per_brand.values())
    new_denom = sum(_i(v.get("g_denom")) for v in per_brand.values())
    bo_numer = sum(_i(v.get("j_hit")) for v in per_brand.values())
    bo_denom = sum(_i(v.get("i_denom")) for v in per_brand.values())
    new_lo, new_hi = wilson(new_numer, new_denom)
    bo_lo, bo_hi = wilson(bo_numer, bo_denom)

    # 按品牌分段的日表：BO 只统计成熟窗口内的提交日
    daily_rows = []
    for r in daily(conn, start, end, mature_until, warehouse_codes=warehouse_codes):
        hq_e, hq_f = _i(r["hq_e"]), _i(r["hq_f"])
        kc_e, kc_f = _i(r["kc_e"]), _i(r["kc_f"])
        hq_rate, kc_rate = _rate(hq_f, hq_e), _rate(kc_f, kc_e)
        mix = None
        if hq_rate is not None and kc_rate is not None:
            mix = WEIGHT_HQ * hq_rate + WEIGHT_KC * kc_rate
        daily_rows.append(
            {
                "date": r["submit_date"],
                "lines": _i(r["lines"]),
                "hq_denom": hq_e,
                "hq_numer": hq_f,
                "hq_rate": hq_rate,
                "kc_denom": kc_e,
                "kc_numer": kc_f,
                "kc_rate": kc_rate,
                "mix_rate": mix,
                "new_denom": _i(r["new_g"]),
                "new_numer": _i(r["new_h"]),
                "new_rate": _rate(_i(r["new_h"]), _i(r["new_g"])),
                "bo_denom": _i(r["bo_i"]),
                "bo_numer": _i(r["bo_j"]),
                "bo_rate": _rate(_i(r["bo_j"]), _i(r["bo_i"])),
                # 未成熟日的真实 BO 数，仅供逐日表展示，不参与卡片与合计行
                "bo_denom_all": _i(r["bo_i_all"]),
                "bo_numer_all": _i(r["bo_j_all"]),
                "mature": r["submit_date"] <= mature_until,
            }
        )

    total_lines = None
    try:
        if pms_rollup.ensure(conn):
            total_lines = _i(pms_rollup.total_lines(conn, start, end, warehouse_codes))
    except Exception:  # noqa: BLE001
        total_lines = None
    if total_lines is None:
        total_lines = _i(
            conn.execute(
                "SELECT COUNT(*) AS c FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?" + wh_sql,
                [start, end] + wh_params,
            ).fetchone()["c"]
        )

    single_wh = wh_only_params[0] if len(wh_only_params) == 1 else None
    if single_wh:
        fallback_global = single_wh == pms_ingest.DEFAULT_WAREHOUSE
        export_date = (
            pms_ingest.meta(conn, "export_date:" + single_wh)
            or (pms_ingest.meta(conn, "export_date") if fallback_global else None)
            or day
        )
        source_file = pms_ingest.meta(conn, "source_file:" + single_wh) or (
            pms_ingest.meta(conn, "source_file") if fallback_global else None
        )
        loaded_at = pms_ingest.meta(conn, "loaded_at:" + single_wh) or (
            pms_ingest.meta(conn, "loaded_at") if fallback_global else None
        )
    else:
        export_date = pms_ingest.meta(conn, "export_date") or day
        source_file = pms_ingest.meta(conn, "source_file")
        loaded_at = pms_ingest.meta(conn, "loaded_at")
    today = pms_ingest.biz_today(config).isoformat()
    list_status = pms_ingest.newpart_status(conn)
    list_stale = bool(list_status["list_month"]) and list_status["list_month"] != day[:7]

    return {
        "ready": True,
        "data_date": day,
        "today": today,
        "is_today": bool(export_date) and export_date == today,
        "month": day[:7],
        "export_date": export_date,
        "source_kind": pms_ingest.meta(conn, "source_kind") or "",
        "source_file": source_file,
        "pms_root": (config or {}).get("pms_root") or "",
        "loaded_at": loaded_at,
        "latest_error": pms_ingest.meta(conn, "last_error"),
        "mature_until": mature_until,
        "line_count": _i(
            conn.execute("SELECT COUNT(*) AS c FROM pms_line" + wh_only_where, wh_only_params).fetchone()["c"]
        ),
        "window_lines": total_lines,
        "weights": {"hq": WEIGHT_HQ, "kc": WEIGHT_KC},
        "regular": {
            "hq": hq,
            "kc": kc,
            "mix_rate": mix_rate,
            "mix_gap_pp": _pp(mix_rate, TARGET_REGULAR),
            "mix_diff": mix_diff,
            "mix_gap_lines": mix_gap_lines,
            "target": TARGET_REGULAR,
        },
        "newpart": {
            "numer": new_numer,
            "denom": new_denom,
            "rate": _rate(new_numer, new_denom),
            "target": TARGET_NEW,
            "gap_pp": _pp(_rate(new_numer, new_denom), TARGET_NEW),
            "diff": gap_diff(new_numer, new_denom, TARGET_NEW),
            "ci_low": new_lo,
            "ci_high": new_hi,
            "list_month": list_status["list_month"],
            "list_months": list_status["list_months"],
            "list_count": list_status["count"],
            "imported_at": list_status["imported_at"],
            "stale": list_stale,
        },
        "bo": {
            "numer": bo_numer,
            "denom": bo_denom,
            "rate": _rate(bo_numer, bo_denom),
            "target": TARGET_BO,
            "gap_pp": _pp(_rate(bo_numer, bo_denom), TARGET_BO),
            "diff": gap_diff(bo_numer, bo_denom, TARGET_BO),
            "ci_low": bo_lo,
            "ci_high": bo_hi,
            "mature_until": mature_until,
        },
        "daily": daily_rows,
        "owners": owners(conn, start, end, mature_until, warehouse_codes=warehouse_codes),
        "modes": modes(conn, start, end, warehouse_codes=warehouse_codes),
        "quality": quality(conn, start, end, warehouse_codes=warehouse_codes),
    }


def line_page(conn, start, end, owner=None, brand=None, only_miss=False, page=1, size=50, warehouse_codes=None):
    ensure_view(conn)
    where = ["submit_date >= ?", "submit_date <= ?"]
    params = [start, end]
    wh_clause, wh_params = _wh_clause(warehouse_codes)
    if wh_clause:
        where.append(wh_clause)
        params.extend(wh_params)
    if owner:
        where.append("owner_name = ?")
        params.append(owner)
    if brand in ("品牌事业部", "凯程汽车"):
        where.append("brand_group = ?")
        params.append(brand)
    if only_miss:
        where.append("e_denom = 1 AND f_hit = 0")
    clause = " AND ".join(where)
    total = _i(
        conn.execute("SELECT COUNT(*) AS c FROM v_pms_calc WHERE " + clause, params).fetchone()["c"]
    )
    try:
        size = max(1, min(int(size or 50), 500))
    except (TypeError, ValueError):
        size = 50
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1
    rows = conn.execute(
        "SELECT submit_date, order_no, dealer_code, dealer_name, region_group, owner_name, "
        "part_code, part_name, order_type, satisfy_mode, satisfy_qty, qty, amount, "
        "days_to_sale, brand_group, is_new, f_hit, h_hit "
        "FROM v_pms_calc WHERE " + clause +
        # line_key 兜底：同一订单号会有「部分满足」拆出的多行，排序键不唯一时翻页会重复/漏行
        " ORDER BY submit_date DESC, order_no, line_key LIMIT ? OFFSET ?",
        params + [size, (page - 1) * size],
    ).fetchall()
    return {
        "total": total,
        "page": page,
        "size": size,
        "pages": max(1, (total + size - 1) // size),
        "rows": [dict(r) for r in rows],
    }


def _src_db():
    """一期加工库已作废删除；返回 None，改由 data/seed/*.csv 初始化两个维表。"""
    return None


def compute_daily_metrics(conn, export_date, warehouse_code=None):
    """按单仓重算当期四项核心指标（供日结快照落库与 R5 对账共用）。"""
    ensure_view(conn)
    wh_code = str(warehouse_code or pms_ingest.DEFAULT_WAREHOUSE).strip() or pms_ingest.DEFAULT_WAREHOUSE
    start, end = month_bounds(export_date)
    mature_until = shift_day(export_date, -MATURE_DAYS)
    rows = conn.execute(
        """
        SELECT brand_group,
               SUM(e_denom) AS e_denom, SUM(f_hit) AS f_hit,
               SUM(g_denom) AS g_denom, SUM(h_hit) AS h_hit,
               SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END) AS i_denom,
               SUM(CASE WHEN submit_date <= ? THEN j_hit   ELSE 0 END) AS j_hit
        FROM v_pms_calc
        WHERE warehouse_code = ? AND submit_date >= ? AND submit_date <= ?
        GROUP BY brand_group
        """,
        (mature_until, mature_until, wh_code, start, end),
    ).fetchall()
    per_brand = {r["brand_group"]: dict(r) for r in rows}
    snap = {}
    for brand, key in (("品牌事业部", "hq"), ("凯程汽车", "kc")):
        d = per_brand.get(brand) or {}
        snap["regular_" + key] = (_i(d.get("e_denom")), _i(d.get("f_hit")))
    snap["newpart"] = (
        sum(_i(v.get("g_denom")) for v in per_brand.values()),
        sum(_i(v.get("h_hit")) for v in per_brand.values()),
    )
    snap["bo"] = (
        sum(_i(v.get("i_denom")) for v in per_brand.values()),
        sum(_i(v.get("j_hit")) for v in per_brand.values()),
    )
    return snap


def _write_daily_snapshot(conn, export_date, warehouse_code=None):
    """把当期分仓汇总写进 pms_metric_daily。

    pms_line 按仓库分区替换，历史指标只能从这里回溯，所以入库成功就必须落一份分仓快照。
    """
    if not export_date:
        return
    wh_code = str(warehouse_code or pms_ingest.DEFAULT_WAREHOUSE).strip() or pms_ingest.DEFAULT_WAREHOUSE
    snap = compute_daily_metrics(conn, export_date, warehouse_code=wh_code)
    conn.executemany(
        "INSERT OR REPLACE INTO pms_metric_daily "
        "(warehouse_code, stat_month, stat_date, metric, denom, numer) VALUES (?,?,?,?,?,?)",
        [
            (wh_code, export_date[:7], export_date, metric, denom, numer)
            for metric, (denom, numer) in snap.items()
        ],
    )


def scan(conn, config, force=False, warehouse_code=None, upload_path=None, export_date=None):
    """采集一次（供接口与后台线程共用）。"""
    report = pms_ingest.scan(
        conn,
        config,
        force=force,
        src_db=_src_db(),
        warehouse_code=warehouse_code,
        upload_path=upload_path,
        export_date=export_date,
    )
    if not report.get("skipped"):
        _write_daily_snapshot(
            conn,
            report.get("export_date"),
            warehouse_code=report.get("warehouse_code") or warehouse_code,
        )
    return report


def maybe_scan(conn, config):
    """后台线程调用，自带 10 分钟节流，避免频繁扫网络盘。"""
    report = pms_ingest.maybe_scan(conn, config, src_db=_src_db())
    if not report.get("skipped"):
        _write_daily_snapshot(
            conn,
            report.get("export_date"),
            warehouse_code=report.get("warehouse_code"),
        )
    return report


# ---------------------------------------------------------------- 未拦截明细汇总
ESCAPE_AMOUNT_BUCKETS = (
    ("无金额", None, None),
    ("<100 元", 0, 100),
    ("100\u2013500 元", 100, 500),
    ("500\u20132000 元", 500, 2000),
    ("\u22652000 元", 2000, None),
)


def _escape_where(start, end, owner=None, brand=None, q=None, warehouse_codes=None):
    """未拦截行的公共 WHERE：统计窗口 + ESCAPE 口径 + 可选筛选（全部参数化）。"""
    clause = ["submit_date >= ?", "submit_date <= ?", ESCAPE_SQL]
    params = [start, end]
    wh_clause, wh_params = _wh_clause(warehouse_codes)
    if wh_clause:
        clause.append(wh_clause)
        params.extend(wh_params)
    if owner:
        clause.append("owner_name = ?")
        params.append(owner)
    if brand in ("\u54c1\u724c\u4e8b\u4e1a\u90e8", "\u51ef\u7a0b\u6c7d\u8f66"):
        clause.append("brand_group = ?")
        params.append(brand)
    if q:
        like = "%" + str(q) + "%"
        clause.append(
            "(dealer_code LIKE ? OR dealer_name LIKE ? OR part_code LIKE ? OR part_name LIKE ? OR order_no LIKE ?)"
        )
        params.extend([like] * 5)
    return " AND ".join(clause), params


def _escape_top_modes(conn, column, clause, params):
    rows = conn.execute(
        "SELECT " + column + " AS k, COALESCE(NULLIF(TRIM(satisfy_mode),''),'(\u7a7a)') AS m, COUNT(*) AS c"
        " FROM v_pms_calc WHERE " + clause + " GROUP BY 1,2",
        params,
    ).fetchall()
    best = {}
    for row in rows:
        cur = best.get(row["k"])
        if cur is None or _i(row["c"]) > cur[0]:
            best[row["k"]] = (_i(row["c"]), row["m"])
    return {k: v[1] for k, v in best.items()}


def escape_groups(conn, dim, q=None, owner=None, brand=None, page=1, size=20, warehouse_codes=None):
    """未拦截行的合并汇总：经销商 / 备件编码 / 满足方式。"""
    ensure_view(conn)
    try:
        size = max(1, min(int(size or 20), 200))
    except (TypeError, ValueError):
        size = 20
    try:
        page = max(1, int(page or 1))
    except (TypeError, ValueError):
        page = 1
    day = data_date(conn, warehouse_codes=warehouse_codes)
    if not day:
        return {"dim": dim, "total": 0, "page": 1, "size": size, "pages": 1, "rows": []}
    start, end = month_bounds(day)
    clause, params = _escape_where(start, end, owner=owner, brand=brand, q=q, warehouse_codes=warehouse_codes)

    if dim == "mode":
        sql = (
            "SELECT COALESCE(NULLIF(TRIM(satisfy_mode),''),'(\u7a7a)') AS mode, COUNT(*) AS rows_,"
            " COUNT(DISTINCT part_code) AS sku, COUNT(DISTINCT dealer_code) AS dealers, SUM(amount) AS amount"
            " FROM v_pms_calc WHERE " + clause + " GROUP BY 1"
        )
        total = _i(conn.execute("SELECT COUNT(*) AS c FROM (" + sql + ")", params).fetchone()["c"])
        rows = conn.execute(sql + " ORDER BY rows_ DESC, mode LIMIT ? OFFSET ?", params + [size, (page - 1) * size]).fetchall()
        miss = _i(conn.execute("SELECT COUNT(*) AS c FROM v_pms_calc WHERE " + clause, params).fetchone()["c"])
        data = [
            {
                "mode": r["mode"],
                "rows": _i(r["rows_"]),
                "sku": _i(r["sku"]),
                "dealers": _i(r["dealers"]),
                "amount": _f(r["amount"]),
                "share": (r["rows_"] / miss) if miss else None,
            }
            for r in rows
        ]
        return {"dim": dim, "total": total, "page": page, "size": size, "pages": max(1, (total + size - 1) // size), "rows": data}

    if dim == "dealer":
        key, name_col, extra = "dealer_code", "MAX(dealer_name)", "MAX(region_group)"
        sql = (
            "SELECT dealer_code AS k, MAX(dealer_name) AS name, MAX(region_group) AS region_group,"
            " COUNT(*) AS rows_, COUNT(DISTINCT part_code) AS parts, COUNT(DISTINCT order_no) AS orders,"
            " SUM(amount) AS amount, AVG(days_to_sale) AS avg_days"
            " FROM v_pms_calc WHERE " + clause + " GROUP BY dealer_code"
        )
        total = _i(conn.execute("SELECT COUNT(*) AS c FROM (" + sql + ")", params).fetchone()["c"])
        rows = conn.execute(
            sql + " ORDER BY rows_ DESC, k LIMIT ? OFFSET ?", params + [size, (page - 1) * size]
        ).fetchall()
        top = _escape_top_modes(conn, key, clause, params)
        data = [
            {
                "dealer_code": r["k"],
                "dealer_name": r["name"] or r["k"],
                "region_group": r["region_group"],
                "rows": _i(r["rows_"]),
                "parts": _i(r["parts"]),
                "orders": _i(r["orders"]),
                "amount": _f(r["amount"]),
                "avg_days": _f(r["avg_days"]),
                "top_mode": top.get(r["k"]),
            }
            for r in rows
        ]
        return {"dim": dim, "total": total, "page": page, "size": size, "pages": max(1, (total + size - 1) // size), "rows": data}

    sql = (
        "SELECT part_code AS k, MAX(part_name) AS name, COUNT(*) AS rows_,"
        " COUNT(DISTINCT dealer_code) AS dealers, COUNT(DISTINCT order_no) AS orders,"
        " SUM(amount) AS amount, AVG(days_to_sale) AS avg_days"
        " FROM v_pms_calc WHERE " + clause + " GROUP BY part_code"
    )
    total = _i(conn.execute("SELECT COUNT(*) AS c FROM (" + sql + ")", params).fetchone()["c"])
    rows = conn.execute(
        sql + " ORDER BY rows_ DESC, k LIMIT ? OFFSET ?", params + [size, (page - 1) * size]
    ).fetchall()
    top = _escape_top_modes(conn, "part_code", clause, params)
    data = [
        {
            "part_code": r["k"],
            "part_name": r["name"] or r["k"],
            "rows": _i(r["rows_"]),
            "dealers": _i(r["dealers"]),
            "orders": _i(r["orders"]),
            "amount": _f(r["amount"]),
            "avg_days": _f(r["avg_days"]),
            "top_mode": top.get(r["k"]),
        }
        for r in rows
    ]
    return {"dim": "part", "total": total, "page": page, "size": size, "pages": max(1, (total + size - 1) // size), "rows": data}


def escape_amount(conn, q=None, owner=None, brand=None, warehouse_codes=None):
    """未拦截行的金额维度：区间分布 + 经销商/备件金额排行。"""
    ensure_view(conn)
    day = data_date(conn, warehouse_codes=warehouse_codes)
    if not day:
        return {"buckets": [], "dealer_top": [], "part_top": []}
    start, end = month_bounds(day)
    clause, params = _escape_where(start, end, owner=owner, brand=brand, q=q, warehouse_codes=warehouse_codes)
    bucket_rows = conn.execute(
        "SELECT CASE WHEN amount IS NULL THEN '\u65e0\u91d1\u989d'"
        "        WHEN amount < 100 THEN '<100 \u5143'"
        "        WHEN amount < 500 THEN '100\u2013500 \u5143'"
        "        WHEN amount < 2000 THEN '500\u20132000 \u5143'"
        "        ELSE '\u22652000 \u5143' END AS bucket,"
        " COUNT(*) AS rows_, COUNT(DISTINCT part_code) AS sku,"
        " COUNT(DISTINCT dealer_code) AS dealers, SUM(amount) AS amount"
        " FROM v_pms_calc WHERE " + clause + " GROUP BY 1",
        params,
    ).fetchall()
    by_bucket = {r["bucket"]: r for r in bucket_rows}
    buckets = []
    for label, _lo, _hi in ESCAPE_AMOUNT_BUCKETS:
        row = by_bucket.get(label)
        buckets.append(
            {
                "bucket": label,
                "rows": _i(row["rows_"]) if row else 0,
                "sku": _i(row["sku"]) if row else 0,
                "dealers": _i(row["dealers"]) if row else 0,
                "amount": _f(row["amount"]) if row else 0,
            }
        )
    dealer_top = [
        {
            "dealer_code": r["k"],
            "dealer_name": r["name"] or r["k"],
            "rows": _i(r["rows_"]),
            "amount": _f(r["amount"]),
        }
        for r in conn.execute(
            "SELECT dealer_code AS k, MAX(dealer_name) AS name, COUNT(*) AS rows_, SUM(amount) AS amount"
            " FROM v_pms_calc WHERE " + clause + " GROUP BY dealer_code"
            " HAVING SUM(amount) > 0 ORDER BY amount DESC, k LIMIT 10",
            params,
        ).fetchall()
    ]
    part_top = [
        {
            "part_code": r["k"],
            "part_name": r["name"] or r["k"],
            "rows": _i(r["rows_"]),
            "amount": _f(r["amount"]),
        }
        for r in conn.execute(
            "SELECT part_code AS k, MAX(part_name) AS name, COUNT(*) AS rows_, SUM(amount) AS amount"
            " FROM v_pms_calc WHERE " + clause + " GROUP BY part_code"
            " HAVING SUM(amount) > 0 ORDER BY amount DESC, k LIMIT 10",
            params,
        ).fetchall()
    ]
    return {"buckets": buckets, "dealer_top": dealer_top, "part_top": part_top}
