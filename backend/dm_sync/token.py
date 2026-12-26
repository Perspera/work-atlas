# -*- coding: utf-8 -*-
"""DM 同步上传令牌：与 WMS 自动下载令牌同思路，独立 meta 前缀、独立请求头。

- 明文只在轮换接口返回一次，库内只保留 SHA-256 摘要；
- 机器人携带 X-DM-Token，即使浏览器已登录也不拿 Cookie 做机器鉴权；
- 未配置返回 None（调用方 503），错误返回 False（调用方 401）。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from backend.core import db

META_HASH = "dm_sync_token_hash"
META_CREATED = "dm_sync_token_created_at"
META_LAST_USED = "dm_sync_token_last_used_at"
MIN_TOKEN_LENGTH = 20


def _digest(token):
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def rotate(conn):
    """生成新令牌并立即替换旧令牌；明文只返回这一次。"""
    token = secrets.token_urlsafe(32)
    now = db.now_str()
    with db.transaction(conn):
        db.set_meta(conn, META_HASH, _digest(token))
        db.set_meta(conn, META_CREATED, now)
        db.set_meta(conn, META_LAST_USED, "")
    return {"token": token, "created_at": now}


def verify(conn, token):
    """未配置 -> None；配置了但令牌不匹配 -> False；匹配 -> True。"""
    expected = db.get_meta(conn, META_HASH, "")
    if not expected:
        return None
    provided = str(token or "").strip()
    if len(provided) < MIN_TOKEN_LENGTH:
        return False
    return hmac.compare_digest(expected, _digest(provided))


def mark_used(conn):
    """记录最近一次成功使用时间（只写 meta，不改变令牌本身）。"""
    db.set_meta(conn, META_LAST_USED, db.now_str())


def status(conn):
    """给管理页的状态：绝不返回摘要或明文。"""
    return {
        "configured": bool(db.get_meta(conn, META_HASH, "")),
        "created_at": db.get_meta(conn, META_CREATED, ""),
        "last_used_at": db.get_meta(conn, META_LAST_USED, ""),
        "min_length": MIN_TOKEN_LENGTH,
    }
