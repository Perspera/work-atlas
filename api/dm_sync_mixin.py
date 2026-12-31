# -*- coding: utf-8 -*-
"""DM 同步：机器上传接口（全局令牌/执行节点凭据）+ 管理接口。

鉴权兼容策略：
- 尚无已注册执行节点时，旧版全局 X-DM-Token 仍可完成上传/落账（单机/旧脚本兼容）；
- 只要存在任意已注册节点，取数落账必须使用节点凭据 X-DM-Node-Id/X-DM-Node-Token
  + 有效租约 X-DM-Lease-Token；全局令牌只用于节点注册等管理动作；
- 管理只读 GET 仍可用后台会话(action.scan)或全局令牌。
"""
from __future__ import annotations

import json
import re

from backend.core import db
from backend import dm_incremental
from backend.dm_sync import ledger
from backend.dm_sync import nodes as sync_nodes
from backend.dm_sync import scheduler_config as scheduler_cfg
from backend.dm_sync import token as dm_token
from api.runtime import ApiError, HUB


class DmSyncMixin:

    def _dm_read_auth(self):
        """状态类只读 GET：后台会话(action.scan) 或机器人令牌均可。

        令牌接口本身（查看/轮换）仍只允许后台会话，机器人令牌不能管理自己。
        """
        if self.headers.get("X-DM-Node-Id") is not None or self.headers.get("X-DM-Node-Token") is not None:
            self._dm_node_auth()
            return
        if self.headers.get("X-DM-Token") is not None:
            self._dm_machine_token_ok()
            return
        # 后台会话查看 DM 批次/状态涉及全仓数据与令牌管理，仅总部管理员可用。
        self._wh_require_admin()

    def _dm_ensure_conn(self):
        if self.conn is None:
            self.conn = db.connect()

    # ------------------------------------------------------------ 全局令牌鉴权
    def _dm_machine_token_ok(self):
        self._dm_ensure_conn()
        verdict = dm_token.verify(self.conn, self.headers.get("X-DM-Token"))
        if verdict is None:
            raise ApiError(503, "未配置 DM 同步令牌，请管理员先在管理接口生成")
        if not verdict:
            db.audit(self.conn, None, self.client_ip(), "dm_sync.auth.fail", self.path, "令牌错误")
            raise ApiError(401, "DM 同步令牌不正确")
        return True

    def _dm_has_node_headers(self):
        return (
            self.headers.get("X-DM-Node-Id") is not None
            or self.headers.get("X-DM-Node-Token") is not None
        )

    def _dm_node_auth(self):
        """校验节点凭据，返回 {kind:"node", node_id, lease_token}。"""
        self._dm_ensure_conn()
        node_id = (self.headers.get("X-DM-Node-Id") or "").strip()
        node_token = (self.headers.get("X-DM-Node-Token") or "").strip()
        if not node_id or not node_token:
            raise ApiError(401, "缺少执行节点凭据")
        row = sync_nodes.verify_node_token(self.conn, node_id, node_token)
        if row is None:
            db.audit(self.conn, None, self.client_ip(), "dm_sync.node_auth.fail", self.path, "节点凭据错误或节点已停用")
            raise ApiError(401, "执行节点凭据不正确或节点已停用")
        return {
            "kind": "node",
            "node_id": node_id,
            "lease_token": (self.headers.get("X-DM-Lease-Token") or "").strip() or None,
        }

    def _dm_node_count(self):
        """已注册节点数（含停用节点）；停用节点不应解除全局令牌的取数/落账限制。"""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM dm_sync_nodes"
        ).fetchone()
        return int(row["n"] if row is not None else 0)

    def _dm_data_auth(self):
        """取数/落账等数据面接口鉴权。

        节点凭据必须持有有效租约（在入口和账本写事务内都会校验）；
        全局令牌仅在尚无注册节点时兼容放行，避免旧下载机绕过租约并发写入。
        """
        self._dm_ensure_conn()
        if self._dm_has_node_headers():
            ctx = self._dm_node_auth()
            try:
                sync_nodes.assert_write_allowed(self.conn, ctx["node_id"], ctx.get("lease_token"))
            except sync_nodes.NodeError as exc:
                raise ApiError(exc.status, exc.message)
            return ctx
        self._dm_machine_token_ok()
        if self._dm_node_count() > 0:
            db.audit(
                self.conn, None, self.client_ip(), "dm_sync.auth.global_rejected", self.path,
                "已注册执行节点，全局令牌不能用于取数落账",
            )
            raise ApiError(403, "已启用执行节点租约，全局 DM 令牌不能再取数或落账；请让当前机器注册为执行节点")
        return {"kind": "global", "node_id": None, "lease_token": None}

    def _dm_runtime_auth(self):
        """读取定时运行配置：节点凭据或（尚未注册节点的）旧全局令牌。"""
        self._dm_ensure_conn()
        if self._dm_has_node_headers():
            return self._dm_node_auth()
        self._dm_machine_token_ok()
        if self._dm_node_count() > 0:
            raise ApiError(403, "已启用执行节点租约，请使用节点凭据读取定时同步配置")
        return {"kind": "global", "node_id": None, "lease_token": None}

    def _dm_mark_used(self, ctx):
        if not ctx or ctx.get("kind") != "node":
            dm_token.mark_used(self.conn)

    def _dm_call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (ledger.LedgerError, sync_nodes.NodeError) as exc:
            raise ApiError(exc.status, exc.message)

    def _dm_audit(self, ctx, action, target, detail=""):
        prefix = ""
        if ctx and ctx.get("kind") == "node":
            prefix = "node=%s " % ctx.get("node_id")
        db.audit(self.conn, None, self.client_ip(), action, target, prefix + str(detail or ""))

    def handle_dm_sync_machine(self, method, path):
        """在 require_login 之前调用；只接管机器相关 POST，不碰管理 GET。"""
        if method != "POST":
            return False

        # ---- 执行节点注册/心跳/租约/结果上报 ----
        if path == "/api/dm-sync/nodes/enroll":
            self._dm_machine_token_ok()
            body = self.read_json()
            if not isinstance(body, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            unknown = sorted(set(body) - {"name"})
            if unknown:
                raise ApiError(400, "请求含未知字段：%s" % ", ".join(unknown))
            name = body.get("name")
            if name is not None and not isinstance(name, str):
                raise ApiError(400, "name 必须是字符串")
            result = self._dm_call(sync_nodes.register_node, self.conn, name, self.client_ip())
            dm_token.mark_used(self.conn)
            db.audit(
                self.conn, None, self.client_ip(), "dm_sync.node.enroll", result["node_id"],
                "name=%s" % result.get("name"),
            )
            self.json_out(result)
            return True

        if path == "/api/dm-sync/scheduler/lease":
            ctx = self._dm_node_auth()
            body = self.read_json()
            result = self._dm_call(sync_nodes.claim_lease, self.conn, ctx["node_id"], body, self.client_ip())
            if result.get("granted") and not result.get("renewed"):
                self._dm_audit(
                    ctx, "dm_sync.lease.acquire", ctx["node_id"],
                    "config_revision=%s expires_at=%s" % (result.get("config_revision"), result.get("expires_at")),
                )
            self.json_out(result)
            return True

        if path == "/api/dm-sync/scheduler/lease/release":
            ctx = self._dm_node_auth()
            body = self.read_json()
            result = self._dm_call(sync_nodes.release_lease, self.conn, ctx["node_id"], body, self.client_ip())
            if result.get("released"):
                self._dm_audit(ctx, "dm_sync.lease.release", ctx["node_id"], "")
            self.json_out(result)
            return True

        if path == "/api/dm-sync/scheduler/nodes/report":
            ctx = self._dm_node_auth()
            body = self.read_json()
            result = self._dm_call(sync_nodes.record_result, self.conn, ctx["node_id"], body)
            self.json_out(result)
            return True

        # ---- 账本上传/落账（节点 + 租约，或尚无节点时的旧全局令牌） ----
        if path == "/api/dm-sync/batches":
            ctx = self._dm_data_auth()
            body = self.read_json()
            result = self._dm_call(
                ledger.create_batch, self.conn, body,
                worker_node_id=ctx.get("node_id"), worker_lease_token=ctx.get("lease_token"),
            )
            self._dm_mark_used(ctx)
            self._dm_audit(
                ctx, "dm_sync.batch.create", result.get("run_id"),
                "query=%s wh=%s rows=%s chunks=%s duplicate=%s"
                % (result.get("query_code"), result.get("warehouse_code"), result.get("expected_rows"),
                   result.get("total_chunks"), result.get("duplicate")),
            )
            self.json_out(result)
            return True

        match = re.match(r"^/api/dm-sync/batches/([^/]+)/chunks$", path)
        if match:
            ctx = self._dm_data_auth()
            body = self.read_json()
            result = self._dm_call(
                ledger.add_chunk, self.conn, match.group(1), body,
                worker_node_id=ctx.get("node_id"), worker_lease_token=ctx.get("lease_token"),
            )
            self.json_out(result)
            return True

        match = re.match(r"^/api/dm-sync/batches/([^/]+)/finalize$", path)
        if match:
            ctx = self._dm_data_auth()
            body = self.read_json()
            result = self._dm_call(
                ledger.finalize_batch, self.conn, match.group(1), body,
                worker_node_id=ctx.get("node_id"), worker_lease_token=ctx.get("lease_token"),
            )
            self._dm_mark_used(ctx)
            self._dm_audit(
                ctx, "dm_sync.batch.finalize", result.get("run_id"),
                "status=%s rows=%s duplicate=%s"
                % (result.get("status"), result.get("stored_rows"), result.get("duplicate")),
            )
            self.json_out(result)
            return True

        match = re.match(r"^/api/dm-sync/batches/([^/]+)/apply$", path)
        if match:
            ctx = self._dm_data_auth()
            result = self._dm_call(
                dm_incremental.apply_committed_batch, self.conn, match.group(1),
                applied_by="dm_sync",
                worker_node_id=ctx.get("node_id"), worker_lease_token=ctx.get("lease_token"),
            )
            self._dm_mark_used(ctx)
            # 增量落账写入 ship_lines / inbound_lines 后推进数据版本并广播，
            # 已打开的页面（含侧栏“出库数据更新”时间）会立即重取最新数据。
            # 重复 apply 没有新写入，不重复广播。
            if not result.get("duplicate"):
                wh_code = result.get("warehouse_code") or ""
                scope = db.warehouse_scope(wh_code) if wh_code else "global"
                db.bump_version(self.conn, [scope] if wh_code else None)
                HUB.broadcast(db.get_version(self.conn), scope)
            counts = result.get("counts") or {}
            self._dm_audit(
                ctx, "dm_sync.batch.apply", result.get("run_id"),
                "status=%s duplicate=%s query=%s wh=%s incoming=%s inserted=%s taken_over=%s "
                "updated=%s frozen_legacy=%s frozen_dm=%s"
                % (result.get("status"), result.get("duplicate"), result.get("query_code"),
                   result.get("warehouse_code"), counts.get("incoming_rows"),
                   counts.get("inserted"), counts.get("taken_over"), counts.get("updated"),
                   counts.get("frozen_legacy"), counts.get("frozen_dm")),
            )
            self.json_out(result)
            return True

        if path == "/api/dm-sync/failures":
            ctx = self._dm_data_auth()
            body = self.read_json()
            result = self._dm_call(
                ledger.record_failure, self.conn, body,
                worker_node_id=ctx.get("node_id"), worker_lease_token=ctx.get("lease_token"),
            )
            self._dm_audit(
                ctx, "dm_sync.batch.failure",
                result.get("run_id") or (str(body.get("query_code")) + "/" + str(body.get("warehouse_code"))),
                "ignored=%s" % result.get("ignored", False),
            )
            self.json_out(result)
            return True
        return False

    # ------------------------------------------------------------ 定时同步配置/执行节点
    def _dm_scheduler_runtime_result(self):
        try:
            return scheduler_cfg.runtime_config(self.conn)
        except scheduler_cfg.SchedulerConfigError as exc:
            raise ApiError(exc.status, exc.message)

    def handle_dm_sync_scheduler_runtime(self):
        """执行器读取运行配置：节点凭据或尚无节点时的旧全局令牌，在登录拦截之前调用。"""
        self._dm_runtime_auth()
        self.json_out(self._dm_scheduler_runtime_result())

    def api_dm_sync_scheduler_runtime(self, _match, _query):
        self.handle_dm_sync_scheduler_runtime()

    def api_dm_sync_scheduler_config_save(self, _match, _query):
        self._wh_require_admin()
        body = self.read_json()
        try:
            doc = scheduler_cfg.save_config(self.conn, body, self.user, self.client_ip())
        except scheduler_cfg.SchedulerConfigConflict as exc:
            raise ApiError(exc.status, exc.message)
        except scheduler_cfg.SchedulerConfigError as exc:
            raise ApiError(exc.status, exc.message)
        db.bump_version(self.conn)
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "scheduler": doc})

    def api_dm_sync_executor(self, _match, _query):
        """数据源页「DM 同步执行节点」：节点列表、当前执行者、租约与心跳。"""
        self._wh_require_admin()
        payload = sync_nodes.status_summary(self.conn)
        payload["server_now"] = db.now_str()
        self.json_out(payload)

    def api_dm_sync_node_delete(self, match, _query):
        self._wh_require_admin()
        node_id = match.group(1)
        result = self._dm_call(sync_nodes.delete_node, self.conn, node_id)
        db.audit(self.conn, self.user, self.client_ip(), "dm_sync.node.delete", node_id, "")
        self.json_out({"ok": True, **result})

    # ------------------------------------------------------------ 管理接口（会话 + 权限）
    def api_dm_sync_token_get(self, _match, _query):
        self._wh_require_admin()
        self.json_out(dm_token.status(self.conn))

    def api_dm_sync_token_rotate(self, _match, _query):
        self._wh_require_admin()
        result = dm_token.rotate(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "dm_sync.token.rotate", "DM同步令牌",
                 "created_at=%s" % result.get("created_at"))
        self.json_out({"ok": True, "token": result["token"], "created_at": result["created_at"]})

    def api_dm_sync_catalog(self, _match, _query):
        self._dm_read_auth()
        self.json_out({"queries": ledger.list_catalog(self.conn)})

    def api_dm_sync_state(self, _match, _query):
        self._dm_read_auth()
        self.json_out({"states": ledger.list_state(self.conn)})

    def api_dm_sync_batches(self, _match, query):
        self._dm_read_auth()
        status = (query.get("status") or [""])[0].strip() or None
        warehouse = (query.get("warehouse") or [""])[0].strip()
        query_code = (query.get("query_code") or [""])[0].strip()
        try:
            limit = int((query.get("limit") or ["100"])[0])
        except (TypeError, ValueError):
            raise ApiError(400, "limit 必须是整数")
        if limit < 1 or limit > 500:
            raise ApiError(400, "limit 必须在 1-500 之间")
        if status and status not in ("staging", "committed", "failed", "applied"):
            raise ApiError(400, "status 不合法")
        # applied 是落账表推导出的虚拟状态：批次行仍为 committed，但可在页面筛“已落账”
        virtual_applied = status == "applied"
        ledger_status = status if status and not virtual_applied else None
        fetch_limit = min(500, max(limit, 200)) if (warehouse or query_code or virtual_applied) else limit
        result = self._dm_call(ledger.list_batches, self.conn, status=ledger_status, limit=fetch_limit)
        if warehouse:
            result = [item for item in result if item.get("warehouse_code") == warehouse]
        if query_code:
            result = [item for item in result if item.get("query_code") == query_code]
        run_ids = [item.get("run_id") for item in result if item.get("run_id")]
        applies = {}
        if run_ids:
            marks = ",".join("?" for _ in run_ids)
            for row in self.conn.execute(
                "SELECT run_id, applied_at, counts_json FROM dm_ledger_applies WHERE run_id IN (" + marks + ")",
                run_ids,
            ):
                try:
                    counts = json.loads(row["counts_json"] or "{}")
                except (TypeError, ValueError):
                    counts = {}
                applies[row["run_id"]] = {"applied_at": row["applied_at"], "counts": counts}
        for item in result:
            apply = applies.get(item.get("run_id"))
            item["applied"] = bool(apply)
            item["applied_at"] = apply["applied_at"] if apply else None
            item["apply_counts"] = apply["counts"] if apply else None
        if virtual_applied:
            result = [item for item in result if item.get("applied")]
        self.json_out({"batches": result[:limit]})

    def api_dm_sync_batch_detail(self, match, _query):
        self._dm_read_auth()
        result = self._dm_call(ledger.get_batch, self.conn, match.group(1))
        result = dict(result)
        result["ledger_apply"] = dm_incremental.get_apply(self.conn, match.group(1))
        self.json_out(result)
