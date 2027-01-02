# -*- coding: utf-8 -*-
"""SQLite 存储层：建表、连接管理、元数据、审计日志。

设计要点
- 每线程一个连接（http.server 是多线程的），WAL 模式，autocommit + 显式事务。
- 所有时间统一使用本地时区的 'YYYY-MM-DD HH:MM:SS' 文本，便于字符串比较。
"""
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime

from backend import paths

BASE_DIR = paths.BASE_DIR
DATA_DIR = paths.DATA_DIR
BACKUP_DIR = paths.BACKUP_DIR
DB_PATH = paths.DB_PATH

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);

-- 数据版本：global 兼容旧的 data_version；warehouse:CODE 只在该仓落账时 +1（M2）
CREATE TABLE IF NOT EXISTS data_versions (
  scope_key TEXT PRIMARY KEY,
  version INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT
);

-- 数据源文件台账
-- 出库流程节点时间跟踪文件：单条逻辑归档，扫描变更时覆盖
CREATE TABLE IF NOT EXISTS outbound_archive (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  name TEXT,
  path TEXT,
  sha256 TEXT,
  size INTEGER DEFAULT 0,
  rows INTEGER DEFAULT 0,
  sheets_json TEXT,
  rows_path TEXT,
  stored_bytes INTEGER DEFAULT 0,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS outbound_archive_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  name TEXT,
  path TEXT,
  sha256 TEXT,
  size INTEGER DEFAULT 0,
  rows INTEGER DEFAULT 0,
  sheets_json TEXT,
  rows_path TEXT,
  stored_bytes INTEGER DEFAULT 0,
  archived_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  UNIQUE(biz_date, sha256)
);
CREATE INDEX IF NOT EXISTS ix_oa_snapshot_date ON outbound_archive_snapshots(biz_date);

CREATE TABLE IF NOT EXISTS source_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE,
  name TEXT,
  size INTEGER DEFAULT 0,
  mtime REAL DEFAULT 0,
  kind TEXT,
  rows INTEGER DEFAULT 0,
  status TEXT DEFAULT 'ok',
  error TEXT,
  imported_at TEXT,
  biz_dates TEXT
);

-- 发运表行级事实（WMS）
CREATE TABLE IF NOT EXISTS ship_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_date TEXT,
  wave_no TEXT,
  wms_no TEXT,
  line_no TEXT,
  group_no TEXT,
  dealer_full TEXT,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  part_code TEXT,
  part_name TEXT,
  qty REAL DEFAULT 0,
  amount REAL DEFAULT 0,
  status TEXT,
  wave_time TEXT,
  pick_time TEXT,
  check_time TEXT,
  out_time TEXT,
  pick_qty REAL DEFAULT 0,
  out_qty REAL DEFAULT 0,
  mode TEXT,
  warehouse TEXT,
  erp_required TEXT,
  erp_status TEXT,
  erp_message TEXT,
  erp_time TEXT,
  src_file_id INTEGER,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  source TEXT NOT NULL DEFAULT 'wms_file',
  authority TEXT NOT NULL DEFAULT 'legacy',
  fact_key TEXT,
  biz_date TEXT,
  external_no TEXT,
  external_no2 TEXT,
  external_line_no TEXT,
  customer_code TEXT,
  customer_type TEXT,
  order_created_date TEXT,
  is_bo TEXT,
  out_warehouse_code TEXT,
  custody_exempt TEXT,
  is_adjust TEXT
);
CREATE INDEX IF NOT EXISTS ix_ship_wave ON ship_lines(wave_no);
CREATE INDEX IF NOT EXISTS ix_ship_group ON ship_lines(group_no);
CREATE INDEX IF NOT EXISTS ix_ship_date ON ship_lines(order_date);

-- 运输单状态（TMS）
CREATE TABLE IF NOT EXISTS tms_status (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  wave_no TEXT,
  status TEXT,
  carrier TEXT,
  group_no TEXT,
  src_file_id INTEGER,
  imported_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tms ON tms_status(wave_no, group_no);
CREATE INDEX IF NOT EXISTS ix_tms_wave ON tms_status(wave_no);

-- 波次登记（系统内维护，软删除保留审计）
CREATE TABLE IF NOT EXISTS wave_registry (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  wave_no TEXT NOT NULL,
  note TEXT,
  carrier_override TEXT,
  deleted_at TEXT,
  created_by INTEGER,
  created_at TEXT,
  updated_by INTEGER,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1'
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_wave ON wave_registry(biz_date, wave_no);

-- 候选波次备注（尚未登记时先记下来，登记时带入 wave_registry.note）
CREATE TABLE IF NOT EXISTS wave_candidate_notes (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  wave_no TEXT NOT NULL,
  note TEXT,
  updated_by INTEGER,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, wave_no)
);

-- 经销商主数据（按仓库隔离维护）
CREATE TABLE IF NOT EXISTS dealer_map (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  full_name TEXT NOT NULL,
  short_name TEXT,
  region TEXT,
  route TEXT,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, full_name)
);

-- 动力电池登记：订单组 + 备件编码的确认状态（业务数值实时从 ship_lines 取）
CREATE TABLE IF NOT EXISTS battery_confirmations (
  order_date TEXT NOT NULL,
  reg_date TEXT,
  group_no TEXT NOT NULL,
  part_code TEXT NOT NULL,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  confirmed_by INTEGER,
  confirmed_at TEXT,
  PRIMARY KEY(order_date, group_no, part_code, warehouse_code)
);
-- 注意：battery_confirmations 的 warehouse_code 索引不能在 SCHEMA 里建。
-- 老库上此表已存在但没有 warehouse_code 列；init_db 先 executescript(SCHEMA)
-- 再跑迁移，若在此处建索引会在迁移前报 "no such column: warehouse_code"。
-- 索引统一由 _migrate_archive_scope 在补列/升级主键前后补建（新旧库幂等）。

-- 动力电池备件编码表（用于识别哪些发运行属于动力电池）
CREATE TABLE IF NOT EXISTS battery_parts (
  part_code TEXT PRIMARY KEY,
  part_name TEXT,
  updated_at TEXT
);

-- 动力电池经销商地址映射（按仓库隔离，来自 dealers.xlsx 的「动力电池」sheet）
CREATE TABLE IF NOT EXISTS battery_dealer_map (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  dealer_full TEXT NOT NULL,
  dealer_short TEXT,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  carrier TEXT,
  dest_city TEXT,
  address TEXT,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, dealer_full)
);
-- 动力电池历史登记表（按仓库隔离；与实时 ship_lines 按「单号+编码」去重，实时优先）
CREATE TABLE IF NOT EXISTS battery_sales_history (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  order_no TEXT NOT NULL,
  part_code TEXT NOT NULL,
  reg_date TEXT,
  year_label TEXT,
  dealer_full TEXT,
  part_name TEXT,
  lines INTEGER DEFAULT 0,
  amount REAL DEFAULT 0,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  carrier TEXT,
  dest_city TEXT,
  address TEXT,
  source_file TEXT,
  imported_at TEXT,
  PRIMARY KEY(warehouse_code, order_no, part_code)
);
CREATE INDEX IF NOT EXISTS ix_battery_history_month ON battery_sales_history(reg_date);
CREATE INDEX IF NOT EXISTS ix_battery_conf_date ON battery_confirmations(order_date);

-- 动力电池每日存档
CREATE TABLE IF NOT EXISTS battery_daily_archive (
  biz_date TEXT NOT NULL,
  reg_date TEXT,
  seq INTEGER NOT NULL DEFAULT 0,
  order_date TEXT,
  group_no TEXT,
  dealer_full TEXT,
  dealer_short TEXT,
  part_code TEXT,
  part_name TEXT,
  lines INTEGER DEFAULT 0,
  qty REAL DEFAULT 0,
  amount REAL DEFAULT 0,
  picked INTEGER DEFAULT 0,
  checked INTEGER DEFAULT 0,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  carrier TEXT,
  dest_city TEXT,
  address TEXT,
  address_matched INTEGER DEFAULT 0,
  confirmed INTEGER DEFAULT 0,
  archived_at TEXT,
  archived_by INTEGER,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  PRIMARY KEY(biz_date, order_date, group_no, part_code, warehouse_code)
);
CREATE INDEX IF NOT EXISTS ix_battery_archive_date ON battery_daily_archive(biz_date, seq);

-- 每日快照（趋势数据来源）
CREATE TABLE IF NOT EXISTS daily_snapshot (
  biz_date TEXT PRIMARY KEY,
  groups INTEGER DEFAULT 0,
  lines INTEGER DEFAULT 0,
  amount REAL DEFAULT 0,
  waves INTEGER DEFAULT 0,
  out_rate REAL DEFAULT 0,
  ship_rate REAL DEFAULT 0,
  payload TEXT,
  built_at TEXT
);

-- 审计日志
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  user_id INTEGER,
  username TEXT,
  ip TEXT,
  action TEXT,
  target TEXT,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit_log(ts DESC);

-- 用户 / 组 / 权限 / 数据范围
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT,
  pwd_hash TEXT NOT NULL,
  salt TEXT NOT NULL,
  status TEXT DEFAULT 'active',
  must_change_pwd INTEGER DEFAULT 0,
  last_login_at TEXT,
  created_at TEXT,
  branch_id INTEGER
);

CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  description TEXT
);

CREATE TABLE IF NOT EXISTS group_members (
  group_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  PRIMARY KEY (group_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_permissions (
  group_id INTEGER NOT NULL,
  perm_code TEXT NOT NULL,
  effect TEXT DEFAULT 'allow',
  PRIMARY KEY (group_id, perm_code)
);

CREATE TABLE IF NOT EXISTS user_permissions (
  user_id INTEGER NOT NULL,
  perm_code TEXT NOT NULL,
  effect TEXT DEFAULT 'allow',
  PRIMARY KEY (user_id, perm_code)
);

CREATE TABLE IF NOT EXISTS data_scopes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_type TEXT NOT NULL,   -- 'group' | 'user'
  owner_id INTEGER NOT NULL,
  dim TEXT NOT NULL,          -- region | route | zone | doc_type | waves
  values_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  created_at TEXT,
  expires_at TEXT,
  ip TEXT,
  ua TEXT
);

CREATE TABLE IF NOT EXISTS login_attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT,
  ip TEXT,
  ts REAL,
  ok INTEGER
);

-- 看板布局（按仓库隔离）
CREATE TABLE IF NOT EXISTS dashboards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  owner_user_id INTEGER,
  visibility TEXT DEFAULT 'private',  -- private | shared
  is_default INTEGER DEFAULT 0,
  layout_json TEXT,
  version INTEGER DEFAULT 1,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1'
);

-- 订单组级覆盖（按业务日生效，不动源数据）
CREATE TABLE IF NOT EXISTS order_overrides (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  group_no TEXT NOT NULL,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  route_override TEXT,
  region_override TEXT,
  assign_override TEXT,
  dealer_override TEXT,                     -- 手工改的经销商名称（空=按经销商映射）
  lines_override INTEGER,                   -- 手工改的行数（空=按发运表汇总）
  amount_override REAL,                     -- 手工改的金额（空=按发运表汇总）
  note TEXT,
  include_flag INTEGER NOT NULL DEFAULT 1,   -- 1=计入本波次，0=已移出
  updated_by INTEGER,
  updated_at TEXT,
  UNIQUE(biz_date, warehouse_code, group_no)
);

-- 每日订单组存档快照（与 daily_snapshot 的聚合指标区分开）
CREATE TABLE IF NOT EXISTS daily_archive (
  biz_date TEXT NOT NULL,
  seq INTEGER NOT NULL DEFAULT 0,
  group_no TEXT NOT NULL,
  wave_no TEXT,
  dealer_short TEXT,
  lines INTEGER DEFAULT 0,
  amount REAL DEFAULT 0,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  route TEXT,
  tms_status TEXT,
  assignee TEXT,
  note TEXT,
  included INTEGER DEFAULT 1,
  archived_at TEXT,
  archived_by INTEGER,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  PRIMARY KEY (biz_date, group_no)
);
CREATE INDEX IF NOT EXISTS ix_archive_date ON daily_archive(biz_date, seq);

-- 线路预警设置（按仓库隔离）：每条线路一个固定截止时间（HH:MM）
CREATE TABLE IF NOT EXISTS route_settings (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  route TEXT NOT NULL,
  deadline TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, route)
);

-- 线路负责人（按仓库隔离，一个线路可多个账号）
CREATE TABLE IF NOT EXISTS route_owners (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  route TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  PRIMARY KEY(warehouse_code, route, user_id)
);

-- 预警时间模板（按仓库隔离）：一套模板 = 若干条「线路 → 提前分钟」设置（route='' 为兜底）
CREATE TABLE IF NOT EXISTS alert_templates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  name TEXT NOT NULL,
  is_default INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT,
  UNIQUE(warehouse_code, name)
);

CREATE TABLE IF NOT EXISTS alert_template_lines (
  template_id INTEGER NOT NULL,
  route TEXT NOT NULL DEFAULT '',
  lead_minutes INTEGER NOT NULL,
  warn_time TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (template_id, route)
);

-- 仓库每日下班时间与选用的预警模板（按仓库隔离；下班时间每天可变）
CREATE TABLE IF NOT EXISTS warehouse_shifts (
  biz_date TEXT NOT NULL,
  warehouse TEXT NOT NULL,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  off_time TEXT,
  template_id INTEGER,
  updated_at TEXT,
  PRIMARY KEY (biz_date, warehouse, warehouse_code)
);

-- 站内通知 / 预警消息（按仓库隔离）
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  user_id INTEGER,
  kind TEXT DEFAULT 'route_overdue',   -- route_due_soon | route_overdue
  level TEXT,                          -- info | warn | danger
  biz_date TEXT,
  route TEXT,
  title TEXT,
  body TEXT,
  created_at TEXT,
  read_at TEXT,
  dedupe_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_notifications_user ON notifications(user_id, read_at, id DESC);

-- 人工校正工时（按仓库 × 人 × 工种 × 天 覆盖自动计算的有效小时）
CREATE TABLE IF NOT EXISTS labor_adjust (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  person TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'all',   -- pick | check | all（老数据）
  hours REAL,
  note TEXT,
  updated_by INTEGER,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  UNIQUE(biz_date, person, role, warehouse_code)
);

-- 人工作业量每日归档（按作业日期 × 人 × 工种）
CREATE TABLE IF NOT EXISTS labor_archive (
  biz_date TEXT NOT NULL,
  person TEXT NOT NULL,
  role TEXT NOT NULL,                 -- pick | check | receive | putaway
  rows INTEGER DEFAULT 0,
  groups INTEGER DEFAULT 0,
  hours_auto REAL DEFAULT 0,
  hours_used REAL DEFAULT 0,
  rate REAL,
  pick_amount REAL DEFAULT 0,         -- 金额单位：元（展示时换算万元）
  check_amount REAL DEFAULT 0,
  receive_amount REAL DEFAULT 0,
  putaway_amount REAL DEFAULT 0,
  amount REAL DEFAULT 0,
  archived_at TEXT,
  archived_by INTEGER,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  PRIMARY KEY (biz_date, person, role, warehouse_code)
);
CREATE INDEX IF NOT EXISTS ix_labor_archive_date ON labor_archive(biz_date, role, rows DESC);

-- 按仓库休息时段（用于人效工时扣除）
CREATE TABLE IF NOT EXISTS work_breaks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  start_time TEXT NOT NULL,          -- HH:MM
  end_time TEXT NOT NULL,            -- HH:MM
  enabled INTEGER NOT NULL DEFAULT 1,
  note TEXT,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1'
);

-- 人工作业量人员分组（按仓库隔离）：一人只能归一个组
CREATE TABLE IF NOT EXISTS labor_group_members (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  person TEXT NOT NULL,              -- 与 ship_lines / inbound_lines 的作业人一致
  group_key TEXT NOT NULL,           -- pick | check | receive | flexible
  note TEXT,
  created_by INTEGER,
  created_at TEXT,
  PRIMARY KEY(warehouse_code, person)
);
CREATE INDEX IF NOT EXISTS ix_labor_group_members_group ON labor_group_members(group_key);

-- 人工作业量备注（按仓库隔离）：按 日期 × 人 一格，只做手工说明，不参与计算
CREATE TABLE IF NOT EXISTS labor_remarks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  person TEXT NOT NULL,
  note TEXT,
  updated_by INTEGER,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  UNIQUE(biz_date, person, warehouse_code)
);

-- 入库收货/上架跟踪：一行 = 收货单的一个备件行（同一行同时带收货与上架两段）
CREATE TABLE IF NOT EXISTS inbound_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  src_file_id INTEGER DEFAULT 0,
  recv_no TEXT,                      -- 收货单号
  batch_no TEXT,                     -- 批次号
  part_code TEXT,                    -- 备件编码
  part_name TEXT,                    -- 备件名称
  lpn TEXT,                          -- lpn
  erp_wh TEXT,                       -- erp仓库名称（虚拟库拆行靠它区分）
  order_type TEXT,                   -- 订单类型
  qty_recv REAL DEFAULT 0,           -- 收货量
  qty_put REAL DEFAULT 0,            -- 上架量
  recv_person TEXT,                  -- 收货人（直发库为空）
  recv_time TEXT,                    -- 收货日期（datetime）
  recv_date TEXT,                    -- 收货日期（YYYY-MM-DD，查统计用）
  put_person TEXT,                   -- 上架人（直发库为空）
  put_time TEXT,                     -- 上架时间（datetime）
  put_date TEXT,                     -- 上架日期（YYYY-MM-DD，查统计用）
  put_location TEXT,                 -- 上架库位
  pms_no TEXT,                       -- pms单号
  erp_status TEXT,                   -- erp回传状态
  line_key TEXT,                     -- 同一物理行的稳定指纹；唯一范围是 (warehouse_code, line_key)
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  source TEXT NOT NULL DEFAULT 'wms_file',
  authority TEXT NOT NULL DEFAULT 'legacy',
  fact_key TEXT,
  biz_date TEXT,
  recv_month TEXT,
  suggest_loc TEXT,                  -- 推荐库位
  supplier TEXT,                     -- 发出单位
  erp_resp TEXT,                     -- erp响应信息
  erp_dt TEXT,                       -- 回传erp时间
  ship_no TEXT,                      -- 发运单号
  invoice_no TEXT,                   -- 发票号
  ext_no TEXT,                       -- 外部单号（DM 收货上架：ASN.EXTERNASNNO）
  zone_code TEXT,                    -- 推荐库位所属库区编码（LOC×ZONE 权威映射）
  zone_name TEXT,                    -- 推荐库位所属库区名称
  updated_at TEXT                    -- M2：DM 落账实际写入时间（无变化行不刷新）
);
CREATE INDEX IF NOT EXISTS ix_inbound_recv ON inbound_lines(recv_date);
CREATE INDEX IF NOT EXISTS ix_inbound_put ON inbound_lines(put_date);
CREATE INDEX IF NOT EXISTS ix_inbound_recv_person ON inbound_lines(recv_person);
CREATE INDEX IF NOT EXISTS ix_inbound_put_person ON inbound_lines(put_person);

-- 备件主数据：sku → 调拨价（用于收货/上架金额 = 数量 × 调拨价）
CREATE TABLE IF NOT EXISTS part_master (
  sku TEXT PRIMARY KEY,               -- 备件编码
  part_name TEXT,                     -- 备件名称
  price REAL NOT NULL DEFAULT 0,      -- 调拨价（元/件）
  src_file_id INTEGER DEFAULT 0,
  updated_at TEXT
);

-- 库区显示名：按仓库隔离，只影响展示，不参与分组/筛选口径
CREATE TABLE IF NOT EXISTS zone_names (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  zone TEXT NOT NULL,
  display_name TEXT NOT NULL,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, zone)
);

-- 扫描文件归档：每个源文件路径只保留最新一版（原文件副本 + 行数据快照）
CREATE TABLE IF NOT EXISTS source_archive (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE,          -- 源文件完整路径
  name TEXT,
  kind TEXT,                          -- ship / tms / dealer
  size INTEGER DEFAULT 0,
  sha256 TEXT,
  rows INTEGER DEFAULT 0,             -- 数据行数（不含表头）
  scan_at TEXT,
  file_path TEXT,                     -- 历史字段：原文件副本（v11 起不再写入）
  rows_path TEXT,                     -- 相对 data/ 的行快照（jsonl.gz）
  stored_bytes INTEGER DEFAULT 0,     -- 行快照实际占用字节
  sheets_json TEXT,                   -- [{"name":..,"headers":[..],"rows":N}]
  preview_json TEXT,                  -- 预览：各 sheet 前 100 行
  biz_dates TEXT,                     -- 逗号分隔的业务日期
  source_file_id INTEGER,
  error TEXT
);
CREATE INDEX IF NOT EXISTS ix_source_archive_scan ON source_archive(scan_at);

-- ===== DM 同步批次台账（M1）=====
-- 仅 dm_* 表承接 MCP 机器人推送的暂存/已提交批次；旧页面/旧账本不读取这些表。
CREATE TABLE IF NOT EXISTS dm_sync_batches (
  run_id TEXT PRIMARY KEY,
  query_code TEXT NOT NULL,
  warehouse_code TEXT NOT NULL,
  schema_name TEXT NOT NULL,
  ds_id INTEGER NOT NULL,
  mode TEXT NOT NULL,
  target_table TEXT,
  window_start TEXT NOT NULL,
  window_end TEXT NOT NULL,
  schedule_utc_offset TEXT,
  expected_rows INTEGER NOT NULL DEFAULT 0,
  total_chunks INTEGER NOT NULL DEFAULT 0,
  rows_sha256 TEXT NOT NULL,
  stored_rows INTEGER NOT NULL DEFAULT 0,
  received_chunks INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'staging',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  committed_at TEXT,
  columns_json TEXT NOT NULL,
  key_fields_json TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  manifest_sha256 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_dm_sync_batches_state
  ON dm_sync_batches(query_code, warehouse_code, created_at);
CREATE INDEX IF NOT EXISTS ix_dm_sync_batches_status ON dm_sync_batches(status);

CREATE TABLE IF NOT EXISTS dm_sync_chunks (
  run_id TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  row_start INTEGER NOT NULL,
  row_count INTEGER NOT NULL,
  rows_sha256 TEXT NOT NULL,
  rows_json TEXT NOT NULL,
  received_at TEXT NOT NULL,
  PRIMARY KEY (run_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS ix_dm_sync_chunks_run_start ON dm_sync_chunks(run_id, row_start);

CREATE TABLE IF NOT EXISTS dm_sync_rows (
  run_id TEXT NOT NULL,
  row_index INTEGER NOT NULL,
  row_json TEXT NOT NULL,
  PRIMARY KEY (run_id, row_index)
);

CREATE TABLE IF NOT EXISTS dm_sync_state (
  query_code TEXT NOT NULL,
  warehouse_code TEXT NOT NULL,
  last_attempt_at TEXT,
  last_success_at TEXT,
  last_error TEXT NOT NULL DEFAULT '',
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_run_id TEXT,
  updated_at TEXT,
  PRIMARY KEY (query_code, warehouse_code)
);

CREATE TABLE IF NOT EXISTS dm_query_catalog (
  query_code TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  mode TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  manifest_sha256 TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- ===== M4：广州试点的预检/切换台账（离线演练与线上执行共用）=====
CREATE TABLE IF NOT EXISTS dm_cutover_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  warehouse_code TEXT NOT NULL,
  window_start TEXT NOT NULL,
  window_end TEXT NOT NULL,
  status TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'rehearsal',
  operator TEXT,
  note TEXT,
  preflight_json TEXT,
  counts_json TEXT,
  backup_path TEXT,
  backup_sha256 TEXT,
  started_at TEXT NOT NULL,
  completed_at TEXT,
  rolled_back_at TEXT,
  rollback_note TEXT
);
CREATE INDEX IF NOT EXISTS ix_dm_cutover_wh ON dm_cutover_runs(warehouse_code, started_at);

-- ===== DM 增量落账审计（M4.1）=====
-- 每个已提交批次最多成功落账一次；主键 run_id 同时承担幂等键与顺序基准。
-- batch_rowid 是 dm_sync_batches 的隐式自增 rowid（批次创建顺序），用于拒绝旧批次覆盖新批次。
CREATE TABLE IF NOT EXISTS dm_ledger_applies (
  run_id TEXT PRIMARY KEY,
  batch_rowid INTEGER NOT NULL,
  query_code TEXT NOT NULL,
  warehouse_code TEXT NOT NULL,
  window_start TEXT NOT NULL,
  window_end TEXT NOT NULL,
  schedule_utc_offset TEXT,
  committed_at TEXT NOT NULL,
  applied_at TEXT NOT NULL,
  applied_by TEXT NOT NULL DEFAULT '',
  counts_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_dm_ledger_applies_order
  ON dm_ledger_applies(query_code, warehouse_code, batch_rowid);

-- ===== DM 定时同步：执行节点与云端租约（自动主备 / 手动指定）=====
CREATE TABLE IF NOT EXISTS dm_sync_nodes (
  node_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT,
  last_heartbeat_ts REAL,
  last_heartbeat_at TEXT,
  last_status TEXT NOT NULL DEFAULT '',
  last_result TEXT NOT NULL DEFAULT '',
  last_result_at TEXT,
  last_error TEXT NOT NULL DEFAULT '',
  last_ip TEXT
);
-- 单实例租约：id 恒为 1；owner + lease_token_hash + expires_ts 共同构成写入门禁
CREATE TABLE IF NOT EXISTS dm_sync_lease (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  owner_node_id TEXT NOT NULL,
  lease_token_hash TEXT NOT NULL,
  acquired_ts REAL NOT NULL,
  renewed_ts REAL NOT NULL,
  expires_ts REAL NOT NULL,
  config_revision INTEGER NOT NULL,
  updated_at TEXT
);

-- ===== M2：分公司 / 仓库维度 / 账号归属 =====
CREATE TABLE IF NOT EXISTS wh_branch (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  code TEXT UNIQUE,
  note TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS wh_warehouse (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  schema_name TEXT NOT NULL,
  ds_id INTEGER NOT NULL DEFAULT 5,
  branch_id INTEGER,
  enabled INTEGER NOT NULL DEFAULT 1,
  priority INTEGER,
  legacy_code TEXT,
  legacy_wh_no TEXT,
  data_start_on TEXT,
  default_window_days TEXT NOT NULL DEFAULT '{}',
  note TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_wh_warehouse_branch ON wh_warehouse(branch_id);

-- ===== M4：冷归档账本（原始行 jsonl.gz 导出 → 手工盘外确认 → 由结算门禁决定能否清理） =====
CREATE TABLE IF NOT EXISTS cold_archive_manifest (
  archive_id TEXT PRIMARY KEY,
  warehouse_code TEXT NOT NULL,
  table_name TEXT NOT NULL,
  month TEXT NOT NULL,
  period_start TEXT NOT NULL,
  period_end TEXT NOT NULL,
  file_name TEXT NOT NULL,
  file_path TEXT NOT NULL,
  row_count INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  schema_version INTEGER NOT NULL DEFAULT 1,
  columns_json TEXT NOT NULL,
  per_date_json TEXT NOT NULL,
  numeric_sums_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  retention_until TEXT,
  offsite_ack_at TEXT,
  offsite_ack_by TEXT,
  offsite_copied_to TEXT,
  deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_cold_archive_wh ON cold_archive_manifest(warehouse_code, table_name, month);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cold_archive_active
  ON cold_archive_manifest(warehouse_code, table_name, month) WHERE deleted_at IS NULL;

-- M5：按仓清理策略（默认关闭；只有显式启用且满足结算/盘外确认门禁的日期才可清理）
CREATE TABLE IF NOT EXISTS cold_archive_policy (
  warehouse_code TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  replay_floor_ship INTEGER NOT NULL DEFAULT 14,
  replay_floor_inbound INTEGER NOT NULL DEFAULT 21,
  terminal_tail_ship INTEGER NOT NULL DEFAULT 7,
  terminal_tail_inbound INTEGER NOT NULL DEFAULT 10,
  min_settled_age_ship INTEGER NOT NULL DEFAULT 3,
  min_settled_age_inbound INTEGER NOT NULL DEFAULT 5,
  require_final INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT,
  updated_by TEXT
);

-- ===== M4：结算账本（每次结算一行 settle_run；每仓每日当前状态 settle_state） =====
-- 说明：本阶段只建账本与状态机（begin/finish/finalize/reopen）；各 fact_* 日结 builder 由后续阶段接入。
CREATE TABLE IF NOT EXISTS settle_run (
  run_id TEXT PRIMARY KEY,
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  revision INTEGER NOT NULL,
  stage TEXT NOT NULL DEFAULT 'fact',
  status TEXT NOT NULL CHECK (status IN ('running','done','failed','superseded')),
  trigger TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  source_watermark TEXT,
  source_counts TEXT,
  checks TEXT,
  operator TEXT,
  note TEXT,
  UNIQUE (warehouse_code, biz_date, revision)
);
CREATE INDEX IF NOT EXISTS ix_settle_run_wh_date ON settle_run(warehouse_code, biz_date, revision);
CREATE TABLE IF NOT EXISTS settle_state (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  current_revision INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','settled','finalized','reopened')),
  finalized_at TEXT,
  finalized_by TEXT,
  reopen_reason TEXT,
  reopened_by TEXT,
  reopened_at TEXT,
  updated_at TEXT,
  PRIMARY KEY (warehouse_code, biz_date)
);

-- ===== M4：收货上架日结事实（provisional revision；finalized 后不再自动重算） =====
-- 口径对齐 backend/domain/rules.py:inbound_day_stats（按 recv_date / put_date 归日，
-- 金额 = 数量 × part_master.price，主数据缺失按 0），并补上 16 仓所需的 warehouse_code 过滤。
-- 发运主指标日结（K01–K16，口径 = rules.kpi 在单仓范围下的返回值；amount 单位元）。
CREATE TABLE IF NOT EXISTS fact_order_day (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  groups INTEGER NOT NULL DEFAULT 0,
  lines INTEGER NOT NULL DEFAULT 0,
  amount REAL NOT NULL DEFAULT 0,
  picked INTEGER NOT NULL DEFAULT 0,
  checked INTEGER NOT NULL DEFAULT 0,
  out_lines INTEGER NOT NULL DEFAULT 0,
  out_rate REAL NOT NULL DEFAULT 0,
  picked_rate REAL NOT NULL DEFAULT 0,
  checked_rate REAL NOT NULL DEFAULT 0,
  ship_groups INTEGER NOT NULL DEFAULT 0,
  ship_rate REAL NOT NULL DEFAULT 0,
  waves INTEGER NOT NULL DEFAULT 0,
  pending_waves INTEGER NOT NULL DEFAULT 0,
  tms_waves INTEGER NOT NULL DEFAULT 0,
  tms_rate REAL NOT NULL DEFAULT 0,
  pending INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'provisional' CHECK (status IN ('provisional','finalized')),
  source_watermark TEXT,
  payload TEXT,
  computed_at TEXT NOT NULL,
  settled_at TEXT,
  PRIMARY KEY (warehouse_code, biz_date, revision)
);
CREATE INDEX IF NOT EXISTS ix_fact_order_day_date ON fact_order_day(biz_date);
CREATE TABLE IF NOT EXISTS fact_inbound_day (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  receive_lines INTEGER NOT NULL DEFAULT 0,
  receive_qty REAL NOT NULL DEFAULT 0,
  receive_amount REAL NOT NULL DEFAULT 0,
  putaway_lines INTEGER NOT NULL DEFAULT 0,
  putaway_qty REAL NOT NULL DEFAULT 0,
  putaway_amount REAL NOT NULL DEFAULT 0,
  receive_orders INTEGER NOT NULL DEFAULT 0,
  putaway_orders INTEGER NOT NULL DEFAULT 0,
  suppliers INTEGER NOT NULL DEFAULT 0,
  parts INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'provisional',
  computed_at TEXT NOT NULL,
  settled_at TEXT,
  PRIMARY KEY (warehouse_code, biz_date, revision)
);
-- 收货/上架人日：rows/hours_auto/hours_used/amount（工时与现有 labor_summary 口径对齐由 builder 负责）
CREATE TABLE IF NOT EXISTS fact_inbound_person_day (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  person TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('receive','putaway')),
  rows INTEGER NOT NULL DEFAULT 0,
  hours_auto REAL NOT NULL DEFAULT 0,
  hours_used REAL NOT NULL DEFAULT 0,
  amount REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (warehouse_code, biz_date, revision, person, role)
);

-- 入库总览：在途装载单的人工「预计到货时间」（设计图稿下拉：当日起 4 天 × 上午/下午；无源字段）
CREATE TABLE IF NOT EXISTS inbound_load_eta (
  warehouse_code TEXT NOT NULL,
  load_id TEXT NOT NULL,
  eta_date TEXT NOT NULL DEFAULT '',
  eta_half TEXT NOT NULL DEFAULT '',
  updated_by TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (warehouse_code, load_id)
);

-- ===== S2：发运日 KPI 预聚合汇总（口径对齐 rules.kpi，按需惰性刷新） =====
CREATE TABLE IF NOT EXISTS agg_ship_daily_kpi (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  groups INTEGER NOT NULL DEFAULT 0,
  lines INTEGER NOT NULL DEFAULT 0,
  amount REAL NOT NULL DEFAULT 0,
  picked INTEGER NOT NULL DEFAULT 0,
  checked INTEGER NOT NULL DEFAULT 0,
  out_lines INTEGER NOT NULL DEFAULT 0,
  ship_groups INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (warehouse_code, biz_date)
);
CREATE INDEX IF NOT EXISTS ix_agg_ship_kpi_date ON agg_ship_daily_kpi(biz_date);
-- 发运行级维度汇总（route/zone/doc_type/status）：供 widgets lines 数据集快路径读取
CREATE TABLE IF NOT EXISTS agg_ship_daily_wh (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  zone TEXT,
  route TEXT,
  doc_type TEXT,
  status TEXT,
  line_cnt INTEGER NOT NULL DEFAULT 0,
  qty_sum REAL NOT NULL DEFAULT 0,
  amount_sum REAL NOT NULL DEFAULT 0,
  picked_cnt INTEGER NOT NULL DEFAULT 0,
  checked_cnt INTEGER NOT NULL DEFAULT 0,
  out_cnt INTEGER NOT NULL DEFAULT 0,
  unchecked_cnt INTEGER NOT NULL DEFAULT 0,
  unpicked_cnt INTEGER NOT NULL DEFAULT 0,
  pending_cnt INTEGER NOT NULL DEFAULT 0,
  erp_fail_cnt INTEGER NOT NULL DEFAULT 0,
  erp_fail_amount REAL NOT NULL DEFAULT 0,
  erp_missing_cnt INTEGER NOT NULL DEFAULT 0,
  erp_missing_amount REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_agg_ship_wh_date ON agg_ship_daily_wh(biz_date);
CREATE TABLE IF NOT EXISTS agg_refresh_state (
  table_name TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  built_at TEXT,
  PRIMARY KEY (table_name, biz_date)
);
CREATE TABLE IF NOT EXISTS agg_dirty (
  table_name TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  PRIMARY KEY (table_name, biz_date)
);
-- 入库日/小时汇总（口径 = inbound_data.canonical_from 去重 + 订单类型白名单）
CREATE TABLE IF NOT EXISTS agg_inbound_daily_wh (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  metric_kind TEXT NOT NULL,
  lines INTEGER NOT NULL DEFAULT 0,
  qty REAL NOT NULL DEFAULT 0,
  amount REAL NOT NULL DEFAULT 0,
  orders INTEGER NOT NULL DEFAULT 0,
  suppliers INTEGER NOT NULL DEFAULT 0,
  parts INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (warehouse_code, biz_date, metric_kind)
);
CREATE INDEX IF NOT EXISTS ix_agg_inbound_daily_date ON agg_inbound_daily_wh(biz_date);
CREATE TABLE IF NOT EXISTS agg_inbound_hourly_wh (
  warehouse_code TEXT NOT NULL,
  biz_date TEXT NOT NULL,
  metric_kind TEXT NOT NULL,
  hour TEXT NOT NULL,
  lines INTEGER NOT NULL DEFAULT 0,
  qty REAL NOT NULL DEFAULT 0,
  amount REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (warehouse_code, biz_date, metric_kind, hour)
);
CREATE INDEX IF NOT EXISTS ix_agg_inbound_hourly_date ON agg_inbound_hourly_wh(biz_date);
CREATE TABLE IF NOT EXISTS agg_inbound_state (
  biz_date TEXT PRIMARY KEY,
  price_sig TEXT,
  built_at TEXT
);
CREATE TABLE IF NOT EXISTS agg_counters (
  name TEXT PRIMARY KEY,
  value INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO agg_counters(name, value) VALUES ('inbound_seq', 0);
-- 入库总览规范行物化表（口径 = inbound_data.canonical_from：authority dm 优先去重 +
-- 订单类型白名单）。inbound_lines 写入触发器推进 inbound_seq，读取时按需重建一次，
-- 避免每条查询都对全表做 ROW_NUMBER 窗口去重（实测单次 1.5s → 30ms）。
CREATE TABLE IF NOT EXISTS inbound_canonical (
  id INTEGER PRIMARY KEY,
  warehouse_code TEXT NOT NULL,
  recv_no TEXT,
  batch_no TEXT,
  part_code TEXT,
  part_name TEXT,
  lpn TEXT,
  order_type TEXT,
  authority TEXT,
  qty_recv REAL DEFAULT 0,
  qty_put REAL DEFAULT 0,
  recv_time TEXT,
  recv_date TEXT,
  put_time TEXT,
  put_date TEXT,
  suggest_loc TEXT,
  supplier TEXT,
  ext_no TEXT,
  zone_code TEXT,
  zone_name TEXT,
  recv_person TEXT,
  put_person TEXT
);
CREATE INDEX IF NOT EXISTS ix_inbound_canonical_wh_recv ON inbound_canonical(warehouse_code, recv_date);
CREATE INDEX IF NOT EXISTS ix_inbound_canonical_wh_put ON inbound_canonical(warehouse_code, put_date);
CREATE TABLE IF NOT EXISTS inbound_canonical_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  inbound_seq INTEGER NOT NULL DEFAULT 0,
  built_at TEXT
);
-- PMS 指标日汇总（口径 = v_pms_calc，可加字段 + 质量检查计数；签名变化时整体重建）
CREATE TABLE IF NOT EXISTS agg_pms_daily_wh_dealer (
  warehouse_code TEXT NOT NULL,
  submit_date TEXT NOT NULL,
  brand_group TEXT NOT NULL,
  owner_name TEXT NOT NULL,
  satisfy_mode TEXT NOT NULL,
  dealer_code TEXT NOT NULL,
  lines INTEGER NOT NULL DEFAULT 0,
  e_denom INTEGER NOT NULL DEFAULT 0,
  f_hit INTEGER NOT NULL DEFAULT 0,
  g_denom INTEGER NOT NULL DEFAULT 0,
  h_hit INTEGER NOT NULL DEFAULT 0,
  i_denom INTEGER NOT NULL DEFAULT 0,
  j_hit INTEGER NOT NULL DEFAULT 0,
  amount REAL NOT NULL DEFAULT 0,
  days_sum REAL NOT NULL DEFAULT 0,
  days_cnt INTEGER NOT NULL DEFAULT 0,
  q01 INTEGER NOT NULL DEFAULT 0,
  q02 INTEGER NOT NULL DEFAULT 0,
  q03 INTEGER NOT NULL DEFAULT 0,
  q04 INTEGER NOT NULL DEFAULT 0,
  q05 INTEGER NOT NULL DEFAULT 0,
  q06 INTEGER NOT NULL DEFAULT 0,
  q07 INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (warehouse_code, submit_date, brand_group, owner_name, satisfy_mode, dealer_code)
);
CREATE INDEX IF NOT EXISTS ix_agg_pms_date ON agg_pms_daily_wh_dealer(submit_date);
DROP TRIGGER IF EXISTS trg_agg_ship_ins;
DROP TRIGGER IF EXISTS trg_agg_ship_upd;
DROP TRIGGER IF EXISTS trg_agg_ship_del;
DROP TRIGGER IF EXISTS trg_agg_wave_ins;
DROP TRIGGER IF EXISTS trg_agg_wave_upd;
DROP TRIGGER IF EXISTS trg_agg_wave_del;
DROP TRIGGER IF EXISTS trg_agg_ov_ins;
DROP TRIGGER IF EXISTS trg_agg_ov_upd;
DROP TRIGGER IF EXISTS trg_agg_ov_del;
-- 注意：SQLite 触发器内的 OR IGNORE 会被外层语句的冲突策略覆盖（UPSERT 下仍抛错），
-- 因此这里统一用 NOT EXISTS 先判重，保证任何写入路径都不会因脏标记冲突失败。
CREATE TRIGGER trg_agg_ship_ins AFTER INSERT ON ship_lines
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', COALESCE(NULLIF(NEW.biz_date,''), SUBSTR(COALESCE(NEW.order_date,''),1,10))
  WHERE COALESCE(NULLIF(NEW.biz_date,''), SUBSTR(COALESCE(NEW.order_date,''),1,10)) <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi'
                    AND d.biz_date = COALESCE(NULLIF(NEW.biz_date,''), SUBSTR(COALESCE(NEW.order_date,''),1,10)));
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', wr.biz_date FROM wave_registry wr
  WHERE wr.wave_no = NEW.wave_no AND wr.warehouse_code = NEW.warehouse_code
    AND wr.deleted_at IS NULL AND wr.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = wr.biz_date);
END;
CREATE TRIGGER trg_agg_ship_upd AFTER UPDATE ON ship_lines
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', COALESCE(NULLIF(OLD.biz_date,''), SUBSTR(COALESCE(OLD.order_date,''),1,10))
  WHERE COALESCE(NULLIF(OLD.biz_date,''), SUBSTR(COALESCE(OLD.order_date,''),1,10)) <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi'
                    AND d.biz_date = COALESCE(NULLIF(OLD.biz_date,''), SUBSTR(COALESCE(OLD.order_date,''),1,10)));
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', COALESCE(NULLIF(NEW.biz_date,''), SUBSTR(COALESCE(NEW.order_date,''),1,10))
  WHERE COALESCE(NULLIF(NEW.biz_date,''), SUBSTR(COALESCE(NEW.order_date,''),1,10)) <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi'
                    AND d.biz_date = COALESCE(NULLIF(NEW.biz_date,''), SUBSTR(COALESCE(NEW.order_date,''),1,10)));
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', wr.biz_date FROM wave_registry wr
  WHERE (wr.wave_no = OLD.wave_no OR wr.wave_no = NEW.wave_no)
    AND (wr.warehouse_code = OLD.warehouse_code OR wr.warehouse_code = NEW.warehouse_code)
    AND wr.deleted_at IS NULL AND wr.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = wr.biz_date);
END;
CREATE TRIGGER trg_agg_ship_del AFTER DELETE ON ship_lines
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', COALESCE(NULLIF(OLD.biz_date,''), SUBSTR(COALESCE(OLD.order_date,''),1,10))
  WHERE COALESCE(NULLIF(OLD.biz_date,''), SUBSTR(COALESCE(OLD.order_date,''),1,10)) <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi'
                    AND d.biz_date = COALESCE(NULLIF(OLD.biz_date,''), SUBSTR(COALESCE(OLD.order_date,''),1,10)));
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', wr.biz_date FROM wave_registry wr
  WHERE wr.wave_no = OLD.wave_no AND wr.warehouse_code = OLD.warehouse_code
    AND wr.deleted_at IS NULL AND wr.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = wr.biz_date);
END;
CREATE TRIGGER trg_agg_wave_ins AFTER INSERT ON wave_registry
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', NEW.biz_date WHERE NEW.biz_date IS NOT NULL AND NEW.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = NEW.biz_date);
END;
CREATE TRIGGER trg_agg_wave_upd AFTER UPDATE ON wave_registry
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', OLD.biz_date WHERE OLD.biz_date IS NOT NULL AND OLD.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = OLD.biz_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', NEW.biz_date WHERE NEW.biz_date IS NOT NULL AND NEW.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = NEW.biz_date);
END;
CREATE TRIGGER trg_agg_wave_del AFTER DELETE ON wave_registry
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', OLD.biz_date WHERE OLD.biz_date IS NOT NULL AND OLD.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = OLD.biz_date);
END;
CREATE TRIGGER trg_agg_ov_ins AFTER INSERT ON order_overrides
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', NEW.biz_date WHERE NEW.biz_date IS NOT NULL AND NEW.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = NEW.biz_date);
END;
CREATE TRIGGER trg_agg_ov_upd AFTER UPDATE ON order_overrides
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', OLD.biz_date WHERE OLD.biz_date IS NOT NULL AND OLD.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = OLD.biz_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', NEW.biz_date WHERE NEW.biz_date IS NOT NULL AND NEW.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = NEW.biz_date);
END;
CREATE TRIGGER trg_agg_ov_del AFTER DELETE ON order_overrides
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'ship_kpi', OLD.biz_date WHERE OLD.biz_date IS NOT NULL AND OLD.biz_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' AND d.biz_date = OLD.biz_date);
END;
DROP TRIGGER IF EXISTS trg_agg_inbound_ins;
DROP TRIGGER IF EXISTS trg_agg_inbound_upd;
DROP TRIGGER IF EXISTS trg_agg_inbound_del;
CREATE TRIGGER trg_agg_inbound_ins AFTER INSERT ON inbound_lines
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', NEW.recv_date WHERE NEW.recv_date IS NOT NULL AND NEW.recv_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = NEW.recv_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', NEW.put_date WHERE NEW.put_date IS NOT NULL AND NEW.put_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = NEW.put_date);
  UPDATE agg_counters SET value = value + 1 WHERE name = 'inbound_seq';
END;
CREATE TRIGGER trg_agg_inbound_upd AFTER UPDATE ON inbound_lines
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', OLD.recv_date WHERE OLD.recv_date IS NOT NULL AND OLD.recv_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = OLD.recv_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', NEW.recv_date WHERE NEW.recv_date IS NOT NULL AND NEW.recv_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = NEW.recv_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', OLD.put_date WHERE OLD.put_date IS NOT NULL AND OLD.put_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = OLD.put_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', NEW.put_date WHERE NEW.put_date IS NOT NULL AND NEW.put_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = NEW.put_date);
  UPDATE agg_counters SET value = value + 1 WHERE name = 'inbound_seq';
END;
CREATE TRIGGER trg_agg_inbound_del AFTER DELETE ON inbound_lines
BEGIN
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', OLD.recv_date WHERE OLD.recv_date IS NOT NULL AND OLD.recv_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = OLD.recv_date);
  INSERT INTO agg_dirty(table_name, biz_date)
  SELECT 'inbound', OLD.put_date WHERE OLD.put_date IS NOT NULL AND OLD.put_date <> ''
    AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='inbound' AND d.biz_date = OLD.put_date);
  UPDATE agg_counters SET value = value + 1 WHERE name = 'inbound_seq';
END;

INSERT OR IGNORE INTO meta(key, value) VALUES ('data_version', '1');
INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '5');
"""

# 经销商查找表：全称优先（prio 0），匹配不到再用简称（prio 1）。
# 简称重名时按 full_name 字典序取一条，保证结果确定。
# 物化为表而非视图：未映射查询与订单/看板 JOIN 走 key 主键索引，
# 避免 9 万行明细逐行重算视图（线上实测 59 秒 -> 76 毫秒）。
DEALER_LOOKUP_DDL = """
CREATE TABLE IF NOT EXISTS dealer_lookup (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  key        TEXT NOT NULL,
  short_name TEXT,
  region     TEXT,
  route      TEXT,
  PRIMARY KEY(warehouse_code, key)
);
"""

DEALER_LOOKUP_REFRESH = """
DELETE FROM dealer_lookup;
INSERT INTO dealer_lookup(warehouse_code, key, short_name, region, route)
SELECT warehouse_code, key, short_name, region, route FROM (
  SELECT warehouse_code, key, short_name, region, route,
         ROW_NUMBER() OVER (PARTITION BY warehouse_code, key ORDER BY prio, full_name) AS rn
  FROM (
    SELECT warehouse_code, full_name AS key, short_name, region, route, 0 AS prio, full_name
      FROM dealer_map WHERE full_name IS NOT NULL AND full_name <> ''
    UNION ALL
    SELECT warehouse_code, short_name AS key, short_name, region, route, 1 AS prio, full_name
      FROM dealer_map WHERE short_name IS NOT NULL AND short_name <> ''
  )
) WHERE rn = 1;
"""


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str():
    return datetime.now().strftime("%Y-%m-%d")


#: WAL 上限：超过后 checkpoint 会把日志截断到这个大小，避免 WAL 只增不减
#: （线上曾出现 974MB 的 -wal，拖慢写入并加剧内存压力）。
WAL_SIZE_LIMIT = 64 * 1024 * 1024
#: 写锁重试的默认截止时间（秒）：后台长任务撞上扫描/备份时宁可等待也不失败。
LOCK_DEADLINE_SEC = 600.0
#: 启动时 WAL 超过这个大小就做一次 TRUNCATE checkpoint。
WAL_TRUNCATE_THRESHOLD = 256 * 1024 * 1024
#: SQLite 页缓存（负值按 KiB 计）：8MB/连接。
#: 每个请求线程都会持有自己的连接（keep-alive 期间常驻），缓存按连接独立分配：
#: 128MB/连接时几十个连接即可耗尽 2GB 内存并触发 OOM/换页抖动，故压到 8MB。
SQLITE_CACHE_SIZE_KIB = -8192
#: 内存映射 I/O：默认关闭。多连接各自 mmap 会把大量文件页计入进程 RSS，
#: 在 2GB 小内存机器上加剧内存压力；读路径走普通 pread + 页缓存即可。
SQLITE_MMAP_SIZE = 0
#: SQLite 内部排序/分组并行线程数（大 ORDER BY / GROUP BY 受益）。
SQLITE_THREADS = 4

_log_hook = None


def set_log_hook(fn):
    """注册日志函数（api 层启动时注入 runtime.log_line，backend 不反向依赖 api）。"""
    global _log_hook
    _log_hook = fn


def _log(message):
    hook = _log_hook
    if hook is None:
        return
    try:
        hook(message)
    except Exception:  # noqa: BLE001
        pass


def log(message):
    """给 backend 模块写一行运行日志（走 api.runtime.log_line 注入的钩子）。"""
    _log(message)


class DatabaseBusy(RuntimeError):
    """等待写锁超时：调用方应转成用户能看懂的提示，而不是裸 SQLite 文案。"""

    def __init__(self, message, waited=0.0):
        super().__init__(message)
        self.waited = waited


def _is_locked(exc):
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


def retry_locked(fn, deadline=LOCK_DEADLINE_SEC, label="写库"):
    """执行 fn()；遇到 SQLITE_BUSY / database is locked 时退避重试到 deadline。

    auto-commit 连接上的单条写入本来就会等 busy_timeout，但长事务/SQLite 判定
    锁冲突时可能直接抛错。这里显式重试，保证后台导入这类幂等写入最终成功。
    """
    started = time.time()
    delay = 0.2
    attempts = 0
    while True:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            if not _is_locked(exc):
                raise
            attempts += 1
            waited = time.time() - started
            if waited >= deadline:
                raise DatabaseBusy(
                    "数据库正忙：%s 等待写锁超过 %.0f 秒（%s）" % (label, waited, exc),
                    waited=waited,
                )
            if attempts == 1:
                _log("%s：数据库被占用，开始自动重试（%s）" % (label, exc))
            elif attempts % 20 == 0:
                _log("%s：仍在等待写锁（已 %.0f 秒）" % (label, waited))
            time.sleep(min(delay, max(0.0, deadline - waited)))
            delay = min(delay * 1.5, 1.0)


def wal_path():
    return DB_PATH + "-wal"


def _wal_bytes():
    try:
        return os.path.getsize(wal_path())
    except OSError:
        return 0


def wal_checkpoint(conn, mode="PASSIVE"):
    """尽力把 WAL 合并回主库并（TRUNCATE 时）截断文件；失败不影响主流程。"""
    try:
        row = conn.execute("PRAGMA wal_checkpoint(%s)" % mode).fetchone()
        result = {"mode": mode, "result": list(row) if row is not None else None}
        size = _wal_bytes()
        if size > WAL_SIZE_LIMIT:
            _log("WAL 仍偏大：%.0f MB（mode=%s）" % (size / 1048576.0, mode))
        return result
    except Exception as exc:  # noqa: BLE001
        _log("WAL checkpoint 失败（%s）：%s" % (mode, exc))
        return {"mode": mode, "error": str(exc)}


def ensure_wal_bounded(conn):
    """启动时 WAL 异常膨胀就做一次 TRUNCATE checkpoint（正常情况直接跳过）。"""
    size = _wal_bytes()
    if size <= WAL_TRUNCATE_THRESHOLD:
        return {"wal_bytes": size, "skipped": True}
    _log("启动检查：WAL 已达 %.0f MB，执行 wal_checkpoint(TRUNCATE)" % (size / 1048576.0))
    wal_checkpoint(conn, "TRUNCATE")
    return {"wal_bytes": _wal_bytes(), "skipped": False}


def connect(timeout=20):
    """返回当前线程的连接（自动创建并建表）；timeout 是写锁等待秒数。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        # journal_mode 是持久化属性：已是 WAL 时不要再执行写式 PRAGMA，
        # 否则每次新建连接都要抢独占锁，遇到并发写入会直接 database is locked。
        mode_row = conn.execute("PRAGMA journal_mode").fetchone()
        if not mode_row or str(mode_row[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
        try:
            # 立即截断到上限，避免 WAL 无限增长（旧库重启时立即生效）。
            conn.execute("PRAGMA journal_size_limit=%d" % WAL_SIZE_LIMIT)
        except sqlite3.Error:
            pass
        try:
            # 关闭 commit 时的自动 checkpoint：大事务（finalize/apply）的 commit 不再
            # 顺带做几百毫秒到数秒的 WAL 回写，改由后台 wal_keeper_loop 定期 PASSIVE 收敛。
            conn.execute("PRAGMA wal_autocheckpoint=0")
        except sqlite3.Error:
            pass
        # 临时表/排序溢写强制走内存，不依赖 OS 临时目录（%TEMP%）。
        # SQLite 默认 temp_store=0（文件临时表）：GROUP BY / ORDER BY 大结果集时排序器
        # 会溢写到 %TEMP% 下的临时文件；部署机上 %TEMP% 不可用（受限服务账户、沙箱等）时
        # SQLite 打不开临时文件就抛 SQLITE_CANTOPEN，表现为 "unable to open database file"，
        # 让 /api/meta、/api/sources 这类只读查询整站 500。
        conn.execute("PRAGMA temp_store=MEMORY")
        _apply_perf_pragmas(conn)
        _local.conn = conn
    return conn


def _apply_perf_pragmas(conn):
    """SQLite 内存与 I/O 调优（幂等；个别参数在精简构建上不可用时忽略）。"""
    for sql in (
        "PRAGMA cache_size=%d" % SQLITE_CACHE_SIZE_KIB,
        "PRAGMA mmap_size=%d" % SQLITE_MMAP_SIZE,
        "PRAGMA threads=%d" % SQLITE_THREADS,
    ):
        try:
            conn.execute(sql)
        except sqlite3.Error:
            pass


# ===== M1：DM 暂存正文独立库 =====
# 暂存分片（含未压缩正文）与已提交批次的 rows 正文只用于落账/审计重放，放在独立
# dm_staging.db：主库写入不再被几百 MB 的暂存正文拖慢，备份只带主库，落账后直接删正文。
# 回退开关：环境变量 DM_STAGING_FILE 显式设为空串时回主库（旧的同库行为）。
STAGING_SCHEMA = """
CREATE TABLE IF NOT EXISTS dm_sync_chunks (
  run_id TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  row_start INTEGER NOT NULL,
  row_count INTEGER NOT NULL,
  rows_sha256 TEXT NOT NULL,
  rows_json TEXT NOT NULL,
  received_at TEXT NOT NULL,
  PRIMARY KEY (run_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS ix_dm_sync_chunks_run_start ON dm_sync_chunks(run_id, row_start);

CREATE TABLE IF NOT EXISTS dm_sync_rows (
  run_id TEXT NOT NULL,
  row_index INTEGER NOT NULL,
  row_json TEXT NOT NULL,
  PRIMARY KEY (run_id, row_index)
);
"""


def staging_db_path():
    """暂存库路径；显式设置 DM_STAGING_FILE='' 表示回退到主库。"""
    if "DM_STAGING_FILE" in os.environ:
        value = str(os.environ.get("DM_STAGING_FILE") or "").strip()
        return value or None
    return os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "dm_staging.db")


def staging_connect(timeout=20):
    """当前线程的暂存库连接；路径随 DB_PATH 变化自动重开（测试隔离需要）。"""
    path = staging_db_path()
    if path is None:
        return connect(timeout=timeout)
    conn = getattr(_local, "staging_conn", None)
    if conn is not None and getattr(_local, "staging_conn_path", None) == path:
        return conn
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.staging_conn = None
        _local.staging_conn_path = None
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    mode_row = conn.execute("PRAGMA journal_mode").fetchone()
    if not mode_row or str(mode_row[0]).lower() != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
    try:
        conn.execute("PRAGMA journal_size_limit=%d" % WAL_SIZE_LIMIT)
    except sqlite3.Error:
        pass
    conn.execute("PRAGMA temp_store=MEMORY")
    _apply_perf_pragmas(conn)
    conn.executescript(STAGING_SCHEMA)
    _local.staging_conn = conn
    _local.staging_conn_path = path
    return conn


def close_staging():
    conn = getattr(_local, "staging_conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    _local.staging_conn = None
    _local.staging_conn_path = None


def _migrate_legacy_staging(conn, stage):
    """一次性把主库里尚未落账的 rows/chunks 搬到暂存库，并删掉主库里的旧暂存正文。

    生产 2026-12-30 M0 清理后这两张表为空，这里是空操作；其他仍有旧数据的库首次
    启动时自动迁移。已落账批次的残留正文不需要搬（启动清理会直接删掉旧表行）。
    """
    if stage is conn:
        return
    try:
        n_rows = conn.execute("SELECT COUNT(*) AS c FROM dm_sync_rows").fetchone()["c"]
        n_chunks = conn.execute("SELECT COUNT(*) AS c FROM dm_sync_chunks").fetchone()["c"]
    except sqlite3.Error:
        return
    if not n_rows and not n_chunks:
        return
    applied = {r["run_id"] for r in conn.execute("SELECT run_id FROM dm_ledger_applies").fetchall()}
    run_ids = set()
    for table in ("dm_sync_rows", "dm_sync_chunks"):
        for r in conn.execute("SELECT DISTINCT run_id FROM " + table).fetchall():
            if r["run_id"] not in applied:
                run_ids.add(r["run_id"])
    for rid in run_ids:
        rows = conn.execute(
            "SELECT row_index, row_json FROM dm_sync_rows WHERE run_id=? ORDER BY row_index", (rid,)
        ).fetchall()
        if rows:
            with transaction(stage):
                stage.executemany(
                    "INSERT OR IGNORE INTO dm_sync_rows(run_id,row_index,row_json) VALUES(?,?,?)",
                    [(rid, r["row_index"], r["row_json"]) for r in rows],
                )
        chunks = conn.execute(
            "SELECT chunk_index,row_start,row_count,rows_sha256,rows_json,received_at "
            "FROM dm_sync_chunks WHERE run_id=?", (rid,)
        ).fetchall()
        if chunks:
            with transaction(stage):
                stage.executemany(
                    "INSERT OR IGNORE INTO dm_sync_chunks"
                    "(run_id,chunk_index,row_start,row_count,rows_sha256,rows_json,received_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    [(rid, c["chunk_index"], c["row_start"], c["row_count"], c["rows_sha256"],
                      c["rows_json"], c["received_at"]) for c in chunks],
                )
    with transaction(conn):
        conn.execute("DELETE FROM dm_sync_rows")
        conn.execute("DELETE FROM dm_sync_chunks")
    _log("DM 暂存正文已迁移到独立库：%d 个待处理批次（%d 行 / %d 分片）"
         % (len(run_ids), n_rows, n_chunks))


def init_db():
    conn = connect()
    conn.executescript(SCHEMA)
    _migrate(conn)
    _ensure_column(conn, "inbound_lines", "updated_at", "TEXT")
    try:
        # 入库规范行物化表补 authority（老库首次启动）：已收货未上架等 DM 口径需按
        # authority 过滤；加列后清状态，让下次读取按新列重建一次。
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(inbound_canonical)")}
        if "authority" not in cols:
            conn.execute("ALTER TABLE inbound_canonical ADD COLUMN authority TEXT")
            conn.execute("DELETE FROM inbound_canonical_state")
    except Exception as exc:  # noqa: BLE001 - 物化不可用不阻断启动
        _log("inbound_canonical.authority 迁移失败（继续启动）：%s" % exc)
    try:
        # M2：多仓读路径组合索引（按仓 + 日期/状态），幂等；老库首次启动补建
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ship_wh_biz ON ship_lines(warehouse_code, biz_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ship_wh_status ON ship_lines(warehouse_code, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ship_wh_order_date ON ship_lines(warehouse_code, order_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ship_wh_biz_wave ON ship_lines(warehouse_code, biz_date, wave_no)")
        # 覆盖索引：看板聚合只读索引即可完成，避免回表读整行（S2）
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_ship_wh_biz_cover "
            "ON ship_lines(warehouse_code, biz_date, wave_no, status, qty, amount)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_ship_wh_order_date_cover "
            "ON ship_lines(warehouse_code, order_date, wave_no, status, qty, amount)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS ix_tms_wave_cover ON tms_status(wave_no, status, carrier)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_wave_reg_date_active "
            "ON wave_registry(biz_date, deleted_at, wave_no)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS ix_inbound_wh_biz ON inbound_lines(warehouse_code, biz_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_inbound_wh_status ON inbound_lines(warehouse_code, erp_status)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_inbound_wh_recv ON inbound_lines(warehouse_code, recv_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_inbound_wh_put ON inbound_lines(warehouse_code, put_date)")
    except Exception as exc:  # noqa: BLE001 - 索引补建失败不阻断启动
        _log("组合索引补建失败（继续启动）：%s" % exc)
    try:
        _migrate_legacy_staging(conn, staging_connect())
    except Exception as exc:  # noqa: BLE001
        # 暂存库不可用不应阻断主库启动；DM 接口会在访问时再次报错。
        _log("DM 暂存库初始化失败（主库继续启动）：%s" % exc)
    ensure_views(conn)
    from backend.core import warehouses

    warehouses.ensure_seeded(conn)
    _ensure_data_versions(conn)
    try:
        # 汇总立方体首次启用：把历史业务日标记为待刷新（按需惰性重算，不阻塞启动）。
        if get_meta(conn, "agg_ship_kpi_v1") != "1":
            conn.execute(
                "INSERT OR IGNORE INTO agg_dirty(table_name, biz_date) "
                "SELECT 'ship_kpi', biz_date FROM wave_registry "
                "WHERE biz_date IS NOT NULL AND biz_date <> '' "
                "UNION SELECT 'ship_kpi', biz_date FROM ship_lines "
                "WHERE biz_date IS NOT NULL AND biz_date <> ''"
            )
            set_meta(conn, "agg_ship_kpi_v1", "1")
    except sqlite3.Error as exc:
        _log("发运 KPI 汇总表初始化失败（继续启动）：%s" % exc)
    return conn


def refresh_dealer_lookup(conn):
    """按 dealer_map 重建经销商查找表（361 行，毫秒级）。

    经销商线路变化会影响发运维度汇总的 route，只有内容真的变了才把历史业务日
    标脏（避免每次启动都全量重算）。
    """
    try:
        old_rows = [
            tuple(r) for r in conn.execute(
                "SELECT warehouse_code, key, short_name, region, route FROM main.dealer_lookup "
                "ORDER BY warehouse_code, key"
            ).fetchall()
        ]
    except sqlite3.Error:
        old_rows = None
    conn.executescript(DEALER_LOOKUP_REFRESH)
    try:
        new_rows = [
            tuple(r) for r in conn.execute(
                "SELECT warehouse_code, key, short_name, region, route FROM main.dealer_lookup "
                "ORDER BY warehouse_code, key"
            ).fetchall()
        ]
    except sqlite3.Error:
        new_rows = None
    if old_rows is not None and new_rows is not None and old_rows != new_rows:
        try:
            conn.execute(
                "INSERT INTO agg_dirty(table_name, biz_date) "
                "SELECT 'ship_kpi', biz_date FROM main.wave_registry "
                "WHERE deleted_at IS NULL AND biz_date IS NOT NULL AND biz_date <> '' "
                "AND NOT EXISTS (SELECT 1 FROM agg_dirty d WHERE d.table_name='ship_kpi' "
                "AND d.biz_date = wave_registry.biz_date)"
            )
        except sqlite3.Error:
            pass


def ensure_views(conn):
    """幂等迁移并刷新经销商查找表（dealer_map 变更后口径立即生效）。"""
    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='dealer_lookup'"
    ).fetchone()
    if row and row["type"] == "view":
        conn.execute("DROP VIEW dealer_lookup")
    conn.executescript(DEALER_LOOKUP_DDL)
    refresh_dealer_lookup(conn)


def _ensure_column(conn, table, column, decl):
    """幂等加列（老库升级用）。"""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(%s)" % table)}
    if column not in cols:
        conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))


def _migrate(conn):
    """老库升级。

    1. 发运明细唯一键收敛为 (wms单号,行号)：同一行的订单组号变化时更新原行，
       不生成重复行；旧库先按最新来源去重。
    2. 人员列（拣货人/复核人/组波人）：人工作业量统计需要。
    3. 看板页槽位 page_key：让"发布为公共"能替换导航页。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_ship_line'"
    ).fetchone()
    old_index = bool(row and row["sql"] and "group_no" in row["sql"])
    if old_index:
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            backup = os.path.join(BACKUP_DIR, "dashboard_before_ship_identity.db")
            if os.path.isfile(DB_PATH) and not os.path.isfile(backup):
                shutil.copy2(DB_PATH, backup)
                print("已备份数据库：%s" % backup, file=sys.stderr)
        except OSError:
            pass
        conn.execute("DROP INDEX IF EXISTS ux_ship_line")
        before = conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"]
        conn.execute(
            "DELETE FROM ship_lines WHERE id NOT IN ("
            " SELECT id FROM ("
            "  SELECT id, ROW_NUMBER() OVER ("
            "   PARTITION BY wms_no, line_no "
            "   ORDER BY src_file_id DESC, updated_at DESC, id DESC"
            "  ) AS rn FROM ship_lines"
            " ) WHERE rn=1"
            ")"
        )
        after = conn.execute("SELECT COUNT(*) AS c FROM ship_lines").fetchone()["c"]
        conn.execute("CREATE UNIQUE INDEX ux_ship_line ON ship_lines(wms_no, line_no)")
        print("发运明细唯一键迁移：%d -> %d 行" % (before, after), file=sys.stderr)
    _ensure_column(conn, "source_files", "biz_dates", "TEXT")
    # 订单组覆盖扩展：经销商名称 / 行数 / 金额也可手工修正（v15）
    _ensure_column(conn, "order_overrides", "dealer_override", "TEXT")
    _ensure_column(conn, "order_overrides", "lines_override", "INTEGER")
    _ensure_column(conn, "order_overrides", "amount_override", "REAL")
    _ensure_column(conn, "battery_dealer_map", "dealer_short", "TEXT")
    try:
        if get_meta(conn, "overdue_table_widget_v1") != "1":
            for dash in conn.execute("SELECT id, layout_json FROM dashboards").fetchall():
                try:
                    layout = json.loads(dash["layout_json"] or "{}")
                except ValueError:
                    continue
                touched = False
                for widget in layout.get("widgets") or []:
                    title = str(widget.get("title") or "")
                    spec = widget.get("spec") or {}
                    if widget.get("type") == "alert" and spec.get("dataset") == "alerts" and any(
                        word in title for word in ("超期", "超时", "未复核")
                    ):
                        widget["type"] = "table"
                        widget["spec"] = {"dataset": "overdue", "limit": 200}
                        touched = True
                if touched:
                    conn.execute("UPDATE dashboards SET layout_json=?, updated_at=? WHERE id=?",
                                 (json.dumps(layout, ensure_ascii=False), now_str(), dash["id"]))
            set_meta(conn, "overdue_table_widget_v1", "1")
    except sqlite3.Error:
        pass
    _ensure_column(conn, "battery_confirmations", "reg_date", "TEXT")
    _ensure_column(conn, "battery_daily_archive", "reg_date", "TEXT")
    conn.execute("UPDATE battery_confirmations SET reg_date=substr(confirmed_at,1,10) "
                 "WHERE (reg_date IS NULL OR reg_date='') AND confirmed_at IS NOT NULL")
    conn.execute("UPDATE battery_daily_archive SET reg_date=biz_date WHERE reg_date IS NULL OR reg_date=''")
    # 系统订单/已登记四张卡：补齐“较上日比较”配置（只改属性，不覆盖布局）
    try:
        if get_meta(conn, "compare_cards_v1") != "1":
            changed = 0
            for dash in conn.execute("SELECT id, layout_json FROM dashboards").fetchall():
                try:
                    layout = json.loads(dash["layout_json"] or "{}")
                except ValueError:
                    continue
                touched = False
                for widget in layout.get("widgets") or []:
                    if widget.get("type") != "kpi":
                        continue
                    spec = widget.get("spec") or {}
                    metrics = spec.get("metrics") or []
                    if spec.get("dataset") == "coverage" and any(
                        m in ("rows", "amount", "registered_lines", "registered_amount") for m in metrics
                    ):
                        if not spec.get("compare"):
                            spec["compare"] = True
                            widget["spec"] = spec
                            touched = True
                if touched:
                    conn.execute(
                        "UPDATE dashboards SET layout_json=?, updated_at=? WHERE id=?",
                        (json.dumps(layout, ensure_ascii=False), now_str(), dash["id"]),
                    )
                    changed += 1
            set_meta(conn, "compare_cards_v1", "1")
            if changed:
                print("已为 %d 个看板的系统订单/已登记卡片启用较上日比较" % changed, file=sys.stderr)
    except sqlite3.Error:
        pass
    # 总览补“今日动力电池登记”表格组件（保留原布局，只追加缺失组件）
    try:
        if get_meta(conn, "battery_table_widget_v1") != "1":
            for dash in conn.execute("SELECT id, layout_json FROM dashboards WHERE page_key='overview'").fetchall():
                try:
                    layout = json.loads(dash["layout_json"] or "{}")
                except ValueError:
                    continue
                widgets = layout.get("widgets") or []
                if any((w.get("spec") or {}).get("dataset") == "battery" for w in widgets):
                    continue
                max_y = max([(w.get("y") or 0) + (w.get("h") or 0) for w in widgets] or [0])
                widgets.append({
                    "id": "pg-ov-battery", "type": "table", "title": "今日动力电池登记",
                    "spec": {"dataset": "battery", "limit": 200},
                    "x": 0, "y": max_y + 1, "w": 12, "h": 7,
                })
                layout["widgets"] = widgets
                conn.execute("UPDATE dashboards SET layout_json=?, updated_at=? WHERE id=?",
                             (json.dumps(layout, ensure_ascii=False), now_str(), dash["id"]))
            set_meta(conn, "battery_table_widget_v1", "1")
    except sqlite3.Error:
        pass
    _ensure_column(conn, "ship_lines", "pick_person", "TEXT")
    _ensure_column(conn, "ship_lines", "erp_required", "TEXT")
    _ensure_column(conn, "ship_lines", "erp_status", "TEXT")
    _ensure_column(conn, "ship_lines", "erp_message", "TEXT")
    _ensure_column(conn, "ship_lines", "erp_time", "TEXT")
    _ensure_column(conn, "source_archive", "stored_bytes", "INTEGER DEFAULT 0")
    _ensure_column(conn, "ship_lines", "check_person", "TEXT")
    _ensure_column(conn, "ship_lines", "wave_person", "TEXT")
    _ensure_column(conn, "dashboards", "page_key", "TEXT")
    _ensure_column(conn, "users", "pwd_is_default", "INTEGER DEFAULT 0")
    # 人工作业量归档：补「收货/上架」四类作业的金额列（老库升级）
    _ensure_column(conn, "labor_archive", "pick_amount", "REAL DEFAULT 0")
    _ensure_column(conn, "labor_archive", "check_amount", "REAL DEFAULT 0")
    _ensure_column(conn, "labor_archive", "receive_amount", "REAL DEFAULT 0")
    _ensure_column(conn, "labor_archive", "putaway_amount", "REAL DEFAULT 0")
    _ensure_column(conn, "labor_archive", "amount", "REAL DEFAULT 0")
    # v18：dealers.xlsx 增加「动力电池」sheet，旧文件台账会因未变化跳过，强制重扫一次
    try:
        if get_meta(conn, "battery_dealer_import_v1") != "1":
            conn.execute("UPDATE source_files SET mtime=0 WHERE name = 'dealers.xlsx'")
            set_meta(conn, "battery_dealer_import_v1", "1")
    except sqlite3.Error:
        pass
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ship_pick_person ON ship_lines(pick_person)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_ship_check_person ON ship_lines(check_person)")
    except sqlite3.Error:
        pass

    # 人效工时：默认相邻间隔阈值 30 分钟 + 默认午休 12:00-13:00（只在为空时种一次）
    try:
        if not conn.execute("SELECT 1 FROM work_breaks LIMIT 1").fetchone():
            conn.execute(
                "INSERT INTO work_breaks(start_time, end_time, enabled, note, updated_at) "
                "VALUES('12:00','13:00',1,'午休',?)",
                (now_str(),),
            )
        if get_meta(conn, "labor_gap_minutes") is None:
            set_meta(conn, "labor_gap_minutes", "30")
    except sqlite3.Error:
        pass

    # 人工校正工时：加 role（拣货/复核分开），唯一键变成 (日期, 人, 工种)
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(labor_adjust)")}
    if cols and "role" not in cols:
        conn.executescript(
            """
            ALTER TABLE labor_adjust RENAME TO labor_adjust_old;
            CREATE TABLE labor_adjust (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              biz_date TEXT NOT NULL,
              person TEXT NOT NULL,
              role TEXT NOT NULL DEFAULT 'all',
              hours REAL,
              note TEXT,
              updated_by INTEGER,
              updated_at TEXT,
              UNIQUE(biz_date, person, role)
            );
            INSERT INTO labor_adjust(id, biz_date, person, role, hours, note, updated_by, updated_at)
              SELECT id, biz_date, person, 'all', hours, note, updated_by, updated_at
              FROM labor_adjust_old;
            DROP TABLE labor_adjust_old;
            """
        )

    # 波次登记 / 候选备注 / 订单组覆盖补仓库维度（旧数据统一归属 WMWHSE1）。
    # 必须先于其它重建表的迁移：新 SCHEMA 里的 agg 触发器引用 wr.warehouse_code，
    # 旧库若尚未补该列，后续 ALTER TABLE RENAME 会因触发器校验失败而中断启动。
    _migrate_wave_scope(conn)
    # 人效配置按仓库隔离（旧数据统一归属 WMWHSE1）。
    _migrate_labor_config_scope(conn)

    # 权限点与导航对齐（v19）：移除已下线的作业进度/趋势，出库归档独立授权。
    try:
        if get_meta(conn, "perm_nav_v2") != "1":
            conn.execute(
                "DELETE FROM user_permissions WHERE perm_code IN ('page.progress','page.trend')"
            )
            conn.execute(
                "DELETE FROM group_permissions WHERE perm_code IN ('page.progress','page.trend')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO user_permissions(user_id, perm_code, effect) "
                "SELECT user_id, 'page.outbound', 'allow' FROM user_permissions "
                "WHERE perm_code='page.sources' AND effect='allow'"
            )
            conn.execute(
                "INSERT OR IGNORE INTO group_permissions(group_id, perm_code, effect) "
                "SELECT group_id, 'page.outbound', 'allow' FROM group_permissions "
                "WHERE perm_code='page.sources' AND effect='allow'"
            )
            set_meta(conn, "perm_nav_v2", "1")
    except sqlite3.Error:
        pass

    # 总部全国视野权限解耦（方案 A）：一次性给存量管理员/管理员组补授 scope.all_warehouses。
    # 仅执行一次，避免后续新建的分公司管理员（显式 deny scope.all_warehouses）被误升权。
    try:
        if get_meta(conn, "scope_all_warehouses_v1") != "1":
            conn.execute(
                "INSERT OR IGNORE INTO user_permissions(user_id, perm_code, effect) "
                "SELECT user_id, 'scope.all_warehouses', 'allow' FROM user_permissions "
                "WHERE perm_code='action.users.manage' AND effect='allow'"
            )
            conn.execute(
                "INSERT OR IGNORE INTO group_permissions(group_id, perm_code, effect) "
                "SELECT group_id, 'scope.all_warehouses', 'allow' FROM group_permissions "
                "WHERE perm_code='action.users.manage' AND effect='allow'"
            )
            set_meta(conn, "scope_all_warehouses_v1", "1")
    except sqlite3.Error:
        pass

    # 预警模板：模板里配置的预警时间即实际提醒时间（绝对时间，不再按下班时间换算）。
    # 历史行没有 warn_time，统一补 17:00；此后以配置值为准。
    _ensure_column(conn, "alert_template_lines", "warn_time", "TEXT")
    conn.execute(
        "UPDATE alert_template_lines SET warn_time='17:00' "
        "WHERE warn_time IS NULL OR TRIM(warn_time)=''"
    )

    # 始终保证有一套默认模板；首次种「标准模板」并带兜底行
    try:
        has_default = conn.execute(
            "SELECT 1 FROM alert_templates WHERE is_default=1 LIMIT 1"
        ).fetchone()
        if not has_default:
            row = conn.execute("SELECT id FROM alert_templates ORDER BY id LIMIT 1").fetchone()
            if row:
                conn.execute("UPDATE alert_templates SET is_default=1 WHERE id=?", (row["id"],))
            else:
                cur = conn.execute(
                    "INSERT INTO alert_templates(name, is_default, updated_at) "
                    "VALUES('标准模板', 1, ?)",
                    (now_str(),),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO alert_template_lines(template_id, route, lead_minutes, warn_time) "
                    "VALUES(?, '', 0, '17:00')",
                    (cur.lastrowid,),
                )
    except sqlite3.Error:
        pass

    # 经销商映射 / 库区名称 / 查找表按仓库拆分（旧数据统一归属 WMWHSE1）。
    _migrate_config_scope(conn)
    # 预警配置（线路设置/负责人/模板/排班/通知）按仓库拆分（旧数据 WMWHSE1）。
    _migrate_alert_config_scope(conn)
    # 看板布局按仓库拆分（旧数据 WMWHSE1）。
    _migrate_dashboard_scope(conn)
    # M2 统一账本迁移（仓库维度 / 更新权 / 事实键 / 索引与触发器）。
    # 放在 _migrate 末尾，保证沿用旧测试脚手架（executescript(SCHEMA); _migrate）的库
    # 也具备完整的新唯一键，而不是只有 _migrate_ledger 单独调用时才升级。
    _migrate_ledger(conn)
    # 分仓调拨计划全局权限：一次性给存量计划使用者/总部账号补授，后续新账号需显式授权。
    try:
        if get_meta(conn, "plan_global_scope_v1") != "1":
            conn.execute(
                "INSERT OR IGNORE INTO user_permissions(user_id, perm_code, effect) "
                "SELECT DISTINCT user_id, 'scope.plan.global', 'allow' FROM user_permissions "
                "WHERE perm_code IN ('page.plan', 'scope.all_warehouses', 'action.users.manage') "
                "AND effect='allow'"
            )
            set_meta(conn, "plan_global_scope_v1", "1")
    except sqlite3.Error:
        pass
    # M3 收尾：旧归档表补仓库维度，旧数据统一归属 WMWHSE1。
    _migrate_archive_scope(conn)
    # DM 批次日窗口时区：保留创建当时生效的 ±HH:MM，历史批次只回填空值。
    _migrate_dm_window_offsets(conn)


def _rebuild_table(conn, table, ddl, indexes=None):
    """按新 DDL 重建表并原样复制同名列，缺失列走新表默认值（幂等迁移用）。"""
    tmp = table + "__wh_new"
    with transaction(conn):
        conn.execute("DROP TABLE IF EXISTS %s" % tmp)
        conn.execute(ddl.format(tmp=tmp))
        old_cols = _table_columns(conn, table)
        new_cols = _table_columns(conn, tmp)
        copy_cols = [c for c in old_cols if c in new_cols]
        cols_sql = ", ".join(copy_cols)
        conn.execute(
            "INSERT INTO %s (%s) SELECT %s FROM %s" % (tmp, cols_sql, cols_sql, table)
        )
        conn.execute("DROP TABLE %s" % table)
        conn.execute("ALTER TABLE %s RENAME TO %s" % (tmp, table))
        for index_sql in indexes or []:
            conn.execute(index_sql)


def _migrate_dashboard_scope(conn):
    """看板布局按仓库隔离（旧数据统一归属 WMWHSE1）。"""
    _ensure_column(conn, "dashboards", "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
    conn.execute(
        "UPDATE dashboards SET warehouse_code='WMWHSE1' "
        "WHERE warehouse_code IS NULL OR TRIM(warehouse_code)=''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_dashboards_wh_page "
        "ON dashboards(warehouse_code, page_key, owner_user_id)"
    )


def _migrate_alert_config_scope(conn):
    """预警配置按仓库隔离（旧数据统一归属 WMWHSE1）。"""
    _ensure_column(conn, "notifications", "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
    conn.execute(
        "UPDATE notifications SET warehouse_code='WMWHSE1' "
        "WHERE warehouse_code IS NULL OR TRIM(warehouse_code)=''"
    )
    specs = [
        (
            "route_settings",
            """CREATE TABLE {tmp} (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  route TEXT NOT NULL,
  deadline TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, route)
)""",
            [],
        ),
        (
            "route_owners",
            """CREATE TABLE {tmp} (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  route TEXT NOT NULL,
  user_id INTEGER NOT NULL,
  PRIMARY KEY(warehouse_code, route, user_id)
)""",
            [],
        ),
        (
            "alert_templates",
            """CREATE TABLE {tmp} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  name TEXT NOT NULL,
  is_default INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT,
  UNIQUE(warehouse_code, name)
)""",
            [],
        ),
        (
            "warehouse_shifts",
            """CREATE TABLE {tmp} (
  biz_date TEXT NOT NULL,
  warehouse TEXT NOT NULL,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  off_time TEXT,
  template_id INTEGER,
  updated_at TEXT,
  PRIMARY KEY (biz_date, warehouse, warehouse_code)
)""",
            [],
        ),
    ]
    for table, ddl, indexes in specs:
        cols = _table_columns(conn, table)
        if cols and "warehouse_code" not in cols:
            _rebuild_table(conn, table, ddl, indexes)


def _migrate_labor_config_scope(conn):
    """人效配置按仓库隔离：休息时段/名单/校正/备注补 warehouse_code（旧数据 WMWHSE1）。"""
    _ensure_column(conn, "work_breaks", "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
    conn.execute(
        "UPDATE work_breaks SET warehouse_code='WMWHSE1' "
        "WHERE warehouse_code IS NULL OR TRIM(warehouse_code)=''"
    )
    specs = [
        (
            "labor_group_members",
            """CREATE TABLE {tmp} (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  person TEXT NOT NULL,
  group_key TEXT NOT NULL,
  note TEXT,
  created_by INTEGER,
  created_at TEXT,
  PRIMARY KEY(warehouse_code, person)
)""",
            [
                "CREATE INDEX IF NOT EXISTS ix_labor_group_members_group "
                "ON labor_group_members(group_key)",
            ],
        ),
        (
            "labor_adjust",
            """CREATE TABLE {tmp} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  person TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'all',
  hours REAL,
  note TEXT,
  updated_by INTEGER,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  UNIQUE(biz_date, person, role, warehouse_code)
)""",
            [],
        ),
        (
            "labor_remarks",
            """CREATE TABLE {tmp} (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  biz_date TEXT NOT NULL,
  person TEXT NOT NULL,
  note TEXT,
  updated_by INTEGER,
  updated_at TEXT,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  UNIQUE(biz_date, person, warehouse_code)
)""",
            [],
        ),
    ]
    for table, ddl, indexes in specs:
        cols = _table_columns(conn, table)
        if cols and "warehouse_code" not in cols:
            _rebuild_table(conn, table, ddl, indexes)
    legacy = get_meta(conn, "labor_gap_minutes")
    if legacy is not None and get_meta(conn, "labor_gap_minutes:WMWHSE1") is None:
        set_meta(conn, "labor_gap_minutes:WMWHSE1", legacy)


def _migrate_config_scope(conn):
    """经销商映射 / 库区显示名 / 经销商查找表按仓库拆分（旧数据归属 WMWHSE1）。"""
    cols = _table_columns(conn, "dealer_map")
    if cols and "warehouse_code" not in cols:
        with transaction(conn):
            conn.execute("ALTER TABLE dealer_map RENAME TO dealer_map_old")
            conn.execute(
                "CREATE TABLE dealer_map ("
                " warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',"
                " full_name TEXT NOT NULL,"
                " short_name TEXT,"
                " region TEXT,"
                " route TEXT,"
                " updated_at TEXT,"
                " PRIMARY KEY(warehouse_code, full_name))"
            )
            conn.execute(
                "INSERT INTO dealer_map(warehouse_code, full_name, short_name, region, route, updated_at) "
                "SELECT 'WMWHSE1', full_name, short_name, region, route, updated_at FROM dealer_map_old"
            )
            conn.execute("DROP TABLE dealer_map_old")

    cols = _table_columns(conn, "zone_names")
    if cols and "warehouse_code" not in cols:
        with transaction(conn):
            conn.execute("ALTER TABLE zone_names RENAME TO zone_names_old")
            conn.execute(
                "CREATE TABLE zone_names ("
                " warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',"
                " zone TEXT NOT NULL,"
                " display_name TEXT NOT NULL,"
                " updated_at TEXT,"
                " PRIMARY KEY(warehouse_code, zone))"
            )
            conn.execute(
                "INSERT INTO zone_names(warehouse_code, zone, display_name, updated_at) "
                "SELECT 'WMWHSE1', zone, display_name, updated_at FROM zone_names_old"
            )
            conn.execute("DROP TABLE zone_names_old")

    row = conn.execute(
        "SELECT type FROM sqlite_master WHERE type='table' AND name='dealer_lookup'"
    ).fetchone()
    if row:
        cols = _table_columns(conn, "dealer_lookup")
        if "warehouse_code" not in cols:
            conn.execute("DROP TABLE dealer_lookup")
            conn.executescript(DEALER_LOOKUP_DDL)
            refresh_dealer_lookup(conn)

    # 动力电池地址映射 / 历史登记表升级为带仓库维度的复合主键。
    specs = [
        (
            "battery_dealer_map",
            """CREATE TABLE {tmp} (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  dealer_full TEXT NOT NULL,
  dealer_short TEXT,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  carrier TEXT,
  dest_city TEXT,
  address TEXT,
  updated_at TEXT,
  PRIMARY KEY(warehouse_code, dealer_full)
)""",
            [],
        ),
        (
            "battery_sales_history",
            """CREATE TABLE {tmp} (
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  order_no TEXT NOT NULL,
  part_code TEXT NOT NULL,
  reg_date TEXT,
  year_label TEXT,
  dealer_full TEXT,
  part_name TEXT,
  lines INTEGER DEFAULT 0,
  amount REAL DEFAULT 0,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  carrier TEXT,
  dest_city TEXT,
  address TEXT,
  source_file TEXT,
  imported_at TEXT,
  PRIMARY KEY(warehouse_code, order_no, part_code)
)""",
            [
                "CREATE INDEX IF NOT EXISTS ix_battery_history_month "
                "ON battery_sales_history(reg_date)",
            ],
        ),
    ]
    for table, ddl, indexes in specs:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        if "warehouse_code" in _pk_columns(conn, table):
            continue
        tmp = table + "__wh_new"
        with transaction(conn):
            conn.execute("DROP TABLE IF EXISTS %s" % tmp)
            conn.execute(ddl.format(tmp=tmp))
            old_cols = _table_columns(conn, table)
            new_cols = _table_columns(conn, tmp)
            copy_cols = [c for c in old_cols if c in new_cols]
            cols_sql = ", ".join(copy_cols)
            conn.execute(
                "INSERT INTO %s (%s) SELECT %s FROM %s" % (tmp, cols_sql, cols_sql, table)
            )
            conn.execute("DROP TABLE %s" % table)
            conn.execute("ALTER TABLE %s RENAME TO %s" % (tmp, table))
            for index_sql in indexes:
                conn.execute(index_sql)


def _migrate_wave_scope(conn):
    """波次登记、候选备注、订单组覆盖补仓库维度（旧数据归属 WMWHSE1）。"""
    _ensure_column(conn, "wave_registry", "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='ux_wave'"
    ).fetchone()
    old_sql = str(row["sql"] or "") if row else ""
    if row and "warehouse_code" not in old_sql:
        conn.execute("DROP INDEX IF EXISTS ux_wave")
        conn.execute(
            "CREATE UNIQUE INDEX ux_wave ON wave_registry(biz_date, warehouse_code, wave_no)"
        )
    elif not row:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_wave "
            "ON wave_registry(biz_date, warehouse_code, wave_no)"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_wave_reg_wh_date_active "
        "ON wave_registry(warehouse_code, biz_date, deleted_at, wave_no)"
    )

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(wave_candidate_notes)")}
    if cols and "warehouse_code" not in cols:
        conn.executescript(
            """
            ALTER TABLE wave_candidate_notes RENAME TO wave_candidate_notes_old;
            CREATE TABLE wave_candidate_notes (
              warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
              wave_no TEXT NOT NULL,
              note TEXT,
              updated_by INTEGER,
              updated_at TEXT,
              PRIMARY KEY(warehouse_code, wave_no)
            );
            INSERT INTO wave_candidate_notes(warehouse_code, wave_no, note, updated_by, updated_at)
              SELECT 'WMWHSE1', wave_no, note, updated_by, updated_at
              FROM wave_candidate_notes_old;
            DROP TABLE wave_candidate_notes_old;
            """
        )

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(order_overrides)")}
    if cols and "warehouse_code" not in cols:
        conn.executescript(
            """
            ALTER TABLE order_overrides RENAME TO order_overrides_old;
            CREATE TABLE order_overrides (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              biz_date TEXT NOT NULL,
              group_no TEXT NOT NULL,
              warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
              route_override TEXT,
              region_override TEXT,
              assign_override TEXT,
              dealer_override TEXT,
              lines_override INTEGER,
              amount_override REAL,
              note TEXT,
              include_flag INTEGER NOT NULL DEFAULT 1,
              updated_by INTEGER,
              updated_at TEXT,
              UNIQUE(biz_date, warehouse_code, group_no)
            );
            INSERT INTO order_overrides(id, biz_date, group_no, warehouse_code, route_override,
              region_override, assign_override, dealer_override, lines_override, amount_override,
              note, include_flag, updated_by, updated_at)
              SELECT id, biz_date, group_no, 'WMWHSE1', route_override,
                region_override, assign_override, dealer_override, lines_override, amount_override,
                note, include_flag, updated_by, updated_at
              FROM order_overrides_old;
            DROP TABLE order_overrides_old;
            """
        )
        # 重建表会连带删除 agg 触发器，重放 SCHEMA 幂等补回。
        conn.executescript(SCHEMA)


def _migrate_dm_window_offsets(conn):
    """DM 窗口时区字段升级与历史回填（幂等）。

    旧批次没有时区：默认按上线时长期使用的 +09:00；若当时已有云端调度配置审计，
    则按批次创建时间前最近一次保存的 after.schedule_utc_offset 精确回填。
    dm_ledger_applies 跟随对应批次的时区。新批次由创建接口显式写值，永不被改写。
    """
    from backend.dm_sync.timewindow import normalize_utc_offset

    _ensure_column(conn, "dm_sync_batches", "schedule_utc_offset", "TEXT")
    _ensure_column(conn, "dm_ledger_applies", "schedule_utc_offset", "TEXT")
    try:
        rows = conn.execute(
            "SELECT ts, detail FROM audit_log WHERE action='dm_sync.scheduler.update' "
            "ORDER BY ts, id"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    changes = []
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
            offset = normalize_utc_offset((detail.get("after") or {}).get("schedule_utc_offset"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not changes or changes[-1][1] != offset:
            changes.append((str(row["ts"] or ""), offset))
    batches = conn.execute(
        "SELECT rowid, created_at, schedule_utc_offset FROM dm_sync_batches"
    ).fetchall()
    for batch in batches:
        if str(batch["schedule_utc_offset"] or "").strip():
            continue
        chosen = "+09:00"
        created_at = str(batch["created_at"] or "")
        for changed_at, offset in changes:
            if changed_at and changed_at <= created_at:
                chosen = offset
            else:
                break
        conn.execute(
            "UPDATE dm_sync_batches SET schedule_utc_offset=? WHERE rowid=?",
            (chosen, batch["rowid"]),
        )
    conn.execute(
        "UPDATE dm_ledger_applies SET schedule_utc_offset=("
        " SELECT b.schedule_utc_offset FROM dm_sync_batches b"
        " WHERE b.run_id=dm_ledger_applies.run_id"
        ") WHERE (schedule_utc_offset IS NULL OR TRIM(schedule_utc_offset)='') "
        "AND EXISTS (SELECT 1 FROM dm_sync_batches b"
        " WHERE b.run_id=dm_ledger_applies.run_id AND b.schedule_utc_offset IS NOT NULL)"
    )
    conn.execute(
        "UPDATE dm_ledger_applies SET schedule_utc_offset='+09:00' "
        "WHERE schedule_utc_offset IS NULL OR TRIM(schedule_utc_offset)=''"
    )


def _migrate_archive_scope(conn):
    """M3：给历史归档表加 warehouse_code（旧行默认 WMWHSE1）与仓库日期索引。

    旧归档快照与登记只来自 WMWHSE1，新增列默认值即可安全回填；随后把
    人效归档、电池日档、电池登记的 PRIMARY KEY 升级为带仓库维度，保证多仓
    同日同人/同订单组不再互相覆盖。升级通过检测 PK 列幂等执行，旧行归 WMWHSE1。
    """
    for table in ("daily_archive", "labor_archive", "battery_daily_archive",
                  "outbound_archive_snapshots"):
        _ensure_column(conn, table, "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
        conn.execute(
            "UPDATE %s SET warehouse_code='WMWHSE1' "
            "WHERE warehouse_code IS NULL OR TRIM(warehouse_code)=''" % table
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_%s_wh_date ON %s(warehouse_code, biz_date)"
            % (table, table)
        )
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='battery_confirmations'"
    ).fetchone():
        _ensure_column(conn, "battery_confirmations", "warehouse_code",
                       "TEXT NOT NULL DEFAULT 'WMWHSE1'")
        conn.execute(
            "UPDATE battery_confirmations SET warehouse_code='WMWHSE1' "
            "WHERE warehouse_code IS NULL OR TRIM(warehouse_code)=''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_battery_confirmations_wh_date "
            "ON battery_confirmations(warehouse_code, reg_date)"
        )
    _migrate_archive_pk(conn)


def _table_columns(conn, table):
    return [r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)]


def _pk_columns(conn, table):
    rows = [r for r in conn.execute("PRAGMA table_info(%s)" % table) if r["pk"]]
    return [r["name"] for r in sorted(rows, key=lambda r: r["pk"])]


def _migrate_archive_pk(conn):
    """把多仓归档/登记表的旧 PK 升级为带 warehouse_code（幂等）。

    只对 PK 尚未包含 warehouse_code 的旧表重建；重建期间复制全部旧列，缺失列用
    新表默认值，旧数据原样保留（warehouse_code 已在上一步回填 WMWHSE1）。
    """
    specs = [
        (
            "labor_archive",
            """CREATE TABLE {tmp} (
  biz_date TEXT NOT NULL,
  person TEXT NOT NULL,
  role TEXT NOT NULL,
  rows INTEGER DEFAULT 0,
  groups INTEGER DEFAULT 0,
  hours_auto REAL DEFAULT 0,
  hours_used REAL DEFAULT 0,
  rate REAL,
  pick_amount REAL DEFAULT 0,
  check_amount REAL DEFAULT 0,
  receive_amount REAL DEFAULT 0,
  putaway_amount REAL DEFAULT 0,
  amount REAL DEFAULT 0,
  archived_at TEXT,
  archived_by INTEGER,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  PRIMARY KEY(biz_date, person, role, warehouse_code)
)""",
            [
                "CREATE INDEX IF NOT EXISTS ix_labor_archive_date "
                "ON labor_archive(biz_date, role, rows DESC)",
                "CREATE INDEX IF NOT EXISTS ix_labor_archive_wh_date "
                "ON labor_archive(warehouse_code, biz_date)",
            ],
        ),
        (
            "battery_daily_archive",
            """CREATE TABLE {tmp} (
  biz_date TEXT NOT NULL,
  reg_date TEXT,
  seq INTEGER NOT NULL DEFAULT 0,
  order_date TEXT,
  group_no TEXT,
  dealer_full TEXT,
  dealer_short TEXT,
  part_code TEXT,
  part_name TEXT,
  lines INTEGER DEFAULT 0,
  qty REAL DEFAULT 0,
  amount REAL DEFAULT 0,
  picked INTEGER DEFAULT 0,
  checked INTEGER DEFAULT 0,
  zone TEXT,
  doc_type TEXT,
  freight_free TEXT,
  region TEXT,
  carrier TEXT,
  dest_city TEXT,
  address TEXT,
  address_matched INTEGER DEFAULT 0,
  confirmed INTEGER DEFAULT 0,
  archived_at TEXT,
  archived_by INTEGER,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  PRIMARY KEY(biz_date, order_date, group_no, part_code, warehouse_code)
)""",
            [
                "CREATE INDEX IF NOT EXISTS ix_battery_archive_date "
                "ON battery_daily_archive(biz_date, seq)",
                "CREATE INDEX IF NOT EXISTS ix_battery_daily_archive_wh_date "
                "ON battery_daily_archive(warehouse_code, biz_date)",
            ],
        ),
        (
            "battery_confirmations",
            """CREATE TABLE {tmp} (
  order_date TEXT NOT NULL,
  reg_date TEXT,
  group_no TEXT NOT NULL,
  part_code TEXT NOT NULL,
  warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
  confirmed_by INTEGER,
  confirmed_at TEXT,
  PRIMARY KEY(order_date, group_no, part_code, warehouse_code)
)""",
            [
                "CREATE INDEX IF NOT EXISTS ix_battery_confirmations_wh_date "
                "ON battery_confirmations(warehouse_code, reg_date)",
            ],
        ),
    ]
    for table, ddl, indexes in specs:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            continue
        if "warehouse_code" in _pk_columns(conn, table):
            continue
        tmp = table + "__wh_new"
        with transaction(conn):
            conn.execute("DROP TABLE IF EXISTS %s" % tmp)
            conn.execute(ddl.format(tmp=tmp))
            old_cols = _table_columns(conn, table)
            new_cols = _table_columns(conn, tmp)
            copy_cols = [c for c in old_cols if c in new_cols]
            cols_sql = ", ".join(copy_cols)
            conn.execute(
                "INSERT INTO %s (%s) SELECT %s FROM %s" % (tmp, cols_sql, cols_sql, table)
            )
            conn.execute("DROP TABLE %s" % table)
            conn.execute("ALTER TABLE %s RENAME TO %s" % (tmp, table))
            for index_sql in indexes:
                conn.execute(index_sql)


def _migrate_ledger(conn):
    """M2：统一账本的仓库维度 / 更新权 / 事实键迁移。

    旧行只补新列，不改任何业务字段；旧发运/收货行统一归属 WMWHSE1、authority='legacy'。
    新的唯一身份是 (warehouse_code, fact_key)；旧库的 ux_ship_line 在回填完成后删除。
    """
    now = now_str()
    # 发运：仓库/来源/更新权/事实键/业务日 + M0 字段映射补齐的 10 列
    _ensure_column(conn, "ship_lines", "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
    _ensure_column(conn, "ship_lines", "source", "TEXT NOT NULL DEFAULT 'wms_file'")
    _ensure_column(conn, "ship_lines", "authority", "TEXT NOT NULL DEFAULT 'legacy'")
    _ensure_column(conn, "ship_lines", "fact_key", "TEXT")
    _ensure_column(conn, "ship_lines", "biz_date", "TEXT")
    for col in (
        "external_no", "external_no2", "external_line_no", "customer_code",
        "customer_type", "order_created_date", "is_bo", "out_warehouse_code",
        "custody_exempt", "is_adjust",
    ):
        _ensure_column(conn, "ship_lines", col, "TEXT")
    # 收货：仓库/来源/更新权/事实键/业务日 + 补齐 25 列 SQL 的存储字段
    _ensure_column(conn, "inbound_lines", "warehouse_code", "TEXT NOT NULL DEFAULT 'WMWHSE1'")
    _ensure_column(conn, "inbound_lines", "source", "TEXT NOT NULL DEFAULT 'wms_file'")
    _ensure_column(conn, "inbound_lines", "authority", "TEXT NOT NULL DEFAULT 'legacy'")
    _ensure_column(conn, "inbound_lines", "fact_key", "TEXT")
    _ensure_column(conn, "inbound_lines", "biz_date", "TEXT")
    for col in (
        "recv_month", "suggest_loc", "supplier", "erp_resp", "erp_dt",
        "ship_no", "invoice_no", "ext_no", "zone_code", "zone_name",
    ):
        _ensure_column(conn, "inbound_lines", col, "TEXT")
    _ensure_column(conn, "users", "branch_id", "INTEGER")

    if get_meta(conn, "m2_ledger_v1") != "1":
        # 旧发运行：legacy:ship:<hex(wms_no)>:<hex(line_no)>；主键缺失时退化为 id。
        conn.execute(
            """
            UPDATE ship_lines SET
              warehouse_code = COALESCE(NULLIF(warehouse_code, ''), 'WMWHSE1'),
              source = COALESCE(NULLIF(source, ''), 'wms_file'),
              authority = COALESCE(NULLIF(authority, ''), 'legacy'),
              fact_key = CASE
                WHEN COALESCE(wms_no, '') = '' OR COALESCE(line_no, '') = ''
                  THEN 'legacy:ship:id:' || CAST(id AS TEXT)
                ELSE 'legacy:ship:' || HEX(CAST(wms_no AS TEXT)) || ':' || HEX(CAST(line_no AS TEXT))
              END,
              biz_date = COALESCE(NULLIF(biz_date, ''), SUBSTR(COALESCE(order_date, ''), 1, 10))
            WHERE fact_key IS NULL OR fact_key = ''
               OR warehouse_code IS NULL OR warehouse_code = ''
               OR source IS NULL OR source = '' OR authority IS NULL OR authority = ''
               OR biz_date IS NULL OR biz_date = ''
            """
        )
        # 旧收货行：优先沿用旧 line_key 的哈希；无 line_key 时按 id 构造。
        conn.execute(
            """
            UPDATE inbound_lines SET
              warehouse_code = COALESCE(NULLIF(warehouse_code, ''), 'WMWHSE1'),
              source = COALESCE(NULLIF(source, ''), 'wms_file'),
              authority = COALESCE(NULLIF(authority, ''), 'legacy'),
              fact_key = CASE
                WHEN fact_key IS NOT NULL AND fact_key <> '' THEN fact_key
                WHEN line_key IS NOT NULL AND line_key <> ''
                  THEN 'legacy:inbound:' || HEX(CAST(line_key AS TEXT))
                ELSE 'legacy:inbound:id:' || CAST(id AS TEXT)
              END,
              biz_date = COALESCE(NULLIF(biz_date, ''), recv_date, SUBSTR(COALESCE(recv_time, ''), 1, 10)),
              recv_month = COALESCE(NULLIF(recv_month, ''), SUBSTR(COALESCE(recv_time, ''), 1, 7))
            WHERE fact_key IS NULL OR fact_key = ''
               OR warehouse_code IS NULL OR warehouse_code = ''
               OR source IS NULL OR source = '' OR authority IS NULL OR authority = ''
               OR biz_date IS NULL OR biz_date = ''
               OR recv_month IS NULL OR recv_month = ''
            """
        )

    # 旧库的 line_key 是表级 UNIQUE（全局唯一）；统一账本要支持同一业务键出现在不同仓，
    # 因此重建 inbound_lines 去掉该列约束，改由稍后创建的 (warehouse_code, line_key) 唯一索引约束。
    table_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='inbound_lines'"
    ).fetchone()
    if table_sql_row and "line_key TEXT UNIQUE" in (table_sql_row["sql"] or ""):
        _rebuild_inbound_lines_without_unique_line_key(conn)

    # 旧的单列唯一约束不能承载 16 仓；新约束按 (warehouse_code, fact_key)。
    conn.execute("DROP INDEX IF EXISTS ux_ship_line")
    conn.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_ship_fact
          ON ship_lines(warehouse_code, fact_key);
        CREATE INDEX IF NOT EXISTS ix_ship_wh_date ON ship_lines(warehouse_code, biz_date);
        CREATE INDEX IF NOT EXISTS ix_ship_updated ON ship_lines(updated_at);
        CREATE INDEX IF NOT EXISTS ix_ship_wh_updated ON ship_lines(warehouse_code, updated_at);
        CREATE UNIQUE INDEX IF NOT EXISTS ux_inbound_fact
          ON inbound_lines(warehouse_code, fact_key);
        CREATE UNIQUE INDEX IF NOT EXISTS ux_inbound_line
          ON inbound_lines(warehouse_code, line_key);
        CREATE INDEX IF NOT EXISTS ix_inbound_wh_date ON inbound_lines(warehouse_code, biz_date);
        CREATE INDEX IF NOT EXISTS ix_inbound_recv ON inbound_lines(recv_date);
        CREATE INDEX IF NOT EXISTS ix_inbound_put ON inbound_lines(put_date);
        CREATE INDEX IF NOT EXISTS ix_inbound_recv_person ON inbound_lines(recv_person);
        CREATE INDEX IF NOT EXISTS ix_inbound_put_person ON inbound_lines(put_person);

        CREATE TRIGGER IF NOT EXISTS trg_ship_require_dm_fact
        AFTER INSERT ON ship_lines
        WHEN NEW.source = 'dm' AND (NEW.fact_key IS NULL OR NEW.fact_key = '')
        BEGIN
          SELECT RAISE(ABORT, 'dm ship row requires fact_key');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_ship_fill_legacy_fact
        AFTER INSERT ON ship_lines
        WHEN (NEW.fact_key IS NULL OR NEW.fact_key = '')
             AND COALESCE(NEW.source, '') <> 'dm'
        BEGIN
          UPDATE ship_lines SET
            warehouse_code = COALESCE(NULLIF(warehouse_code, ''), 'WMWHSE1'),
            source = COALESCE(NULLIF(source, ''), 'wms_file'),
            authority = COALESCE(NULLIF(authority, ''), 'legacy'),
            fact_key = CASE
              WHEN COALESCE(NEW.wms_no, '') = '' OR COALESCE(NEW.line_no, '') = ''
                THEN 'legacy:ship:id:' || CAST(NEW.id AS TEXT)
              ELSE 'legacy:ship:' || HEX(CAST(NEW.wms_no AS TEXT)) || ':' || HEX(CAST(NEW.line_no AS TEXT))
            END,
            biz_date = COALESCE(NULLIF(biz_date, ''), SUBSTR(COALESCE(NEW.order_date, ''), 1, 10))
          WHERE id = NEW.id;
        END;

        CREATE TRIGGER IF NOT EXISTS trg_inbound_require_dm_fact
        AFTER INSERT ON inbound_lines
        WHEN NEW.source = 'dm' AND (NEW.fact_key IS NULL OR NEW.fact_key = '')
        BEGIN
          SELECT RAISE(ABORT, 'dm inbound row requires fact_key');
        END;

        CREATE TRIGGER IF NOT EXISTS trg_inbound_fill_legacy_fact
        AFTER INSERT ON inbound_lines
        WHEN (NEW.fact_key IS NULL OR NEW.fact_key = '')
             AND COALESCE(NEW.source, '') <> 'dm'
        BEGIN
          UPDATE inbound_lines SET
            warehouse_code = COALESCE(NULLIF(warehouse_code, ''), 'WMWHSE1'),
            source = COALESCE(NULLIF(source, ''), 'wms_file'),
            authority = COALESCE(NULLIF(authority, ''), 'legacy'),
            fact_key = CASE
              WHEN NEW.line_key IS NOT NULL AND NEW.line_key <> ''
                THEN 'legacy:inbound:' || HEX(CAST(NEW.line_key AS TEXT))
              ELSE 'legacy:inbound:id:' || CAST(NEW.id AS TEXT)
            END,
            biz_date = COALESCE(NULLIF(biz_date, ''), NEW.recv_date, SUBSTR(COALESCE(NEW.recv_time, ''), 1, 10)),
            recv_month = COALESCE(NULLIF(recv_month, ''), SUBSTR(COALESCE(NEW.recv_time, ''), 1, 7))
          WHERE id = NEW.id;
        END;
        """
    )
    if get_meta(conn, "m2_ledger_v1") != "1":
        set_meta(conn, "m2_ledger_v1", "1")


def _rebuild_inbound_lines_without_unique_line_key(conn):
    """重建旧 inbound_lines，去掉 line_key 列内 UNIQUE；逐列复制，不丢数据。

    旧库升级路径：新列已经由 _ensure_column 补齐并完成 legacy 回填。
    只用显式列清单，避免依赖旧表列顺序。新表结构与 SCHEMA 中的定义一致。
    """
    cols = [
        "id", "src_file_id", "recv_no", "batch_no", "part_code", "part_name", "lpn",
        "erp_wh", "order_type", "qty_recv", "qty_put", "recv_person", "recv_time",
        "recv_date", "put_person", "put_time", "put_date", "put_location", "pms_no",
        "erp_status", "line_key", "warehouse_code", "source", "authority", "fact_key",
        "biz_date", "recv_month", "suggest_loc", "supplier", "erp_resp", "erp_dt",
        "ship_no", "invoice_no", "ext_no", "zone_code", "zone_name",
    ]
    col_sql = ", ".join(cols)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE inbound_lines__m2_new (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              src_file_id INTEGER DEFAULT 0,
              recv_no TEXT, batch_no TEXT, part_code TEXT, part_name TEXT, lpn TEXT,
              erp_wh TEXT, order_type TEXT,
              qty_recv REAL DEFAULT 0, qty_put REAL DEFAULT 0,
              recv_person TEXT, recv_time TEXT, recv_date TEXT,
              put_person TEXT, put_time TEXT, put_date TEXT, put_location TEXT,
              pms_no TEXT, erp_status TEXT,
              line_key TEXT,
              warehouse_code TEXT NOT NULL DEFAULT 'WMWHSE1',
              source TEXT NOT NULL DEFAULT 'wms_file',
              authority TEXT NOT NULL DEFAULT 'legacy',
              fact_key TEXT, biz_date TEXT, recv_month TEXT,
              suggest_loc TEXT, supplier TEXT, erp_resp TEXT, erp_dt TEXT,
              ship_no TEXT, invoice_no TEXT, ext_no TEXT, zone_code TEXT, zone_name TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO inbound_lines__m2_new (%s) SELECT %s FROM inbound_lines" % (col_sql, col_sql)
        )
        conn.execute("DROP TABLE inbound_lines")
        conn.execute("ALTER TABLE inbound_lines__m2_new RENAME TO inbound_lines")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def warehouse_scope(code):
    return "warehouse:%s" % code


def _ensure_data_versions(conn):
    """幂等回填 global 与各仓（含停用仓）的版本行。"""
    conn.execute(
        "INSERT OR IGNORE INTO data_versions(scope_key, version, updated_at) VALUES('global', 1, ?)",
        (now_str(),),
    )
    try:
        rows = conn.execute("SELECT code FROM wh_warehouse").fetchall()
    except Exception:  # noqa: BLE001 - 测试用的极简库可能还没建 warehouses 表
        rows = []
    for row in rows:
        conn.execute(
            "INSERT OR IGNORE INTO data_versions(scope_key, version, updated_at) VALUES(?, 1, ?)",
            (warehouse_scope(row["code"]), now_str()),
        )
    conn.commit()


def bump_version(conn, scopes=None):
    """数据版本号 +1，用于前端判断是否需要刷新。

    无参（旧行为）：全局 data_version +1 并推进 global 行；
    传 scopes=["warehouse:CODE"]：全局 data_version 仍 +1（旧缓存键都带全局版本，保证
    所有读缓存不串旧值），同时只推进这些仓的 data_versions 行，供 meta/SSE 做按仓判断。
    """
    cur = int(get_meta(conn, "data_version", "1") or 1)
    cur += 1
    set_meta(conn, "data_version", cur)
    now = now_str()
    keys = list(scopes) if scopes else ["global"]
    try:
        for key in keys:
            conn.execute(
                "INSERT INTO data_versions(scope_key, version, updated_at) VALUES(?, 2, ?) "
                "ON CONFLICT(scope_key) DO UPDATE SET version=version+1, updated_at=excluded.updated_at",
                (str(key), now),
            )
    except sqlite3.OperationalError as exc:
        # 极简测试库/未迁移的旧库还没有 data_versions：保留旧语义，只推进 meta 版本。
        if "no such table: data_versions" not in str(exc).lower():
            raise
    return cur


def get_version(conn, scope=None):
    if scope:
        try:
            row = conn.execute("SELECT version FROM data_versions WHERE scope_key=?", (str(scope),)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table: data_versions" not in str(exc).lower():
                raise
            return int(get_meta(conn, "data_version", "1") or 1)
        return int(row["version"]) if row else 1
    return int(get_meta(conn, "data_version", "1") or 1)


def warehouse_versions(conn, codes=None):
    """返回 {仓编码: 该仓版本号}；缺行时按 1 并补行。"""
    if codes is None:
        try:
            rows = conn.execute("SELECT code FROM wh_warehouse ORDER BY code").fetchall()
            codes = [row["code"] for row in rows]
        except Exception:  # noqa: BLE001 - 极简测试库没有 warehouses 表
            codes = []
    out = {}
    for code in codes:
        scope = warehouse_scope(code)
        try:
            row = conn.execute("SELECT version FROM data_versions WHERE scope_key=?", (scope,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table: data_versions" not in str(exc).lower():
                raise
            return {c: int(get_meta(conn, "data_version", "1") or 1) for c in codes}
        out[code] = int(row["version"]) if row is not None else 1
    return out


def audit(conn, user, ip, action, target="", detail=""):
    """写审计日志。user 可为 None。"""
    uid = user["id"] if user else None
    uname = (user["username"] if user else "") or ""
    try:
        conn.execute(
            "INSERT INTO audit_log(ts, user_id, username, ip, action, target, detail) "
            "VALUES(?,?,?,?,?,?,?)",
            (now_str(), uid, uname, ip or "", action, str(target or ""), _truncate(detail)),
        )
    except Exception:
        pass


def _truncate(value, limit=4000):
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except Exception:
            value = str(value)
    return value[:limit]


def transaction(conn):
    """上下文管理器式的简单事务。

    服务里的连接是 autocommit（isolation_level=None），直接 BEGIN 即可；
    命令行脚本用的是默认隔离级别，执行过语句后已经处在隐式事务里，
    这时先提交再开新事务，避免 "cannot start a transaction within a transaction"。
    """
    class _Tx:
        def __enter__(self_inner):
            if getattr(conn, "in_transaction", False):
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            return conn

        def __exit__(self_inner, exc_type, exc, tb):
            if exc_type is None:
                conn.execute("COMMIT")
            else:
                conn.execute("ROLLBACK")
            return False

    return _Tx()
