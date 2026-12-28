# -*- coding: utf-8 -*-
"""本机执行节点身份（node_id / node_token）的本地持久化与首次注册。

- ``tools/dm_sync/logs/node.json`` 仅保存在同步机本地（logs/ 已 gitignore），
  权限尽量收紧到仅当前用户可读写；云端只保存 token 的 SHA-256 哈希。
- 首次运行且没有本地节点身份时，用启动配置的全局机器人令牌调用一次
  ``/api/dm-sync/nodes/enroll`` 注册本机，随后日常取数/落账只用节点凭据。
- 删除 node.json 不会吊销云端节点记录，下次运行会注册为新节点；旧节点残留
  时保持离线状态，由管理员在页面上删除即可。
"""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path

from . import config

DEFAULT_NODE_FILE = config.DM_SYNC_DIR / "logs" / "node.json"


class NodeIdentityError(RuntimeError):
    """节点身份读取/注册失败。"""


def node_path(path=None):
    return Path(path or DEFAULT_NODE_FILE)


def load_node_credentials(path=None):
    """读取本地节点凭据；不存在/损坏/字段不完整返回 None（不抛出）。"""
    file_path = node_path(path)
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    node_id = raw.get("node_id")
    node_token = raw.get("node_token")
    if not isinstance(node_id, str) or not node_id.strip():
        return None
    if not isinstance(node_token, str) or not node_token.strip():
        return None
    return {
        "node_id": node_id.strip(),
        "node_token": node_token.strip(),
        "name": str(raw.get("name") or ""),
        "created_at": raw.get("created_at"),
    }


def save_node_credentials(path, credentials):
    """原子写入节点凭据，不改动其余字段。"""
    if not isinstance(credentials, dict) or not credentials.get("node_id") or not credentials.get("node_token"):
        raise NodeIdentityError("节点注册响应缺少 node_id/node_token")
    file_path = node_path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "node_id": str(credentials["node_id"]),
        "node_token": str(credentials["node_token"]),
        "name": str(credentials.get("name") or ""),
        "created_at": credentials.get("created_at"),
    }
    tmp = file_path.with_name(file_path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(file_path))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(str(file_path), 0o600)
    except OSError:
        pass
    return doc


def default_node_name():
    try:
        host = socket.gethostname()
    except OSError:
        host = ""
    return (host or "work-atlas-sync").strip()[:80]


def ensure_node_credentials(cloud, path=None, name=None):
    """返回已有节点凭据；没有则用全局令牌客户端注册并保存。"""
    existing = load_node_credentials(path)
    if existing is not None:
        return existing
    if not callable(getattr(cloud, "enroll_node", None)):
        raise NodeIdentityError("云端客户端不支持执行节点注册")
    try:
        payload = cloud.enroll_node((name or default_node_name())[:80])
    except Exception as exc:  # noqa: BLE001
        raise NodeIdentityError("执行节点注册失败：%s: %s" % (type(exc).__name__, exc)) from None
    if not isinstance(payload, dict) or not payload.get("node_id") or not payload.get("node_token"):
        raise NodeIdentityError("执行节点注册响应缺少 node_id/node_token")
    return save_node_credentials(path, payload)
