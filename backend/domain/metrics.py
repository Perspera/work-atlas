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
  LEFT JOIN pms_dealer_owner d ON d.dealer_code = l.dealer_code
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


def data_date(conn):
    """数据日 = 最近一次导出的日期（用户明确：不额外做 T+1 硬规则）。"""
    ensure_view(conn)
    row = conn.execute("SELECT MAX(export_date) AS d FROM pms_line").fetchone()
    return row["d"] if row and row["d"] else None


# ------------------------------------------------------------------ 聚合

def daily(conn, start, end, mature_until):
    """按提交日期一行，三段指标全在里面。

    BO 有两套口径：bo_i/bo_j 只统计成熟窗口内的提交日（卡片与合计行用），
    bo_i_all/bo_j_all 不过滤（未成熟日展示用，不进卡片）。
    """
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
        WHERE submit_date >= ? AND submit_date <= ?
        GROUP BY submit_date ORDER BY submit_date
        """,
        (mature_until, mature_until, start, end),
    ).fetchall()
    return [dict(r) for r in rows]


def owners(conn, start, end, mature_until):
    rows = conn.execute(
        """
        SELECT owner_name AS owner,
               SUM(e_denom) AS e_denom, SUM(f_hit) AS f_hit,
               SUM(g_denom) AS new_denom, SUM(h_hit) AS new_hit,
               SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END) AS bo_denom,
               SUM(CASE WHEN submit_date <= ? THEN j_hit   ELSE 0 END) AS bo_hit,
               COUNT(*) AS lines
        FROM v_pms_calc
        WHERE submit_date >= ? AND submit_date <= ?
        GROUP BY owner_name
        ORDER BY e_denom DESC
        """,
        (mature_until, mature_until, start, end),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["rate"] = _rate(_i(r["f_hit"]), _i(r["e_denom"]))
        item["new_rate"] = _rate(_i(r["new_hit"]), _i(r["new_denom"]))
        item["bo_rate"] = _rate(_i(r["bo_hit"]), _i(r["bo_denom"]))
        out.append(item)
    return out


def modes(conn, start, end):
    rows = conn.execute(
        """
        SELECT COALESCE(NULLIF(TRIM(satisfy_mode),''),'(空)') AS mode,
               COUNT(*) AS lines, SUM(e_denom) AS denom, SUM(f_hit) AS hit,
               SUM(amount) AS amount
        FROM v_pms_calc
        WHERE submit_date >= ? AND submit_date <= ?
        GROUP BY 1 ORDER BY lines DESC
        """,
        (start, end),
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


def quality(conn, start, end):
    # 每项质量检查原来各跑一条 COUNT，等于对 v_pms_calc 做 7 次全窗口扫描；
    # 合成一次 SUM(CASE) 扫描后，页面首屏的 summary 从 ~620ms 降到 1/3 左右。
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
        " FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?",
        (start, end),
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
                    "SELECT COUNT(*) AS c FROM pms_line WHERE submit_date > ?", (end,)
                ).fetchone()["c"]
            ),
            "note": "导出里混进了未来日期的行（时区/补录），已于窗口外不参与统计",
            "level": "WARN",
        },
    ]


def summary(conn, config=None):
    ensure_view(conn)
    day = data_date(conn)
    if not day:
        return {
            "ready": False,
            "message": "还没有采集到 PMS 导出，请确认 config.json 的 pms_root，或点「重新采集」。",
        }
    start, end = month_bounds(day)
    mature_until = shift_day(day, -MATURE_DAYS)

    rows = conn.execute(
        """
        SELECT brand_group,
               SUM(e_denom) AS e_denom, SUM(f_hit) AS f_hit,
               SUM(g_denom) AS g_denom, SUM(h_hit) AS h_hit,
               SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END) AS i_denom,
               SUM(CASE WHEN submit_date <= ? THEN j_hit   ELSE 0 END) AS j_hit
        FROM v_pms_calc
        WHERE submit_date >= ? AND submit_date <= ?
        GROUP BY brand_group
        """,
        (mature_until, mature_until, start, end),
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
    for r in daily(conn, start, end, mature_until):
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

    total_lines = _i(
        conn.execute(
            "SELECT COUNT(*) AS c FROM v_pms_calc WHERE submit_date >= ? AND submit_date <= ?",
            (start, end),
        ).fetchone()["c"]
    )

    export_date = pms_ingest.meta(conn, "export_date")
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
        "source_file": pms_ingest.meta(conn, "source_file"),
        "pms_root": (config or {}).get("pms_root") or "",
        "loaded_at": pms_ingest.meta(conn, "loaded_at"),
        "latest_error": pms_ingest.meta(conn, "last_error"),
        "mature_until": mature_until,
        "line_count": _i(
            conn.execute("SELECT COUNT(*) AS c FROM pms_line").fetchone()["c"]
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
        "owners": owners(conn, start, end, mature_until),
        "modes": modes(conn, start, end),
        "quality": quality(conn, start, end),
    }


def line_page(conn, start, end, owner=None, brand=None, only_miss=False, page=1, size=50):
    ensure_view(conn)
    where = ["submit_date >= ?", "submit_date <= ?"]
    params = [start, end]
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
        "SELECT submit_date, order_no, dealer_name, owner_name, part_code, part_name, "
        "order_type, satisfy_mode, satisfy_qty, qty, days_to_sale, brand_group, is_new, "
        "f_hit, h_hit "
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


def _write_daily_snapshot(conn, export_date):
    """把当期汇总写进 pms_metric_daily。

    pms_line 每次整表替换，历史指标只能从这里回溯，所以入库成功就必须落一份快照。
    """
    if not export_date:
        return
    ensure_view(conn)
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
        WHERE submit_date >= ? AND submit_date <= ?
        GROUP BY brand_group
        """,
        (mature_until, mature_until, start, end),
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
    conn.executemany(
        "INSERT OR REPLACE INTO pms_metric_daily "
        "(stat_month, stat_date, metric, denom, numer) VALUES (?,?,?,?,?)",
        [
            (export_date[:7], export_date, metric, denom, numer)
            for metric, (denom, numer) in snap.items()
        ],
    )


def scan(conn, config, force=False):
    """采集一次（供接口与后台线程共用）。"""
    report = pms_ingest.scan(conn, config, force=force, src_db=_src_db())
    if not report.get("skipped"):
        _write_daily_snapshot(conn, report.get("export_date"))
    return report


def maybe_scan(conn, config):
    """后台线程调用，自带 10 分钟节流，避免频繁扫网络盘。"""
    report = pms_ingest.maybe_scan(conn, config, src_db=_src_db())
    if not report.get("skipped"):
        _write_daily_snapshot(conn, report.get("export_date"))
    return report
