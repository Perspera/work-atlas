# -*- coding: utf-8 -*-
"""入库总览（M6）接口：概览/明细只读，预警阈值仅管理员可配置。"""
import json
import sqlite3

from backend.core import db
from backend.core import snapshots
from backend.core import warehouses
from backend.domain import inbound_alert_config
from backend.domain import inbound_flow
from backend.domain import inbound_board
from backend.domain import inbound_overview

from api.runtime import ApiError


class InboundMixin:
    def api_inbound_overview(self, _match, query):
        self.require("page.inbound")
        raw_days = (query.get("days") or [""])[0].strip()
        raw_date = (query.get("date") or [""])[0].strip()
        try:
            days = int(raw_days) if raw_days else inbound_overview.DEFAULT_DAYS
        except ValueError:
            raise ApiError(400, "days 必须是整数")
        try:
            payload = inbound_overview.overview(
                self.conn, self.user, days=days, anchor_date=raw_date or None
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        self.json_out(payload)

    # ---------------------------------------------------- 预警阈值（每仓草稿/确认）
    def _inbound_alert_warehouse(self, body):
        if not isinstance(body, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        code = str(body.get("warehouse_code") or "").strip()
        if not code:
            raise ApiError(400, "请选择仓库")
        warehouse = warehouses.get_warehouse(self.conn, code)
        if not warehouse or not int(warehouse.get("enabled") or 0):
            raise ApiError(400, "仓库不存在或已停用")
        if self.conn is not None and not warehouses.is_hq_user(self.conn, self.user["id"]):
            visible = set(warehouses.effective_warehouse_codes(self.conn, self.user))
            if code not in visible:
                raise ApiError(403, "无权配置其他仓库的预警阈值")
        return code, warehouse

    def api_inbound_alert_config(self, _match, _query):
        self.require("action.users.manage")
        try:
            sconn = snapshots.connect(readonly=False)
        except sqlite3.Error:
            raise ApiError(503, "预警阈值配置存储暂不可用")
        try:
            codes = None
            if self.conn is not None and self.user:
                try:
                    codes = warehouses.effective_warehouse_codes(self.conn, self.user)
                except Exception:  # noqa: BLE001 - 极简测试/无仓库表时回退全部
                    codes = None
            payload = inbound_alert_config.list_alert_settings(self.conn, sconn, codes=codes)
        finally:
            sconn.close()
        self.json_out(payload)

    def api_inbound_alert_config_save(self, _match, _query):
        self.require("action.users.manage")
        body = self.read_json()
        code, warehouse = self._inbound_alert_warehouse(body)
        items = body.get("items")
        try:
            sconn = snapshots.connect(readonly=False)
        except sqlite3.Error:
            raise ApiError(503, "预警阈值配置存储暂不可用")
        try:
            try:
                saved = inbound_alert_config.save_draft(sconn, code, items)
            except inbound_alert_config.AlertConfigError as exc:
                raise ApiError(400, str(exc))
            except sqlite3.Error:
                raise ApiError(503, "预警阈值草稿保存失败，请稍后重试")
        finally:
            sconn.close()
        detail = json.dumps(
            {"warehouse_code": code, "items": saved["items"]},
            ensure_ascii=False, separators=(",", ":"),
        )
        db.audit(
            self.conn, self.user, self.client_ip(), "inbound.alert_config.save",
            "入库预警阈值 · %s" % (warehouse.get("name") or code), detail,
        )
        db.bump_version(self.conn)
        inbound_board.clear_board_cache()
        self.json_out({"ok": True, "warehouse_code": code, "saved_at": saved["updated_at"]})

    def api_inbound_alert_config_confirm(self, _match, _query):
        self.require("action.users.manage")
        body = self.read_json()
        code, warehouse = self._inbound_alert_warehouse(body)
        try:
            sconn = snapshots.connect(readonly=False)
        except sqlite3.Error:
            raise ApiError(503, "预警阈值配置存储暂不可用")
        try:
            try:
                result = inbound_alert_config.confirm(sconn, code, self.user)
            except inbound_alert_config.AlertConfigError as exc:
                raise ApiError(400, str(exc))
            except sqlite3.Error:
                raise ApiError(503, "预警阈值确认失败，请稍后重试")
        finally:
            sconn.close()
        detail = json.dumps(
            {
                "warehouse_code": code,
                "revision": result["revision"],
                "confirmed_by": result["confirmed_by"],
                "items": result["items"],
            },
            ensure_ascii=False, separators=(",", ":"),
        )
        db.audit(
            self.conn, self.user, self.client_ip(), "inbound.alert_config.confirm",
            "入库预警阈值 · %s" % (warehouse.get("name") or code), detail,
        )
        db.bump_version(self.conn)
        # 本服务进程内的旧汇总缓存（含在途后台刷新）立即失效，下次请求按新确认值重算。
        inbound_flow.clear_flow_cache()
        inbound_board.clear_board_cache()
        self.json_out({
            "ok": True, "warehouse_code": code, "revision": result["revision"],
            "confirmed_at": result["confirmed_at"],
            "confirmed_by_name": result["confirmed_by_name"],
        })


    # ---------------------------------------------------- 图稿版（v11）版块 & 人工预计到货
    def api_inbound_board(self, _match, query):
        self.require("page.inbound")
        raw_date = (query.get("date") or [""])[0].strip()
        try:
            anchor = inbound_overview._check_date(raw_date) if raw_date else db.today_str()
        except ValueError as exc:
            raise ApiError(400, str(exc))
        codes = warehouses.effective_warehouse_codes(self.conn, self.user)
        board = inbound_board.get_board(self.conn, codes, anchor)
        board["as_of"] = db.now_str()
        # self.user 可能是 sqlite3.Row（未带仓库切换头）或 dict（带 selected_warehouse）
        try:
            selected = str((self.user["selected_warehouse"] if self.user is not None else "") or "")
        except (IndexError, KeyError, TypeError):
            selected = ""
        board["scope"] = {
            "warehouse_codes": list(codes),
            "selected_warehouse": selected,
        }
        self.json_out(board)

    def api_inbound_load_eta(self, _match, _query):
        self.require("page.inbound")
        body = self.read_json()
        if not isinstance(body, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        code = str(body.get("warehouse_code") or "").strip()
        load_id = str(body.get("load_id") or "").strip()
        eta_date = str(body.get("eta_date") or "").strip()
        eta_half = str(body.get("eta_half") or "").strip()
        if not code or not load_id:
            raise ApiError(400, "缺少仓库或装载号")
        if len(load_id) > 64 or len(code) > 32:
            raise ApiError(400, "装载号或仓库不合法")
        if eta_date:
            try:
                parsed = inbound_overview._check_date(eta_date)
            except ValueError:
                raise ApiError(400, "预计到货日期格式应为 YYYY-MM-DD")
            if eta_half not in ("上午", "下午"):
                raise ApiError(400, "请选择上午或下午")
        else:
            parsed, eta_half = "", ""
        if code not in warehouses.effective_warehouse_codes(self.conn, self.user):
            raise ApiError(403, "无权修改该仓库的预计到货时间")
        if parsed and not inbound_board.is_eta_load_visible(self.conn, code, load_id):
            raise ApiError(404, "该仓库当前入库看板上没有这个装载单")
        now = db.now_str()
        user = self.user
        try:
            username = str((user["username"] if user is not None else "") or "")
        except (IndexError, KeyError, TypeError):
            username = ""
        try:
            if parsed:
                self.conn.execute(
                    "INSERT INTO inbound_load_eta(warehouse_code, load_id, eta_date, eta_half, updated_by, updated_at) "
                    "VALUES (?,?,?,?,?,?) ON CONFLICT(warehouse_code, load_id) DO UPDATE SET "
                    "eta_date=excluded.eta_date, eta_half=excluded.eta_half, "
                    "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    (code, load_id, parsed, eta_half, username, now),
                )
                self.conn.commit()
            else:
                cursor = self.conn.execute(
                    "DELETE FROM inbound_load_eta WHERE warehouse_code=? AND load_id=?", (code, load_id))
                deleted = cursor.rowcount
                self.conn.commit()
                if not deleted:
                    # 原本不存在：幂等成功，不写审计、不推进版本、无需清缓存。
                    self.json_out({"ok": True, "warehouse_code": code, "load_id": load_id,
                                   "eta_date": "", "eta_half": ""})
                    return
        except sqlite3.Error:
            raise ApiError(503, "预计到货时间保存失败，请稍后重试")
        inbound_board.clear_board_cache()
        detail = json.dumps(
            {"warehouse_code": code, "load_id": load_id, "eta_date": parsed, "eta_half": eta_half},
            ensure_ascii=False, separators=(",", ":"),
        )
        db.audit(self.conn, user, self.client_ip(), "inbound.load_eta.set",
                 "入库预计到货时间 · %s" % load_id, detail)
        db.bump_version(self.conn)
        self.json_out({"ok": True, "warehouse_code": code, "load_id": load_id,
                       "eta_date": parsed, "eta_half": eta_half})

    def api_inbound_pending_rows(self, _match, query):
        self.require("page.inbound")
        raw_date = (query.get("date") or [""])[0].strip()
        raw_recv_date = (query.get("recv_date") or [""])[0].strip()
        raw_zone = (query.get("zone") or [""])[0].strip()
        raw_limit = (query.get("limit") or ["50"])[0].strip()
        raw_offset = (query.get("offset") or ["0"])[0].strip()
        try:
            limit = int(raw_limit) if raw_limit else 50
            offset = int(raw_offset) if raw_offset else 0
        except ValueError:
            raise ApiError(400, "limit/offset 必须是整数")
        try:
            payload = inbound_overview.pending_rows(
                self.conn, self.user, zone=raw_zone or None,
                recv_date=raw_recv_date or None, limit=limit, offset=offset,
                anchor_date=raw_date or None,
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        self.json_out(payload)
