# -*- coding: utf-8 -*-
"""配置加载。"""
import json
import os

from backend import paths

BASE_DIR = paths.BASE_DIR
CONFIG_PATH = paths.CONFIG_PATH

DEFAULTS = {
    "env": "dev",
    "profiles": {},
    "source_dirs": [],
    "source_dir_fallbacks": [],
    "sample_dirs": ["样本"],
    "port": 8787,
    "bind": "0.0.0.0",
    "scan_sec": 60,
    "cutoff_time": "16:00",
    "session_hours": 12,
    "cookie_secure": "auto",
    "backup_keep_days": 30,
    "allow_setup": True,
    "site_title": "单量与作业进度看板",
    # 导出 XLSX 的行数上限；超过则回退 CSV（0 表示不设上限，始终 XLSX）
    "export_xlsx_max_rows": 50000,
    # 分仓调拨计划
    "plan_enabled": True,
    "plan_root": r"Z:\阿维塔\阿维塔计划\计划草稿",
    "plan_history_root": r"Z:\阿维塔\阿维塔计划\历史订单池明细",
    "plan_upload_dir": "",
    "plan_max_upload_mb": 64,
    "plan_keep_days": 90,
    "plan_keep_runs": 24,
    "plan_auto_scan": False,
    "plan_default_warehouse": "华南分仓",
    "plan_freq_mode": "每周三、周六",
    "plan_v15_enabled": True,
    "plan_v2_enabled": True,
    "ml_enabled": False,
    "ml_python": "",
    "plan_model_dir": "",
}


def _env_name(cfg):
    return (os.environ.get("WORK_ATLAS_ENV") or cfg.get("env") or "dev").strip().lower()


def load():
    data = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
        except Exception:
            data = {}
    cfg = dict(DEFAULTS)
    cfg.update(data or {})
    env = _env_name(cfg)
    profiles = cfg.get("profiles") or {}
    if isinstance(profiles, dict) and isinstance(profiles.get(env), dict):
        cfg.update(profiles[env])
    cfg["env"] = env
    return cfg


def save(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
