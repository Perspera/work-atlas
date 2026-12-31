# -*- coding: utf-8 -*-
"""DM 定时同步：线上配置存储、校验、审计与执行器运行配置。"""
from __future__ import annotations

import json

from backend.core import db
from backend.core import warehouses as wh
from tools.dm_sync import registry
from tools.dm_sync import scheduler as local_scheduler

META_KEY = "dm_sync_scheduler_config_v1"


class SchedulerConfigError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status
        self.message = message


class SchedulerConfigConflict(SchedulerConfigError):
    def __init__(self, message="配置已被他人修改，请刷新后重试"):
        super().__init__(message, status=409)


def _query_limits():
    try:
        return local_scheduler.load_query_limits()
    except Exception as exc:  # registry errors should not break config page
        raise SchedulerConfigError("加载查询注册表失败：%s" % exc, 500)


def _warehouse_map(conn):
    return {item["code"]: item for item in wh.list_warehouses(conn)}


def _normalize_executor(raw):
    """执行节点配置：旧配置无此字段时默认自动主备。"""
    if not isinstance(raw, dict):
        return {"mode": "auto", "node_id": None}
    mode = raw.get("mode")
    if mode == "manual":
        node_id = raw.get("node_id")
        if isinstance(node_id, str) and node_id.strip():
            return {"mode": "manual", "node_id": node_id.strip()}
    return {"mode": "auto", "node_id": None}


def get_config(conn):
    """返回配置信封；未配置时 configured=False、revision=0、config=None。"""
    raw = db.get_meta(conn, META_KEY)
    if raw in (None, ""):
        return {
            "configured": False,
            "revision": 0,
            "updated_at": None,
            "updated_by": None,
            "config": None,
            "executor": {"mode": "auto", "node_id": None},
        }
    try:
        doc = json.loads(raw)
    except (TypeError, ValueError):
        raise SchedulerConfigError("DM 定时同步配置已损坏，请管理员重新保存", 500)
    if not isinstance(doc, dict) or not isinstance(doc.get("config"), dict):
        raise SchedulerConfigError("DM 定时同步配置已损坏，请管理员重新保存", 500)
    revision = doc.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise SchedulerConfigError("DM 定时同步配置版本非法", 500)
    return {
        "configured": True,
        "revision": revision,
        "updated_at": doc.get("updated_at"),
        "updated_by": doc.get("updated_by"),
        "config": doc["config"],
        "executor": _normalize_executor(doc.get("executor")),
    }


def save_config(conn, body, user, client_ip=""):
    """按 revision 乐观锁保存配置并写审计；不负责 commit/广播。"""
    if not isinstance(body, dict):
        raise SchedulerConfigError("请求体必须是 JSON 对象")
    unknown = sorted(set(body) - {"revision", "config", "executor"})
    if unknown:
        raise SchedulerConfigError("请求含未知字段：%s" % ", ".join(unknown))
    if "revision" not in body or "config" not in body:
        raise SchedulerConfigError("请求缺少 revision 或 config")
    revision = body.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise SchedulerConfigError("revision 必须是非负整数")
    current = get_config(conn)
    current_revision = current["revision"] if current["configured"] else 0
    if revision != current_revision:
        raise SchedulerConfigConflict()

    warehouses = _warehouse_map(conn)
    try:
        cfg = local_scheduler.validate_business_config(
            body["config"], query_limits=_query_limits(), warehouses=warehouses,
        )
    except local_scheduler.SchedulerError as exc:
        raise SchedulerConfigError(str(exc))
    if cfg.get("version") == 2:
        for item in cfg["warehouses"]:
            target = warehouses.get(item["code"])
            if target is None:
                raise SchedulerConfigError("所选仓库不存在：%s" % item["code"])
            if item.get("enabled") and not target.get("enabled"):
                raise SchedulerConfigError("所选仓库已停用，不能作为定时同步仓库：%s" % item["code"])
    else:
        target = warehouses.get(cfg["warehouse"])
        if target is None:
            raise SchedulerConfigError("所选仓库不存在")
        if not target.get("enabled"):
            raise SchedulerConfigError("所选仓库已停用，不能作为定时同步仓库")

    if "executor" in body:
        raw_executor = body.get("executor")
        if not isinstance(raw_executor, dict):
            raise SchedulerConfigError("executor 必须是 JSON 对象")
        unknown_executor = sorted(set(raw_executor) - {"mode", "node_id"})
        if unknown_executor:
            raise SchedulerConfigError("executor 含未知字段：%s" % ", ".join(unknown_executor))
        mode = raw_executor.get("mode")
        if mode not in ("auto", "manual"):
            raise SchedulerConfigError("执行模式必须是 auto 或 manual")
        if mode == "manual":
            node_id = str(raw_executor.get("node_id") or "").strip()
            if not node_id:
                raise SchedulerConfigError("手动模式必须指定一个执行节点")
            node = conn.execute(
                "SELECT node_id, enabled FROM dm_sync_nodes WHERE node_id=?", (node_id,)
            ).fetchone()
            if node is None:
                raise SchedulerConfigError("指定执行节点不存在，请刷新节点列表后重试")
            if not node["enabled"]:
                raise SchedulerConfigError("指定执行节点已停用")
            executor = {"mode": "manual", "node_id": node_id}
        else:
            executor = {"mode": "auto", "node_id": None}
    else:
        executor = current["executor"]

    now = db.now_str()
    actor_info = dict(user) if user is not None else {}
    actor = str(actor_info.get("display_name") or actor_info.get("username") or "system")
    doc = {
        "revision": current_revision + 1,
        "updated_at": now,
        "updated_by": actor,
        "config": cfg,
        "executor": executor,
    }
    with db.transaction(conn):
        db.set_meta(conn, META_KEY, json.dumps(doc, ensure_ascii=False, sort_keys=True))
        # 新 revision 立即生效：旧租约随配置保存失效，旧节点下一次续租/写入会被拒绝
        conn.execute("DELETE FROM dm_sync_lease WHERE id=1")
        db.audit(
            conn, user, client_ip, "dm_sync.scheduler.update", "DM定时同步",
            json.dumps(
                {
                    "before": current["config"], "after": cfg,
                    "before_executor": current["executor"], "after_executor": executor,
                },
                ensure_ascii=False, sort_keys=True,
            ),
        )
    return {"configured": True, **doc}


def runtime_config(conn):
    """执行器读取的运行配置：配置信封 + 经校验的仓库定义。"""
    current = get_config(conn)
    if not current["configured"]:
        raise SchedulerConfigError("尚未配置 DM 定时同步，请管理员先在组织与仓库页面保存", 409)
    warehouses = _warehouse_map(conn)
    try:
        cfg = local_scheduler.validate_business_config(
            current["config"], query_limits=_query_limits(), warehouses=warehouses,
        )
    except local_scheduler.SchedulerError as exc:
        raise SchedulerConfigError("DM 定时同步配置非法：%s" % exc, 409)
    def _spec(target):
        spec = {
            "code": target["code"],
            "name": target["name"],
            "schema": target["schema_name"],
            "ds_id": target["ds_id"],
            "enabled": bool(target.get("enabled")),
        }
        try:
            windows = json.loads(target.get("default_window_days") or "{}")
        except (TypeError, ValueError):
            windows = {}
        if isinstance(windows, dict) and windows:
            spec["default_window_days"] = windows
        return spec

    codes = ([item["code"] for item in cfg["warehouses"]]
             if cfg.get("version") == 2 else [cfg["warehouse"]])
    specs = []
    for code in codes:
        target = warehouses.get(code)
        if target is None:
            raise SchedulerConfigError("DM 定时同步所选仓库不存在：%s" % code, 409)
        if not target.get("enabled"):
            raise SchedulerConfigError("DM 定时同步所选仓库已停用：%s" % code, 409)
        specs.append(_spec(target))
    try:
        validated = registry.validate_warehouses(specs)
    except registry.RegistryError as exc:
        raise SchedulerConfigError("DM 定时同步仓库定义非法：%s" % exc, 409)
    payload = {
        "revision": current["revision"],
        "updated_at": current["updated_at"],
        "updated_by": current["updated_by"],
        "config": cfg,
        "executor": current["executor"],
        "warehouse": validated[0],
    }
    if cfg.get("version") == 2:
        payload["warehouses"] = validated
    return payload


def references_warehouse(conn, code):
    """该仓库是否被调度配置引用（无论调度当前启用还是停用）。"""
    raw = db.get_meta(conn, META_KEY)
    if raw in (None, ""):
        return False
    try:
        doc = json.loads(raw)
        cfg = doc.get("config") or {}
        if cfg.get("version") == 2:
            return any(str(item.get("code") or "") == str(code)
                       for item in (cfg.get("warehouses") or []) if isinstance(item, dict))
        return str(cfg.get("warehouse") or "") == str(code)
    except (TypeError, ValueError, AttributeError):
        return True
