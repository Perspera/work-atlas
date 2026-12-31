# -*- coding: utf-8 -*-
"""PMS 指标日汇总（agg_pms_daily_wh_dealer）与 summary 快路径。

v_pms_calc 每次查询都要对 pms_line 做品牌/新品/负责人映射与多组 CASE 计算，
summary 一次请求会扫 6 遍视图（91k 行约 2.2s）。这里把同一窗口内可加的指标
按 (warehouse_code, submit_date, brand_group, owner_name, satisfy_mode, dealer_code)
预聚合；pms_line/新品清单/负责人映射变化（签名变化）时整体重建一次，之后
summary 的品牌合计、日趋势、负责人、满足方式、质量检查全部读汇总桶。

安全兜底：汇总表缺失、签名不可算或重建失败时 ensure() 返回 False，调用方
回退原始 v_pms_calc 查询；任何情况下口径不变。
"""
from backend.core import db

TABLE = "agg_pms_daily_wh_dealer"
SIG_KEY = "agg_pms_daily_wh_dealer_sig"


def _has_table(conn, name):
    try:
        return bool(
            conn.execute(
                "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
        )
    except Exception:  # noqa: BLE001
        return False


def _signature(conn):
    """轻量签名：pms_line 行数/最大 rowid + 采集时间 + 维表版本。"""
    try:
        line_row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(rowid), 0) AS m FROM main.pms_line"
        ).fetchone()
        parts = ["line:%s:%s" % (line_row[0], line_row[1])]
        try:
            metas = conn.execute(
                "SELECT k, v FROM main.pms_meta WHERE k LIKE 'loaded_at%' OR k='view_version' ORDER BY k"
            ).fetchall()
            parts.append("meta:" + ",".join("%s=%s" % (r[0], r[1]) for r in metas))
        except Exception:  # noqa: BLE001
            parts.append("meta:")
        for table in ("pms_newpart", "pms_dealer_owner"):
            try:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM main.%s" % table
                ).fetchone()
                parts.append("%s:%s:%s" % (table, row[0], row[1]))
            except Exception:  # noqa: BLE001
                parts.append("%s:-" % table)
        return "|".join(parts)
    except Exception:  # noqa: BLE001
        return None


def _run_rebuild(conn, signature):
    from backend.domain import metrics

    conn.execute("DELETE FROM main.%s" % TABLE)
    conn.execute(
        """
        INSERT INTO main.%s(
          warehouse_code, submit_date, brand_group, owner_name, satisfy_mode, dealer_code,
          lines, e_denom, f_hit, g_denom, h_hit, i_denom, j_hit,
          amount, days_sum, days_cnt,
          q01, q02, q03, q04, q05, q06, q07
        )
        SELECT warehouse_code,
               submit_date,
               brand_group,
               owner_name,
               COALESCE(NULLIF(TRIM(satisfy_mode), ''), '(空)'),
               COALESCE(dealer_code, ''),
               COUNT(*),
               SUM(e_denom), SUM(f_hit), SUM(g_denom), SUM(h_hit), SUM(i_denom), SUM(j_hit),
               COALESCE(SUM(amount), 0), COALESCE(SUM(days_to_sale), 0), COUNT(days_to_sale),
               SUM(CASE WHEN qty IS NOT NULL AND satisfy_qty IS NOT NULL AND qty <> satisfy_qty
                        THEN 1 ELSE 0 END),
               SUM(mode_blank),
               SUM(CASE WHEN TRIM(COALESCE(is_satisfied, '')) = '已关闭' THEN 1 ELSE 0 END),
               SUM(CASE WHEN TRIM(COALESCE(satisfy_mode, '')) IN %s THEN 1 ELSE 0 END),
               SUM(CASE WHEN owner_name = '未分配' THEN 1 ELSE 0 END),
               SUM(CASE WHEN COALESCE(TRIM(lc), '') IN ('O', 'T')
                          OR COALESCE(TRIM(is_controlled), '') = '是' THEN 1 ELSE 0 END),
               SUM(CASE WHEN days_to_sale IS NULL AND e_denom = 1 THEN 1 ELSE 0 END)
        FROM v_pms_calc
        GROUP BY 1, 2, 3, 4, 5, 6
        """ % (TABLE, metrics.CENTRAL_SQL)
    )
    conn.execute(
        "INSERT INTO main.pms_meta(k, v) VALUES(?, ?) "
        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (SIG_KEY, signature),
    )


def ensure(conn):
    """确保汇总表与当前 pms_line/维表一致；可用返回 True，否则 False。"""
    if not _has_table(conn, TABLE):
        return False
    signature = _signature(conn)
    if signature is None:
        return False
    try:
        row = conn.execute(
            "SELECT v FROM main.pms_meta WHERE k = ?", (SIG_KEY,)
        ).fetchone()
        if row is not None and str(row[0] or "") == signature:
            return True
        if getattr(conn, "in_transaction", False):
            _run_rebuild(conn, signature)
        else:
            with db.transaction(conn):
                _run_rebuild(conn, signature)
        return True
    except Exception:  # noqa: BLE001 - 汇总失败回退明细视图
        return False


def _wh_clause(warehouse_codes):
    from backend.domain import metrics

    return metrics._wh_clause(warehouse_codes)


def _wh_and(warehouse_codes):
    clause, params = _wh_clause(warehouse_codes)
    return ((" AND " + clause) if clause else ""), params


def brand_totals(conn, start, end, mature_until, warehouse_codes=None):
    wh_sql, wh_params = _wh_and(warehouse_codes)
    return conn.execute(
        "SELECT brand_group, "
        "COALESCE(SUM(e_denom), 0) AS e_denom, COALESCE(SUM(f_hit), 0) AS f_hit, "
        "COALESCE(SUM(g_denom), 0) AS g_denom, COALESCE(SUM(h_hit), 0) AS h_hit, "
        "COALESCE(SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END), 0) AS i_denom, "
        "COALESCE(SUM(CASE WHEN submit_date <= ? THEN j_hit ELSE 0 END), 0) AS j_hit "
        "FROM main.%s WHERE submit_date >= ? AND submit_date <= ?%s "
        "GROUP BY brand_group" % (TABLE, wh_sql),
        [mature_until, mature_until, start, end] + wh_params,
    ).fetchall()


def total_lines(conn, start, end, warehouse_codes=None):
    wh_sql, wh_params = _wh_and(warehouse_codes)
    row = conn.execute(
        "SELECT COALESCE(SUM(lines), 0) AS c FROM main.%s "
        "WHERE submit_date >= ? AND submit_date <= ?%s" % (TABLE, wh_sql),
        [start, end] + wh_params,
    ).fetchone()
    return row[0] if row is not None else 0


def daily_rows(conn, start, end, mature_until, warehouse_codes=None):
    wh_sql, wh_params = _wh_and(warehouse_codes)
    return conn.execute(
        """
        SELECT submit_date,
               SUM(CASE WHEN brand_group = '品牌事业部' THEN e_denom ELSE 0 END) AS hq_e,
               SUM(CASE WHEN brand_group = '品牌事业部' THEN f_hit ELSE 0 END) AS hq_f,
               SUM(CASE WHEN brand_group = '凯程汽车' THEN e_denom ELSE 0 END) AS kc_e,
               SUM(CASE WHEN brand_group = '凯程汽车' THEN f_hit ELSE 0 END) AS kc_f,
               COALESCE(SUM(g_denom), 0) AS new_g, COALESCE(SUM(h_hit), 0) AS new_h,
               COALESCE(SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END), 0) AS bo_i,
               COALESCE(SUM(CASE WHEN submit_date <= ? THEN j_hit ELSE 0 END), 0) AS bo_j,
               COALESCE(SUM(i_denom), 0) AS bo_i_all,
               COALESCE(SUM(j_hit), 0) AS bo_j_all,
               COALESCE(SUM(lines), 0) AS lines
        FROM main.%s
        WHERE submit_date >= ? AND submit_date <= ?%s
        GROUP BY submit_date ORDER BY submit_date
        """ % (TABLE, wh_sql),
        [mature_until, mature_until, start, end] + wh_params,
    ).fetchall()


def owners_rows(conn, start, end, mature_until, warehouse_codes=None):
    wh_sql, wh_params = _wh_and(warehouse_codes)
    return conn.execute(
        """
        SELECT owner_name AS owner,
               COALESCE(SUM(e_denom), 0) AS e_denom, COALESCE(SUM(f_hit), 0) AS f_hit,
               COALESCE(SUM(g_denom), 0) AS new_denom, COALESCE(SUM(h_hit), 0) AS new_hit,
               COALESCE(SUM(CASE WHEN submit_date <= ? THEN i_denom ELSE 0 END), 0) AS bo_denom,
               COALESCE(SUM(CASE WHEN submit_date <= ? THEN j_hit ELSE 0 END), 0) AS bo_hit,
               COALESCE(SUM(lines), 0) AS lines
        FROM main.%s
        WHERE submit_date >= ? AND submit_date <= ?%s
        GROUP BY owner_name
        ORDER BY e_denom DESC
        """ % (TABLE, wh_sql),
        [mature_until, mature_until, start, end] + wh_params,
    ).fetchall()


def modes_rows(conn, start, end, warehouse_codes=None):
    wh_sql, wh_params = _wh_and(warehouse_codes)
    return conn.execute(
        """
        SELECT satisfy_mode AS mode,
               COALESCE(SUM(lines), 0) AS lines,
               COALESCE(SUM(e_denom), 0) AS denom,
               COALESCE(SUM(f_hit), 0) AS hit,
               COALESCE(SUM(amount), 0) AS amount
        FROM main.%s
        WHERE submit_date >= ? AND submit_date <= ?%s
        GROUP BY 1 ORDER BY lines DESC
        """ % (TABLE, wh_sql),
        [start, end] + wh_params,
    ).fetchall()


def quality_counts(conn, start, end, warehouse_codes=None):
    wh_sql, wh_params = _wh_and(warehouse_codes)
    row = conn.execute(
        "SELECT COALESCE(SUM(q01), 0) AS q01, COALESCE(SUM(q02), 0) AS q02, "
        "COALESCE(SUM(q03), 0) AS q03, COALESCE(SUM(q04), 0) AS q04, "
        "COALESCE(SUM(q05), 0) AS q05, COALESCE(SUM(q06), 0) AS q06, "
        "COALESCE(SUM(q07), 0) AS q07 "
        "FROM main.%s WHERE submit_date >= ? AND submit_date <= ?%s" % (TABLE, wh_sql),
        [start, end] + wh_params,
    ).fetchone()
    return {key: int(row[key] or 0) for key in ("q01", "q02", "q03", "q04", "q05", "q06", "q07")}
