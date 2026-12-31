# -*- coding: utf-8 -*-
"""云端 work-atlas 的 DM 同步机器接口客户端。"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import (
    DEFAULT_CLOUD_BATCH_TIMEOUT,
    DEFAULT_CLOUD_BASE_URL,
    DEFAULT_CLOUD_TIMEOUT,
    DEFAULT_CLOUD_TOKEN_ENV,
    DEFAULT_CREDENTIALS_FILE,
)
from .resilience import FatalRemoteError, TransientRemoteError


class CloudClientError(FatalRemoteError):
    """云端同步接口返回不可重试错误或结构异常。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def load_cloud_token(token=None, env_name=DEFAULT_CLOUD_TOKEN_ENV, credentials_file=None):
    """令牌优先级：显式参数 → 环境变量 → 本地 DSH credentials；不写入日志。"""
    value = token or os.environ.get(env_name)
    source = "explicit" if token else ("environment" if value else None)
    if not value:
        path = Path(credentials_file or DEFAULT_CREDENTIALS_FILE)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        match = re.search(r"^\s*" + re.escape(env_name) + r"\s*:\s*(.+?)\s*$", text, re.M)
        if match:
            value = match.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            source = "credentials"
    if not value:
        raise FatalRemoteError(
            "缺少云端 DM 同步令牌：请设置环境变量 %s，或在本地 credentials 中配置同名字段" % env_name
        )
    value = value.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value or any(ch.isspace() for ch in value):
        raise FatalRemoteError("云端 DM 同步令牌格式不合法（不能包含空白）")
    return value, source


class CloudClient:
    def __init__(
        self, base_url=None, token=None, token_env=None, timeout=DEFAULT_CLOUD_TIMEOUT,
        credentials_file=None, node_id=None, node_token=None, lease_token=None,
    ):
        self.base_url = (base_url or os.environ.get("DM_CLOUD_BASE_URL") or DEFAULT_CLOUD_BASE_URL).rstrip("/")
        self.node_id = (node_id or "").strip() or None
        self.node_token = (node_token or "").strip() or None
        self.lease_token = lease_token
        if self.node_id and self.node_token:
            # 已注册节点用独立节点凭据访问云端，不再依赖/发送全局令牌
            self.token, self.token_source = None, "node"
        else:
            self.node_id = None
            self.node_token = None
            self.token, self.token_source = load_cloud_token(token, token_env or DEFAULT_CLOUD_TOKEN_ENV, credentials_file)
        self.timeout = float(timeout)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method, path, body=None, timeout=None):
        headers = {"Accept": "application/json"}
        if self.node_id and self.node_token:
            headers["X-DM-Node-Id"] = self.node_id
            headers["X-DM-Node-Token"] = self.node_token
            if self.lease_token:
                headers["X-DM-Lease-Token"] = self.lease_token
        else:
            headers["X-DM-Token"] = self.token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with self.opener.open(request, timeout=timeout or self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                raw_error = exc.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                raw_error = ""
            message = "云端 DM 同步接口 HTTP %s（%s %s）：%s" % (
                exc.code, method, path, raw_error[:1500]
            )
            if exc.code == 429 or 500 <= exc.code <= 599:
                raise TransientRemoteError(message) from None
            raise CloudClientError(message, status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise TransientRemoteError("云端 DM 同步接口连接失败（%s %s）：%s" % (method, path, exc)) from None
        if not raw.strip():
            raise CloudClientError("云端 DM 同步接口返回空响应（%s %s）" % (method, path))
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CloudClientError("云端 DM 同步接口返回非 JSON 响应：%s" % str(exc)[:200]) from None
        if not isinstance(payload, dict):
            raise CloudClientError("云端 DM 同步接口响应不是 JSON 对象")
        return payload

    def create_batch(self, payload, timeout=None):
        return self._request("POST", "/api/dm-sync/batches", payload, timeout=timeout)

    def add_chunk(self, run_id, payload, timeout=None):
        run = urllib.parse.quote(str(run_id), safe="")
        return self._request("POST", "/api/dm-sync/batches/%s/chunks" % run, payload, timeout=timeout)

    def finalize(self, run_id, payload, timeout=None):
        run = urllib.parse.quote(str(run_id), safe="")
        effective = timeout if timeout is not None else max(self.timeout, DEFAULT_CLOUD_BATCH_TIMEOUT)
        return self._request("POST", "/api/dm-sync/batches/%s/finalize" % run, payload, timeout=effective)

    def apply_batch(self, run_id, timeout=None):
        """把 committed 批次增量落账；服务端按 run_id 幂等。"""
        run = urllib.parse.quote(str(run_id), safe="")
        effective = timeout if timeout is not None else max(self.timeout, DEFAULT_CLOUD_BATCH_TIMEOUT)
        return self._request("POST", "/api/dm-sync/batches/%s/apply" % run, None, timeout=effective)

    def report_failure(self, payload, timeout=None):
        return self._request("POST", "/api/dm-sync/failures", payload, timeout=timeout)

    # ------------------------------------------------------------ 执行节点/租约
    def enroll_node(self, name, timeout=None):
        return self._request("POST", "/api/dm-sync/nodes/enroll", {"name": str(name or "")}, timeout=timeout)

    def claim_lease(self, payload, timeout=None):
        """心跳并抢占/续租；payload 含 active、config_revision、可选 lease_token。"""
        return self._request("POST", "/api/dm-sync/scheduler/lease", payload, timeout=timeout)

    def renew_lease(self, lease_token, config_revision, timeout=None):
        return self._request(
            "POST", "/api/dm-sync/scheduler/lease",
            {"active": True, "lease_token": lease_token, "config_revision": config_revision},
            timeout=timeout,
        )

    def release_lease(self, lease_token, timeout=None):
        return self._request(
            "POST", "/api/dm-sync/scheduler/lease/release", {"lease_token": lease_token}, timeout=timeout
        )

    def report_node_result(self, status, error=None, timeout=None):
        payload = {"status": status}
        if status == "failed":
            payload["error"] = str(error or "未知错误")
        return self._request("POST", "/api/dm-sync/scheduler/nodes/report", payload, timeout=timeout)

    # 管理只读接口（使用同一个 X-DM-Token；机器人可用来复核提交结果）。
    def get_batch(self, run_id, timeout=None):
        run = urllib.parse.quote(str(run_id), safe="")
        return self._request("GET", "/api/dm-sync/batches/%s" % run, timeout=timeout)

    def list_batches(self, status=None, limit=100, timeout=None):
        query = {"limit": str(limit)}
        if status:
            query["status"] = status
        return self._request("GET", "/api/dm-sync/batches?" + urllib.parse.urlencode(query), timeout=timeout)

    def list_state(self, timeout=None):
        return self._request("GET", "/api/dm-sync/state", timeout=timeout)

    def get_scheduler_runtime(self, timeout=None):
        """读取线上 DM 定时同步配置与目标仓库运行定义（机器令牌 GET）。"""
        return self._request("GET", "/api/dm-sync/scheduler-runtime", timeout=timeout)
