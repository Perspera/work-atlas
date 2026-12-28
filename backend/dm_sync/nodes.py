# -*- coding: utf-8 -*-
"""DM 定时同步执行节点、云端租约与写入夹具校验。

设计要点：
- 两台/多台机器均可用同一个全局 X-DM-Token 注册，注册后各自持有独立节点凭据；
- 自动主备模式下由云端租约决定唯一取数落账节点，租约带随机 lease_token，
  断网/崩溃后不会写库，到期后由其他节点接管；
- 手动模式只允许指定节点抢占租约；管理员修改定时配置后旧租约立即失效；
- 兼容旧单机/旧脚本：尚无注册节点且请求使用全局令牌时，不要求租约（见 API 层）。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime

from backend.core import db
from backend.dm_sync import scheduler_config as scheduler_cfg

LEASE_TTL_SECONDS = 330          # 5.5 分钟；客户端每 60 秒续租，失联超过此时间由其他节点接管
NODE_ONLINE_SECONDS = 720        # 12 分钟；超过视为离线
NODE_ID_RE = re.compile(r"^node-[0-9a-f]{8}$")


class NodeError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def _hash(value):
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _epoch_text(ts):
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")


def _now(now_ts=None):
    return float(time.time() if now_ts is None else now_ts)


def _heartbeat(conn, node_id, status, now_ts=None, client_ip=""):
    ts = _now(now_ts)
    label = db.now_str() if now_ts is None else _epoch_text(ts)
    conn.execute(
        "UPDATE dm_sync_nodes SET last_heartbeat_ts=?, last_heartbeat_at=?, last_status=?, "
        "last_ip=?, updated_at=? WHERE node_id=?",
        (ts, label, status, str(client_ip or "")[:64], label, node_id),
    )


def _row_dict(row):
    return {key: row[key] for key in row.keys()} if row is not None else None


# ---------------------------------------------------------------- 节点身份
def register_node(conn, name, client_ip=""):
    """用全局令牌注册一台新执行节点，返回仅此一次可见的节点令牌。"""
    clean = re.sub(r"\s+", " ", str(name or "")).strip()[:80]
    if not clean:
        clean = "未命名节点"
    now = db.now_str()
    with db.transaction(conn):
        node_id = None
        for _ in range(10):
            candidate = "node-" + secrets.token_hex(4)
            exists = conn.execute("SELECT 1 FROM dm_sync_nodes WHERE node_id=?", (candidate,)).fetchone()
            if not exists:
                node_id = candidate
                break
        if node_id is None:
            raise NodeError(500, "生成节点编号失败，请重试")
        token = "dmn_" + secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO dm_sync_nodes(node_id, name, token_hash, enabled, created_at, updated_at, last_ip) "
            "VALUES(?,?,?,1,?,?,?)",
            (node_id, clean, _hash(token), now, now, str(client_ip or "")[:64]),
        )
    return {"node_id": node_id, "node_token": token, "name": clean, "created_at": now}


def verify_node_token(conn, node_id, node_token):
    """校验节点身份；返回节点 dict，失败返回 None。"""
    if not node_id or not node_token or not NODE_ID_RE.match(str(node_id)):
        return None
    row = conn.execute("SELECT * FROM dm_sync_nodes WHERE node_id=?", (str(node_id),)).fetchone()
    if row is None or not row["enabled"]:
        return None
    if not hmac.compare_digest(str(row["token_hash"]), _hash(node_token)):
        return None
    return _row_dict(row)


def delete_node(conn, node_id):
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM dm_sync_nodes WHERE node_id=?", (str(node_id or ""),)).fetchone()
        if row is None:
            raise NodeError(404, "执行节点不存在")
        current = scheduler_cfg.get_config(conn)
        executor = current.get("executor") or {}
        if executor.get("mode") == "manual" and executor.get("node_id") == node_id:
            raise NodeError(409, "该节点正被手动指定为执行节点，请先恢复自动或改选其他节点")
        conn.execute("DELETE FROM dm_sync_lease WHERE id=1 AND owner_node_id=?", (node_id,))
        conn.execute("DELETE FROM dm_sync_nodes WHERE node_id=?", (node_id,))
    return {"deleted": True, "node_id": node_id}


# ---------------------------------------------------------------- 租约
def claim_lease(conn, node_id, body, client_ip="", now_ts=None):
    """心跳并抢占/续租。active=False 时只记录心跳（停用或窗外也可见）。

    返回 granted=False 时调用方应跳过本轮取数，不算失败。
    """
    if not isinstance(body, dict):
        raise NodeError(400, "请求体必须是 JSON 对象")
    unknown = sorted(set(body) - {"active", "lease_token", "config_revision"})
    if unknown:
        raise NodeError(400, "请求含未知字段：%s" % ", ".join(unknown))
    active = body.get("active", True)
    if not isinstance(active, bool):
        raise NodeError(400, "active 必须是布尔值")
    revision = body.get("config_revision")
    if active and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 0):
        raise NodeError(400, "config_revision 必须是非负整数")
    lease_token = body.get("lease_token")
    if lease_token is not None and not isinstance(lease_token, str):
        raise NodeError(400, "lease_token 必须是字符串")
    now = _now(now_ts)
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM dm_sync_nodes WHERE node_id=?", (str(node_id),)).fetchone()
        if row is None or not row["enabled"]:
            raise NodeError(403, "执行节点不存在或已停用")
        current = scheduler_cfg.get_config(conn)
        cfg_rev = int(current.get("revision") or 0)
        conf = current.get("config") or {}
        if not active:
            _heartbeat(conn, node_id, "idle", now, client_ip)
            return {
                "granted": False, "reason": "inactive", "owner_node_id": node_id,
                "config_revision": cfg_rev, "expires_at_ts": None, "expires_at": None,
            }
        if int(revision) != cfg_rev:
            _heartbeat(conn, node_id, "idle", now, client_ip)
            return {
                "granted": False, "reason": "config_changed", "owner_node_id": node_id,
                "config_revision": cfg_rev, "expires_at_ts": None, "expires_at": None,
            }
        if not current.get("configured") or not conf.get("enabled"):
            _heartbeat(conn, node_id, "idle", now, client_ip)
            return {
                "granted": False, "reason": "disabled", "owner_node_id": node_id,
                "config_revision": cfg_rev, "expires_at_ts": None, "expires_at": None,
            }
        executor = current.get("executor") or {"mode": "auto", "node_id": None}
        if executor.get("mode") == "manual" and executor.get("node_id") != node_id:
            _heartbeat(conn, node_id, "standby", now, client_ip)
            return {
                "granted": False, "reason": "manual", "owner_node_id": executor.get("node_id"),
                "config_revision": cfg_rev, "expires_at_ts": None, "expires_at": None,
            }
        lease = conn.execute("SELECT * FROM dm_sync_lease WHERE id=1").fetchone()
        live = bool(
            lease is not None
            and float(lease["expires_ts"] or 0) > now
            and int(lease["config_revision"] or 0) == cfg_rev
        )
        if live and lease["owner_node_id"] != node_id:
            _heartbeat(conn, node_id, "standby", now, client_ip)
            return {
                "granted": False, "reason": "standby", "owner_node_id": lease["owner_node_id"],
                "config_revision": cfg_rev, "expires_at_ts": float(lease["expires_ts"]),
                "expires_at": _epoch_text(lease["expires_ts"]),
            }
        if live and lease["owner_node_id"] == node_id:
            if lease_token and hmac.compare_digest(str(lease["lease_token_hash"]), _hash(lease_token)):
                expires = now + LEASE_TTL_SECONDS
                conn.execute(
                    "UPDATE dm_sync_lease SET expires_ts=?, renewed_ts=?, updated_at=? WHERE id=1",
                    (expires, now, db.now_str()),
                )
                _heartbeat(conn, node_id, "executing", now, client_ip)
                return {
                    "granted": True, "renewed": True, "lease_token": lease_token,
                    "owner_node_id": node_id, "config_revision": cfg_rev,
                    "expires_at_ts": expires, "expires_at": _epoch_text(expires),
                    "lease_ttl_seconds": LEASE_TTL_SECONDS,
                }
            # 同一节点上已有其他活动进程持租约：等待其释放/过期，避免互相踩踏
            _heartbeat(conn, node_id, "standby", now, client_ip)
            return {
                "granted": False, "reason": "lease_held", "owner_node_id": node_id,
                "config_revision": cfg_rev, "expires_at_ts": float(lease["expires_ts"]),
                "expires_at": _epoch_text(lease["expires_ts"]),
            }
        token = "lease_" + secrets.token_urlsafe(32)
        expires = now + LEASE_TTL_SECONDS
        conn.execute("DELETE FROM dm_sync_lease WHERE id=1")
        conn.execute(
            "INSERT INTO dm_sync_lease(id, owner_node_id, lease_token_hash, acquired_ts, renewed_ts, "
            "expires_ts, config_revision, updated_at) VALUES(1,?,?,?,?,?,?,?)",
            (node_id, _hash(token), now, now, expires, cfg_rev, db.now_str()),
        )
        _heartbeat(conn, node_id, "executing", now, client_ip)
        return {
            "granted": True, "renewed": False, "lease_token": token,
            "owner_node_id": node_id, "config_revision": cfg_rev,
            "expires_at_ts": expires, "expires_at": _epoch_text(expires),
            "lease_ttl_seconds": LEASE_TTL_SECONDS,
        }


def release_lease(conn, node_id, body, client_ip="", now_ts=None):
    if not isinstance(body, dict) or set(body) - {"lease_token"}:
        raise NodeError(400, "请求体非法")
    token = body.get("lease_token")
    now = _now(now_ts)
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM dm_sync_nodes WHERE node_id=?", (str(node_id),)).fetchone()
        if row is None or not row["enabled"]:
            raise NodeError(403, "执行节点不存在或已停用")
        lease = conn.execute("SELECT * FROM dm_sync_lease WHERE id=1").fetchone()
        released = False
        if (
            lease is not None and lease["owner_node_id"] == node_id and isinstance(token, str)
            and token and hmac.compare_digest(str(lease["lease_token_hash"]), _hash(token))
        ):
            conn.execute("DELETE FROM dm_sync_lease WHERE id=1")
            released = True
        if lease is None or released or lease["owner_node_id"] == node_id:
            _heartbeat(conn, node_id, "idle", now, client_ip)
    return {"released": released}


def record_result(conn, node_id, body, now_ts=None):
    if not isinstance(body, dict):
        raise NodeError(400, "请求体必须是 JSON 对象")
    unknown = sorted(set(body) - {"status", "error"})
    if unknown:
        raise NodeError(400, "请求含未知字段：%s" % ", ".join(unknown))
    status = body.get("status")
    if status not in ("ok", "failed"):
        raise NodeError(400, "status 必须是 ok 或 failed")
    error = str(body.get("error") or "")[:1000] if status == "failed" else ""
    now = _now(now_ts)
    label = db.now_str() if now_ts is None else _epoch_text(now)
    with db.transaction(conn):
        row = conn.execute("SELECT enabled FROM dm_sync_nodes WHERE node_id=?", (str(node_id),)).fetchone()
        if row is None or not row["enabled"]:
            raise NodeError(403, "执行节点不存在或已停用")
        conn.execute(
            "UPDATE dm_sync_nodes SET last_result=?, last_result_at=?, last_error=?, updated_at=? "
            "WHERE node_id=?",
            (status, label, error, label, node_id),
        )
    return {"ok": True, "node_id": node_id, "last_result": status, "last_result_at": label, "last_error": error}


# ---------------------------------------------------------------- 查询/状态
def list_nodes(conn, now_ts=None):
    now = _now(now_ts)
    cfg = scheduler_cfg.get_config(conn)
    executor = cfg.get("executor") or {"mode": "auto", "node_id": None}
    lease = conn.execute("SELECT * FROM dm_sync_lease WHERE id=1").fetchone()
    active_owner = None
    if (
        lease is not None and float(lease["expires_ts"] or 0) > now
        and int(lease["config_revision"] or 0) == int(cfg.get("revision") or 0)
    ):
        active_owner = lease["owner_node_id"]
    result = []
    for row in conn.execute("SELECT * FROM dm_sync_nodes ORDER BY created_at DESC, node_id"):
        last_ts = float(row["last_heartbeat_ts"] or 0)
        online = bool(last_ts and now - last_ts <= NODE_ONLINE_SECONDS)
        enabled = bool(row["enabled"])
        if not enabled:
            status = "disabled"
        elif not online:
            status = "offline"
        elif active_owner == row["node_id"]:
            status = "executing"
        elif row["last_status"] == "standby":
            status = "standby"
        else:
            status = "idle"
        result.append({
            "node_id": row["node_id"],
            "name": row["name"],
            "enabled": enabled,
            "online": online,
            "status": status,
            "is_executor": active_owner == row["node_id"],
            "designated_executor": bool(
                executor.get("mode") == "manual" and executor.get("node_id") == row["node_id"]
            ),
            "last_heartbeat_at": row["last_heartbeat_at"],
            "last_heartbeat_ts": row["last_heartbeat_ts"],
            "last_status": row["last_status"],
            "last_result": row["last_result"],
            "last_result_at": row["last_result_at"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    return result


def lease_summary(conn, now_ts=None):
    now = _now(now_ts)
    lease = conn.execute("SELECT * FROM dm_sync_lease WHERE id=1").fetchone()
    if lease is None or float(lease["expires_ts"] or 0) <= now:
        return None
    cfg = scheduler_cfg.get_config(conn)
    if int(lease["config_revision"] or 0) != int(cfg.get("revision") or 0):
        return None
    owner = conn.execute("SELECT name FROM dm_sync_nodes WHERE node_id=?", (lease["owner_node_id"],)).fetchone()
    return {
        "owner_node_id": lease["owner_node_id"],
        "owner_name": owner["name"] if owner is not None else "",
        "acquired_at_ts": float(lease["acquired_ts"] or 0),
        "acquired_at": _epoch_text(lease["acquired_ts"]),
        "renewed_at_ts": float(lease["renewed_ts"] or 0),
        "renewed_at": _epoch_text(lease["renewed_ts"]),
        "expires_at_ts": float(lease["expires_ts"] or 0),
        "expires_at": _epoch_text(lease["expires_ts"]),
        "config_revision": int(lease["config_revision"] or 0),
    }


def status_summary(conn, now_ts=None):
    cfg = scheduler_cfg.get_config(conn)
    return {
        "scheduler": cfg,
        "executor": cfg.get("executor") or {"mode": "auto", "node_id": None},
        "nodes": list_nodes(conn, now_ts),
        "lease": lease_summary(conn, now_ts),
        "server_now_ts": _now(now_ts),
        "lease_ttl_seconds": LEASE_TTL_SECONDS,
        "online_seconds": NODE_ONLINE_SECONDS,
    }


# ---------------------------------------------------------------- 写入事务校验
def assert_write_allowed(conn, worker_node_id=None, lease_token=None):
    """节点凭据发起的所有落账写操作必须在事务内持有本节点有效租约。

    worker_node_id 为 None 仅用于旧全局令牌兼容路径；API 层在存在注册节点时
    不会把全局令牌请求送到这里。
    """
    if worker_node_id is None:
        return None
    now = time.time()
    row = conn.execute("SELECT * FROM dm_sync_nodes WHERE node_id=?", (str(worker_node_id),)).fetchone()
    if row is None or not row["enabled"]:
        raise NodeError(403, "执行节点不存在或已停用")
    lease = conn.execute("SELECT * FROM dm_sync_lease WHERE id=1").fetchone()
    if (
        lease is None
        or lease["owner_node_id"] != worker_node_id
        or not isinstance(lease_token, str) or not lease_token
        or not hmac.compare_digest(str(lease["lease_token_hash"]), _hash(lease_token))
        or float(lease["expires_ts"] or 0) <= now
    ):
        raise NodeError(409, "未持有有效的同步租约，另一个节点可能已接管；请等待下一轮重新抢占")
    current = scheduler_cfg.get_config(conn)
    if int(lease["config_revision"] or 0) != int(current.get("revision") or 0):
        raise NodeError(409, "同步配置已变更，当前租约已失效，请使用最新配置重新抢占")
    executor = current.get("executor") or {"mode": "auto", "node_id": None}
    if executor.get("mode") == "manual" and executor.get("node_id") != worker_node_id:
        raise NodeError(409, "当前定时同步已手动指定其他执行节点，本节点不能写入")
    return True
