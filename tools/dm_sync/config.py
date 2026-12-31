# -*- coding: utf-8 -*-
"""DM 同步机器人默认路径与常量（M1）。"""
from __future__ import annotations

import os
from pathlib import Path

DM_SYNC_DIR = Path(__file__).resolve().parent
REPO_ROOT = DM_SYNC_DIR.parents[1]
DEFAULT_QUERIES_DIR = DM_SYNC_DIR / "queries"
DEFAULT_WAREHOUSES_FILE = DM_SYNC_DIR / "warehouses.json"
DEFAULT_LOG_FILE = DM_SYNC_DIR / "logs" / "dm_sync.log"

# 机器人只从环境变量或本地 DSH credentials 文件读密钥，不把令牌写进仓库。
DEFAULT_CREDENTIALS_FILE = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")) / ".credentials.yaml"
DEFAULT_PROFILES_FILE = DEFAULT_CREDENTIALS_FILE.parent / "datadrive_profiles.json"
DEFAULT_MCP_URL = "http://10.8.120.101:8010/mcp"
DEFAULT_MCP_TOKEN_ENV = "MCP_DATADRIVE_TOKEN"
DEFAULT_DATADRIVE_PROFILE_ENV = "DM_DATADRIVE_PROFILE"
DATADRIVE_TOKEN_REF_PREFIX = "MCP_DATADRIVE_TOKEN_"
DEFAULT_CLOUD_TOKEN_ENV = "DM_SYNC_TOKEN"
DEFAULT_CLOUD_BASE_URL = "http://127.0.0.1:8787"

DEFAULT_WINDOW_DAYS = 10
DEFAULT_CHUNK_SIZE = 2000
MAX_CHUNK_ROWS = 5000
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 1.0
DEFAULT_MAX_DELAY = 8.0
DEFAULT_CIRCUIT_THRESHOLD = 3
DEFAULT_CIRCUIT_COOLDOWN = 60.0
DEFAULT_CLOUD_TIMEOUT = 30.0
# finalize/apply 在云端是同步长事务（大仓 18k+ 行落账可超过 10s）；启动配置里的
# 短 timeout 只用于配置/控制面请求，不能截断这两个批量写接口，否则客户端提前
# 断开而服务端继续提交，会留下 committed/staging 孤儿批次。
DEFAULT_CLOUD_BATCH_TIMEOUT = 300.0
DEFAULT_LOG_TAIL = 200
# 2026-12-25 用户确认：新口径默认窗口下以 2 并发运行（实测 210.30 秒，32/32 结果与顺序一致）。
# CLI --workers 仍可显式覆盖（1–4）；1 为顺序，便于保守场景/排查。
DEFAULT_WORKERS = 2
MAX_WORKERS = 4

# query_direct 服务端即便传入更大的 max_rows，单次响应最多也只返回 5000 行。
# 机器人对 max_rows > 该值的查询自动追加 OFFSET/FETCH 分页，避免静默截断。
DATADRIVE_PAGE_SIZE = 5000

# 稳定取数：DataDrive 单次查询最多返回 5000 行；分页是多次独立查询，
# 活跃业务表在分页期间会变动，OFFSET 会跨页重复/漏行。改为先用单次
# 整窗查询（结果 < 5000 才直接采用），否则按时间片递归二分，确保每个
# 叶子查询一次返回完整切片；超过整片规模的窗口先按下列粒度切片。
STABLE_FETCH_SLICE_SECONDS = 24 * 60 * 60
