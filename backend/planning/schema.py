# -*- coding: utf-8 -*-
"""分仓调拨计划的建表、种子数据与启动恢复。

原则：本模块自己 ensure_schema，不修改 backend/core/db.py 的 SCHEMA，
避免影响现有库的版本号与迁移链。
"""
import json

from backend.core import db

SCHEMA_VERSION = 1

#: 参与计划的仓库（分仓 + 总仓）。code 与源文件里的仓库名保持一致。
WAREHOUSES = [
    # code, name, kind, region, active, sort
    ("华南分仓", "华南分仓", "branch", "华南", 1, 10),
    ("华北分仓", "华北分仓", "branch", "华北", 1, 20),
    ("华东分仓", "华东分仓", "branch", "华东", 1, 30),
    ("华中分仓", "华中分仓", "branch", "华中", 1, 40),
    ("四川分仓", "四川分仓", "branch", "西南", 1, 50),
    ("云南分仓", "云南分仓", "branch", "西南", 1, 60),
    ("贵州分仓", "贵州分仓", "branch", "西南", 1, 70),
    ("重庆分仓", "重庆分仓", "branch", "西南", 1, 80),
    ("西北分仓", "西北分仓", "branch", "西北", 1, 90),
    ("新疆前置仓", "新疆前置仓", "branch", "西北", 1, 100),
    ("电商总仓", "电商总仓", "dc", "总仓", 1, 200),
    ("生态总仓", "生态总仓", "dc", "总仓", 1, 210),
    ("生态空港仓", "生态空港仓", "dc", "总仓", 1, 220),
]

#: 分析表当前展示的 6 个仓库（顺序与模板 O~T 一致）
ANALYSIS_WAREHOUSES = [
    ("华北分仓", "华北"),
    ("华东分仓", "华东"),
    ("华南分仓", "华南"),
    ("生态总仓", "生态总仓"),
    ("电商总仓", "电商总仓"),
    ("生态空港仓", "生态空港"),
]

PARAM_DEFAULTS = {
    "demand_mode": "blend_current",
    "current_weight": "0.2",
    "current_scale": "calendar",
    "current_cap_ratio": "1.5",
    "service_level": "0.95",
    "lead_time_days": "7",
    "review_period_days": "3",
    "forecast_method": "auto",
    "forecast_window_months": "6",
    "min_history_months": "6",
    "outlier_winsor_pct": "0.99",
    "max_transfer_ratio": "1.5",
    "dc_reserve_ratio": "0.1",
    "seasonality_enabled": "true",
    "pack_rule": "transfer_first",
    "plan_freq": "每周三、周六",
    "keep_runs": "24",
    "keep_sources": "90",
}

#: Phase 0 移除的成本参数；旧库启动时清理，避免 load_params 带出。
REMOVED_PARAM_KEYS = ("stockout_cost_per_unit", "holding_cost_rate", "transfer_cost_per_unit")

SCHEMA = """
CREATE TABLE IF NOT EXISTS plan_source (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  path TEXT NOT NULL,
  sha256 TEXT,
  size INTEGER DEFAULT 0,
  rows INTEGER DEFAULT 0,
  status TEXT DEFAULT 'ok',
  error TEXT,
  uploaded_at TEXT,
  uploaded_by TEXT
);
CREATE INDEX IF NOT EXISTS ix_plan_source_kind ON plan_source(kind, id DESC);

CREATE TABLE IF NOT EXISTS plan_run (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  period TEXT NOT NULL,
  warehouse TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  formula_version TEXT NOT NULL DEFAULT 'v1.1',
  source_mode TEXT NOT NULL DEFAULT 'new',
  note TEXT,
  summary_json TEXT,
  error TEXT,
  progress INTEGER DEFAULT 0,
  progress_message TEXT,
  created_by INTEGER,
  created_by_name TEXT,
  created_at TEXT,
  started_at TEXT,
  finished_at TEXT,
  submitted_at TEXT,
  reviewed_at TEXT,
  reviewed_by INTEGER,
  reviewed_by_name TEXT,
  published_at TEXT,
  published_by INTEGER,
  published_by_name TEXT
);
CREATE INDEX IF NOT EXISTS ix_plan_run_period ON plan_run(period, id DESC);
CREATE INDEX IF NOT EXISTS ix_plan_run_status ON plan_run(status, id DESC);

CREATE TABLE IF NOT EXISTS plan_run_source (
  run_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  source_id INTEGER NOT NULL,
  PRIMARY KEY(run_id, kind)
);

CREATE TABLE IF NOT EXISTS plan_line (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  part_code TEXT NOT NULL,
  part_name TEXT,
  m1 REAL DEFAULT 0,
  m2 REAL DEFAULT 0,
  m3 REAL DEFAULT 0,
  m4 REAL DEFAULT 0,
  m5 REAL DEFAULT 0,
  m6 REAL DEFAULT 0,
  i_order REAL DEFAULT 0,
  j_avg REAL DEFAULT 0,
  k_sub REAL DEFAULT 0,
  l_count INTEGER DEFAULT 0,
  m_nat_count INTEGER DEFAULT 0,
  n_nat_qty REAL DEFAULT 0,
  o_hb REAL DEFAULT 0,
  p_hd REAL DEFAULT 0,
  q_hn REAL DEFAULT 0,
  r_ec REAL DEFAULT 0,
  s_ec_shop REAL DEFAULT 0,
  t_air REAL DEFAULT 0,
  u_intransit REAL DEFAULT 0,
  v_bo REAL DEFAULT 0,
  w_dealer REAL DEFAULT 0,
  x_months REAL DEFAULT 0,
  y_std REAL DEFAULT 0,
  z_std REAL DEFAULT 0,
  aa_suggest REAL DEFAULT 0,
  ab_final REAL DEFAULT 0,
  ac_pack REAL DEFAULT 1,
  ad_cartons REAL DEFAULT 0,
  ae_volume REAL DEFAULT 0,
  af_volume_total REAL DEFAULT 0,
  ag_no_transfer INTEGER DEFAULT 0,
  ah_prev TEXT,
  ai_prev_stock REAL DEFAULT 0,
  aj_prev_count INTEGER DEFAULT 0,
  ak_price REAL DEFAULT 0,
  al_gap REAL DEFAULT 0,
  am_avg REAL DEFAULT 0,
  an_amount REAL DEFAULT 0,
  j6_avg REAL DEFAULT 0,
  current_est REAL DEFAULT 0,
  override_qty REAL,
  override_reason TEXT,
  override_by INTEGER,
  override_by_name TEXT,
  override_at TEXT,
  updated_at TEXT,
  UNIQUE(run_id, part_code)
);
CREATE INDEX IF NOT EXISTS ix_plan_line_run ON plan_line(run_id, id);
CREATE INDEX IF NOT EXISTS ix_plan_line_part ON plan_line(part_code);
CREATE INDEX IF NOT EXISTS ix_plan_line_suggest ON plan_line(run_id, aa_suggest);

CREATE TABLE IF NOT EXISTS plan_override (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  line_id INTEGER NOT NULL,
  part_code TEXT,
  old_qty REAL,
  new_qty REAL,
  reason TEXT,
  user_id INTEGER,
  username TEXT,
  ip TEXT,
  created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_plan_override_run ON plan_override(run_id, id DESC);

CREATE TABLE IF NOT EXISTS plan_quality_issue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  code TEXT NOT NULL,
  level TEXT DEFAULT 'warn',
  title TEXT,
  message TEXT,
  count INTEGER DEFAULT 0,
  detail_json TEXT
);
CREATE INDEX IF NOT EXISTS ix_plan_quality_run ON plan_quality_issue(run_id, id);

CREATE TABLE IF NOT EXISTS plan_param (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at TEXT,
  updated_by TEXT
);

CREATE TABLE IF NOT EXISTS plan_no_transfer_manual (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  part_code TEXT NOT NULL UNIQUE,
  part_name TEXT,
  reason TEXT,
  active INTEGER DEFAULT 1,
  created_by INTEGER,
  created_by_name TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS plan_no_transfer (
  part_code TEXT PRIMARY KEY,
  part_name TEXT,
  sources TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS plan_sales_month (
  warehouse TEXT NOT NULL,
  month TEXT NOT NULL,
  part_code TEXT NOT NULL,
  qty REAL DEFAULT 0,
  order_count INTEGER DEFAULT 0,
  updated_at TEXT,
  PRIMARY KEY(warehouse, month, part_code)
);
CREATE INDEX IF NOT EXISTS ix_plan_sales_part ON plan_sales_month(part_code, month);

CREATE TABLE IF NOT EXISTS plan_national_month (
  month TEXT NOT NULL,
  part_code TEXT NOT NULL,
  qty REAL DEFAULT 0,
  order_count INTEGER DEFAULT 0,
  updated_at TEXT,
  PRIMARY KEY(month, part_code)
);
CREATE INDEX IF NOT EXISTS ix_plan_national_part ON plan_national_month(part_code, month);

CREATE TABLE IF NOT EXISTS plan_part (
  part_code TEXT PRIMARY KEY,
  part_name TEXT,
  wrap_snp REAL DEFAULT 0,
  transfer_snp REAL DEFAULT 0,
  volume REAL DEFAULT 0,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS plan_price (
  part_code TEXT PRIMARY KEY,
  part_name TEXT,
  price REAL DEFAULT 0,
  sales_status TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS plan_substitution (
  old_code TEXT NOT NULL,
  new_code TEXT NOT NULL,
  monthly_avg REAL DEFAULT 0,
  purchase_count INTEGER DEFAULT 0,
  status TEXT,
  updated_at TEXT,
  PRIMARY KEY(old_code, new_code)
);
CREATE INDEX IF NOT EXISTS ix_plan_sub_new ON plan_substitution(new_code);

CREATE TABLE IF NOT EXISTS plan_warehouse (
  code TEXT PRIMARY KEY,
  name TEXT,
  kind TEXT,
  region TEXT,
  active INTEGER DEFAULT 1,
  sort INTEGER DEFAULT 0
);
"""


def now():
    return db.now_str()


def _ensure_column(conn, table, column, decl):
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}
    if column not in cols:
        conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))


def ensure_schema(conn):
    """幂等建表 + 种子数据。"""
    conn.executescript(SCHEMA)
    _ensure_column(conn, "plan_run", "progress_message", "TEXT")
    _ensure_column(conn, "plan_line", "j6_avg", "REAL DEFAULT 0")
    _ensure_column(conn, "plan_line", "current_est", "REAL DEFAULT 0")
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('plan_schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    for code, name, kind, region, active, sort in WAREHOUSES:
        conn.execute(
            "INSERT INTO plan_warehouse(code, name, kind, region, active, sort) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET name=excluded.name, kind=excluded.kind, "
            "region=excluded.region, sort=excluded.sort",
            (code, name, kind, region, active, sort),
        )
    stamp = now()
    for key, value in PARAM_DEFAULTS.items():
        conn.execute(
            "INSERT INTO plan_param(key, value, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO NOTHING",
            (key, value, stamp),
        )
    if REMOVED_PARAM_KEYS:
        conn.execute(
            "DELETE FROM plan_param WHERE key IN (%s)"
            % ",".join("?" for _ in REMOVED_PARAM_KEYS),
            REMOVED_PARAM_KEYS,
        )
    # A4：12-05 模板里手工补的 5 个历史编码，首次建库时保留；之后可手工增删。
    if not db.get_meta(conn, "plan_no_transfer_seeded"):
        for code in (
            "DG81130215000", "DG81130225000", "DG81130235000",
            "EE53052900100", "ET99000010300",
        ):
            conn.execute(
                "INSERT OR IGNORE INTO plan_no_transfer_manual"
                "(part_code, reason, active, created_by_name, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (code, "12-05 模板手工补录（A4）", 1, "system", stamp, stamp),
            )
        db.set_meta(conn, "plan_no_transfer_seeded", "1")
    conn.commit()
    db.set_meta(conn, "plan_schema_version", SCHEMA_VERSION)


def recover(conn):
    """服务重启：把中断的 computing 运行标记为 failed，避免永远转圈。"""
    cur = conn.execute(
        "UPDATE plan_run SET status='failed', error=?, finished_at=? "
        "WHERE status='computing'",
        ("服务重启，计算中断，请重新计算", now()),
    )
    conn.commit()
    return cur.rowcount or 0


def warehouse_map(conn):
    rows = conn.execute("SELECT code, name, kind, region, active, sort FROM plan_warehouse").fetchall()
    return [dict(r) for r in rows]


def summary_json(value):
    if not value:
        return {}
    try:
        data = json.loads(value)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}
