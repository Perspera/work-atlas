# -*- coding: utf-8 -*-
"""最小 Streamable HTTP MCP 客户端，只用于 DataDrive 的 query_direct。"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from .config import (
    DATADRIVE_PAGE_SIZE,
    DEFAULT_CREDENTIALS_FILE,
    DEFAULT_MCP_TOKEN_ENV,
    DEFAULT_MCP_URL,
)
from .logging_util import redact_text
from .resilience import FatalRemoteError, TransientRemoteError, classify_remote_error


class McpClientError(FatalRemoteError):
    """MCP 响应结构不符合预期或远端返回 JSON-RPC error。"""


def _read_credential(ref, path=None):
    path = Path(path or DEFAULT_CREDENTIALS_FILE)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    match = re.search(r"^\s*" + re.escape(ref) + r"\s*:\s*(.+?)\s*$", text, re.M)
    if not match:
        return None
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    return value


def load_mcp_token(token=None, env_name=DEFAULT_MCP_TOKEN_ENV, credentials_file=None):
    """令牌优先级：显式参数 → 环境变量 → 本地 DSH credentials；不写入日志。"""
    value = token or os.environ.get(env_name)
    source = "explicit" if token else ("environment" if value else None)
    if not value:
        value = _read_credential(env_name, credentials_file)
        source = "credentials" if value else None
    if not value:
        raise FatalRemoteError(
            "缺少 DataDrive MCP 令牌：请设置环境变量 %s，或在本地 credentials 中配置同名字段" % env_name
        )
    value = value.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value or any(ch.isspace() for ch in value):
        raise FatalRemoteError("DataDrive MCP 令牌格式不合法（不能包含空白）")
    return value, source


def _rpc_error_text(error):
    if isinstance(error, dict):
        message = error.get("message") or ""
        data = error.get("data")
        if data is not None:
            return "%s %s" % (message, json.dumps(data, ensure_ascii=False))
        return str(message)
    return str(error)


class StreamableHttpMcpClient:
    """对 DataDrive MCP 的同步 HTTP 客户端。

    连接/5xx/429/超时抛 TransientRemoteError；鉴权/语法/工具错误抛 FatalRemoteError。
    """

    def __init__(self, url=None, token=None, token_env=None, timeout=30.0, credentials_file=None):
        self.url = (url or os.environ.get("DM_MCP_URL") or DEFAULT_MCP_URL).strip()
        env_name = token_env or DEFAULT_MCP_TOKEN_ENV
        self.token, self.token_source = load_mcp_token(token, env_name, credentials_file)
        self.timeout = float(timeout)
        self.session_id = None
        self.next_id = 0
        self.server_info = {}
        self.protocol_version = "2025-06-18"
        # DataDrive 是内网直连地址；绕过桌面代理，避免请求被送到无意义的上游代理。
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _headers(self):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _raise_for_http_error(self, exc, method):
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        text = redact_text("HTTP %s calling MCP %s: %s" % (exc.code, method, body[:1500]), (self.token,))
        if exc.code in (401, 403, 404, 405, 406, 422):
            raise FatalRemoteError(text) from None
        if exc.code == 429 or 500 <= exc.code <= 599:
            raise TransientRemoteError(text) from None
        raise FatalRemoteError(text) from None

    def _post(self, payload, expect_response=True, timeout=None):
        method = payload.get("method")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers=self._headers(), method="POST")
        try:
            response = self.opener.open(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            self._raise_for_http_error(exc, method)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise TransientRemoteError(
                redact_text("MCP 连接失败（%s）：%s" % (method, exc), (self.token,))
            ) from None
        with response:
            sid = response.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            ctype = (response.headers.get("Content-Type") or "").lower()
            if not expect_response:
                response.read()
                return None
            want_id = payload.get("id")
            if "text/event-stream" in ctype:
                data_lines = []
                while True:
                    raw = response.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line == "":
                        if data_lines:
                            blob = "\n".join(data_lines)
                            data_lines = []
                            try:
                                obj = json.loads(blob)
                            except json.JSONDecodeError:
                                obj = None
                            if isinstance(obj, dict) and obj.get("id") == want_id:
                                return obj
                            if isinstance(obj, list):
                                for item in obj:
                                    if isinstance(item, dict) and item.get("id") == want_id:
                                        return item
                        continue
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip(" "))
                raise McpClientError("SSE 流关闭但没有返回 id=%r 的 JSON-RPC 响应" % (want_id,))
            raw_body = response.read().decode("utf-8", "replace")
            try:
                obj = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                raise McpClientError("MCP 返回非 JSON 响应：%s" % str(exc)[:200]) from None
            if isinstance(obj, list):
                for item in obj:
                    if isinstance(item, dict) and item.get("id") == want_id:
                        return item
                raise McpClientError("JSON-RPC 批量响应中没有请求 id")
            if not isinstance(obj, dict):
                raise McpClientError("JSON-RPC 响应不是对象")
            return obj

    def initialize(self):
        self.next_id = 1
        response = self._post({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "work-atlas-dm-sync", "version": "1.0.0"},
            },
        })
        if "error" in response:
            message = redact_text(
                "MCP initialize 失败：" + _rpc_error_text(response.get("error")), (self.token,)
            )
            raise classify_remote_error(message)(message)
        result = response.get("result") or {}
        self.server_info = result.get("serverInfo") or {}
        if result.get("protocolVersion"):
            self.protocol_version = result["protocolVersion"]
        self._post(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            expect_response=False,
        )
        return self.server_info

    def call_tool(self, name, arguments, timeout=None):
        self.next_id += 1
        request_id = self.next_id
        response = self._post({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }, timeout=timeout)
        if "error" in response:
            message = redact_text(
                "tools/call %s 失败：%s" % (name, _rpc_error_text(response.get("error"))[:1500]),
                (self.token,),
            )
            raise classify_remote_error(message)(message)
        result = response.get("result") or {}
        text_parts = []
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text_parts.append(item.get("text") or "")
        text = "".join(text_parts)
        if result.get("isError"):
            message = redact_text("工具 %s 返回错误：%s" % (name, text[:2000]), (self.token,))
            raise classify_remote_error(message)(message)
        if result.get("structuredContent") is not None:
            return result["structuredContent"]
        if not text:
            raise McpClientError("工具 %s 返回空内容" % name)
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise McpClientError("工具 %s 返回的文本不是 JSON：%s" % (name, str(exc)[:200])) from None

    @staticmethod
    def unwrap_table(payload):
        if isinstance(payload, dict) and "columns" in payload and "rows" in payload:
            inner = payload
        elif isinstance(payload, dict) and "result" in payload:
            inner = payload["result"]
            if isinstance(inner, str):
                try:
                    inner = json.loads(inner)
                except json.JSONDecodeError as exc:
                    raise McpClientError("query_direct 内层 result 不是 JSON：%s" % exc) from None
        else:
            raise McpClientError("query_direct 响应结构异常")
        if not isinstance(inner, dict) or "columns" not in inner or "rows" not in inner:
            raise McpClientError("query_direct 响应缺少 columns/rows")
        columns = inner.get("columns")
        rows = inner.get("rows")
        if not isinstance(columns, list) or not isinstance(rows, list):
            raise McpClientError("query_direct 的 columns/rows 类型异常")
        return columns, rows

    def query_direct(self, sql, ds_id, max_rows, timeout=None):
        """执行只读 query_direct，返回原始行数组（必要时 OFFSET/FETCH 分页）。

        DataDrive 单次 query_direct 最多返回 DATADRIVE_PAGE_SIZE 行；即使
        max_rows 更大也会被静默截断。max_rows 超过该值时逐页追加
        ``OFFSET n ROWS FETCH NEXT 5000 ROWS ONLY``，直到返回不足一页。
        """
        max_rows = int(max_rows)
        if max_rows < 1:
            raise McpClientError("query_direct 的 max_rows 必须为正整数")
        if max_rows <= DATADRIVE_PAGE_SIZE:
            payload = self.call_tool("query_direct", {
                "ds_id": int(ds_id),
                "sql": sql,
                "max_rows": max_rows,
            }, timeout=timeout)
            _columns, rows = self.unwrap_table(payload)
            return rows

        all_rows = []
        offset = 0
        while True:
            page_sql = sql.rstrip().rstrip(";") + (
                "\nOFFSET %d ROWS FETCH NEXT %d ROWS ONLY" % (offset, DATADRIVE_PAGE_SIZE)
            )
            payload = self.call_tool("query_direct", {
                "ds_id": int(ds_id),
                "sql": page_sql,
                "max_rows": DATADRIVE_PAGE_SIZE,
            }, timeout=timeout)
            _columns, page_rows = self.unwrap_table(payload)
            if not page_rows:
                break
            if len(all_rows) + len(page_rows) > max_rows:
                raise McpClientError(
                    "query_direct 返回行数超过 manifest.max_rows=%d；为避免静默截断已中止" % max_rows
                )
            all_rows.extend(page_rows)
            if len(page_rows) < DATADRIVE_PAGE_SIZE:
                break
            offset += len(page_rows)
        return all_rows

    def my_identity(self):
        return self.call_tool("my_identity", {})
