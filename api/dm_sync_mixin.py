# -*- coding: utf-8 -*-
"""DM 同步：机器上传接口（X-DM-Token）+ 管理只读/令牌接口。"""
from __future__ import annotations

import json
import re

from backend.core import db
from backend import dm_incremental
from backend.dm_sync import ledger
from backend.dm_sync import scheduler_config as scheduler_cfg
from backend.dm_sync import token as dm_token
from api.runtime import ApiError, HUB


class DmSyncMixin:

    def _dm_read_auth(self):
        """状态类只读 GET：后台会话(action.scan) 或机器人令牌(X-DM-Token) 均可。

        令牌接口本身（查看/轮换）仍只允许后台会话，机器人令牌不能管理自己。
        """
        if self.headers.get("X-DM-Token") is not None:
            self._dm_machine_token_ok()
            return
        self.require("action.scan")

    # ------------------------------------------------------------ 机器令牌鉴权
    def _dm_machine_token_ok(self):
        if self.conn is None:
            self.conn = db.connect()
        verdict = dm_token.verify(self.conn, self.headers.get("X-DM-Token"))
        if verdict is None:
            raise ApiError(503, "未配置 DM 同步令牌，请管理员先在管理接口生成")
        if not verdict:
            db.audit(self.conn, None, self.client_ip(), "dm_sync.auth.fail", self.path, "令牌错误")
            raise ApiError(401, "DM 同步令牌不正确")
        return True

    def _dm_call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ledger.LedgerError as exc:
            raise ApiError(exc.status, exc.message)

    def handle_dm_sync_machine(self, method, path):
        """在 require_login 之前调用；只接管四个机器上传 POST，不碰管理 GET。"""
        if method != "POST":
            return False
        if path == "/api/dm-sync/batches":
            self._dm_machine_token_ok()
            body = self.read_json()
            result = self._dm_call(ledger.create_batch, self.conn, body)
            dm_token.mark_used(self.conn)
            db.audit(self.conn, None, self.client_ip(), "dm_sync.batch.create", result.get("run_id"),
                     "query=%s wh=%s rows=%s chunks=%s duplicate=%s"
                     % (result.get("query_code"), result.get("warehouse_code"), result.get("expected_rows"),
                        result.get("total_chunks"), result.get("duplicate")))
            self.json_out(result)
            return True

        match = re.match(r"^/api/dm-sync/batches/([^/]+)/chunks$", path)
        if match:
            self._dm_machine_token_ok()
            body = self.read_json()
            result = self._dm_call(ledger.add_chunk, self.conn, match.group(1), body)
            self.json_out(result)
            return True

        match = re.match(r"^/api/dm-sync/batches/([^/]+)/finalize$", path)
        if match:
            self._dm_machine_token_ok()
            body = self.read_json()
            result = self._dm_call(ledger.finalize_batch, self.conn, match.group(1), body)
            dm_token.mark_used(self.conn)
            db.audit(self.conn, None, self.client_ip(), "dm_sync.batch.finalize", result.get("run_id"),
                     "status=%s rows=%s duplicate=%s"
                     % (result.get("status"), result.get("stored_rows"), result.get("duplicate")))
            self.json_out(result)
            return True

        match = re.match(r"^/api/dm-sync/batches/([^/]+)/apply$", path)
        if match:
            self._dm_machine_token_ok()
            result = self._dm_call(
                dm_incremental.apply_committed_batch, self.conn, match.group(1),
                applied_by="dm_sync",
            )
            dm_token.mark_used(self.conn)
            # 增量落账写入 ship_lines / inbound_lines 后推进数据版本并广播，
            # 已打开的页面（含侧栏“出库数据更新”时间）会立即重取最新数据。
            # 重复 apply 没有新写入，不重复广播。
            if not result.get("duplicate"):
                wh_code = result.get("warehouse_code") or ""
                scope = db.warehouse_scope(wh_code) if wh_code else "global"
                db.bump_version(self.conn, [scope] if wh_code else None)
                HUB.broadcast(db.get_version(self.conn), scope)
            counts = result.get("counts") or {}
            db.audit(self.conn, None, self.client_ip(), "dm_sync.batch.apply", result.get("run_id"),
                     "status=%s duplicate=%s query=%s wh=%s incoming=%s inserted=%s taken_over=%s "
                     "updated=%s frozen_legacy=%s frozen_dm=%s"
                     % (result.get("status"), result.get("duplicate"), result.get("query_code"),
                        result.get("warehouse_code"), counts.get("incoming_rows"),
                        counts.get("inserted"), counts.get("taken_over"), counts.get("updated"),
                        counts.get("frozen_legacy"), counts.get("frozen_dm")))
            self.json_out(result)
            return True

        if path == "/api/dm-sync/failures":
            self._dm_machine_token_ok()
            body = self.read_json()
            result = self._dm_call(ledger.record_failure, self.conn, body)
            db.audit(self.conn, None, self.client_ip(), "dm_sync.batch.failure",
                     result.get("run_id") or (str(body.get("query_code")) + "/" + str(body.get("warehouse_code"))),
                     "ignored=%s" % result.get("ignored", False))
            self.json_out(result)
            return True
        return False

    # ------------------------------------------------------------ 定时同步配置
    def _dm_scheduler_runtime_result(self):
        try:
            return scheduler_cfg.runtime_config(self.conn)
        except scheduler_cfg.SchedulerConfigError as exc:
            raise ApiError(exc.status, exc.message)

    def handle_dm_sync_scheduler_runtime(self):
        """执行器读取运行配置：仅 X-DM-Token，在登录拦截之前调用。"""
        self._dm_machine_token_ok()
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

    # ------------------------------------------------------------ 管理接口（会话 + 权限）
    def api_dm_sync_token_get(self, _match, _query):
        self.require("action.scan")
        self.json_out(dm_token.status(self.conn))

    def api_dm_sync_token_rotate(self, _match, _query):
        self.require("action.scan")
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
