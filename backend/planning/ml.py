# -*- coding: utf-8 -*-
"""ML 模型桥接：Web 进程不 import LightGBM，只通过独立 Python 子进程训练。"""
import json
import os
import subprocess
import sys

from backend import paths
from backend.core import db

TOOL = os.path.join(paths.BASE_DIR, "tools", "plan_ml.py")


def _python(config):
    return str(config.get("ml_python") or "").strip()


def enabled(config):
    return bool(config.get("ml_enabled")) and bool(_python(config)) and os.path.exists(_python(config))


def status(conn, config):
    models = [
        dict(row) for row in conn.execute(
            "SELECT id,name,algo AS version,status,path,metrics_json,trained_at,activated_at "
            "FROM plan_model ORDER BY id DESC LIMIT 20"
        )
    ]
    return {
        "enabled": enabled(config),
        "python": _python(config) or "",
        "tool": TOOL,
        "models": models,
        "active": next((row for row in models if row["status"] == "active"), None),
    }


def train(conn, config, period, user=None):
    if not enabled(config):
        raise ValueError("ML 环境未启用：请配置 ml_enabled=true 与 ml_python")
    cmd = [_python(config), TOOL, "train", db.DB_PATH, period]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        raise ValueError("模型训练超时（30 分钟）")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise ValueError("模型训练失败：%s" % (detail[-1] if detail else "exit %s" % proc.returncode))
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        raise ValueError("模型训练未返回有效 JSON")
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO plan_model(name,algo,status,path,metrics_json,trained_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                payload.get("name") or "lgbm_tweedie",
                payload.get("version") or period,
                "ready",
                payload.get("path") or "",
                json.dumps(payload.get("metrics") or {}, ensure_ascii=False),
                db.now_str(),
            ),
        )
        model_id = cur.lastrowid
    db.audit(conn, user, "", "plan.model.train", str(model_id), period)
    return {"id": model_id, **payload}


def activate(conn, model_id):
    row = conn.execute("SELECT id,status FROM plan_model WHERE id=?", (model_id,)).fetchone()
    if not row:
        raise ValueError("模型不存在")
    with db.transaction(conn):
        conn.execute("UPDATE plan_model SET status='ready', activated_at=NULL WHERE status='active'")
        conn.execute("UPDATE plan_model SET status='active', activated_at=? WHERE id=?", (db.now_str(), model_id))
    return {"ok": True, "id": model_id}
