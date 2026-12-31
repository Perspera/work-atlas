# -*- coding: utf-8 -*-
"""登记类数据：波次、订单组台账、经销商映射"""

from backend.archives import archive
import csv
from backend.core import db
from backend.core import warehouses as wh
from backend.collect import ingest
import io
import json
import math
import os
import re
from backend.domain import rules
import tempfile
import threading
import urllib.parse

from api.runtime import CONFIG, HUB, ApiError, log_line

#: 订单组手工覆盖字段的合法范围（防止误输入把台账/看板做成天文数字）
MAX_OVERRIDE_LINES = 1000000
MAX_OVERRIDE_AMOUNT = 1e12

#: 备件主数据导入是长任务（60MB / 约 28 万行 / 解析 2 分钟），走后台线程 + 轮询状态。
PART_IMPORT_STATE = {
    "state": "idle",          # idle | running | done | error
    "imported": 0,
    "skipped": 0,
    "total_skus": 0,
    "error": None,
    "source": None,
    "started_at": None,
    "finished_at": None,
    "user_id": None,
}
PART_IMPORT_LOCK = threading.Lock()


def _part_import_progress(payload):
    PART_IMPORT_STATE["imported"] = int(payload.get("imported") or 0)
    PART_IMPORT_STATE["skipped"] = int(payload.get("skipped") or 0)


def _part_import_worker(path, source, user_id, username, ip, remove_after=False):
    """后台导入备件主数据：独立连接，结束后 bump 版本 + 广播。"""
    conn = None
    try:
        # 长任务：单独放宽等待写锁时间；撞锁时 import_part_master 内部还会退避重试。
        conn = db.connect(timeout=60)
        result = ingest.import_part_master(conn, path, progress=_part_import_progress)
        db.bump_version(conn)
        db.audit(
            conn, {"id": user_id, "username": username}, ip, "part.import", source,
            "导入 %d 行 / 跳过 %d / 库内 %d 个 SKU"
            % (result["imported"], result["skipped"], result["total_skus"]),
        )
        # 28 万行写入会产生大量 WAL，导入结束顺手合并一次，避免 -wal 只增不减。
        db.wal_checkpoint(conn, "PASSIVE")
        HUB.broadcast(db.get_version(conn))
        PART_IMPORT_STATE.update({
            "state": "done",
            "imported": result["imported"],
            "skipped": result["skipped"],
            "total_skus": result["total_skus"],
            "finished_at": db.now_str(),
        })
    except Exception as exc:  # noqa: BLE001
        error = str(exc)
        if isinstance(exc, db.DatabaseBusy):
            error = "数据库正忙（其他任务正在写入），自动重试后仍未成功，请稍后重试"
        log_line("备件主数据导入失败：%s" % exc)
        PART_IMPORT_STATE.update({
            "state": "error",
            "error": error,
            "finished_at": db.now_str(),
        })
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if remove_after:
            try:
                os.remove(path)
            except OSError:
                pass


def _filter_values(raw):
    return rules.filter_values(raw)


def _override_int(body, existing, key, label, minimum=0, maximum=MAX_OVERRIDE_LINES):
    """读取整数型覆盖值：缺省沿用旧值，空值=清除覆盖，非法输入直接 400。"""
    if key not in body:
        return int(existing[key]) if existing and existing[key] is not None else None
    value = body.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ApiError(400, "%s 必须是整数" % label)
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        raise ApiError(400, "%s 必须是整数" % label)
    if not math.isfinite(number) or not number.is_integer():
        raise ApiError(400, "%s 必须是整数" % label)
    number = int(number)
    if number < minimum or number > maximum:
        raise ApiError(400, "%s 超出允许范围（%d ~ %d）" % (label, minimum, maximum))
    return number


def _override_amount(body, existing, key="amount_override", label="金额"):
    """读取金额型覆盖值：缺省沿用旧值，空值=清除覆盖，非法输入直接 400。"""
    if key not in body:
        return float(existing[key]) if existing and existing[key] is not None else None
    value = body.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ApiError(400, "%s 必须是数字" % label)
    try:
        number = float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        raise ApiError(400, "%s 必须是数字" % label)
    if not math.isfinite(number) or abs(number) > MAX_OVERRIDE_AMOUNT:
        raise ApiError(400, "%s 超出允许范围" % label)
    return round(number, 2)


def _clean_text(value):
    """文本型字段归一化：去首尾空白，空串统一落 NULL（空串不等于“未填”）。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _resolve_target_warehouse(conn, user, requested=None, wave_no=None, group_no=None, date=None):
    """解析本次写操作的目标仓库：显式参数 > 已选仓库 > 单仓账号 > 数据归属唯一仓。"""
    allowed = wh.effective_warehouse_codes(conn, user)
    if not allowed:
        raise ApiError(403, "当前账号未绑定可见仓库")
    req = str(requested or "").strip()
    if req:
        if req not in allowed:
            raise ApiError(403, "无权操作所选仓库：%s" % req)
        return req
    selected = str((user.get("selected_warehouse") if isinstance(user, dict) else "") or "").strip()
    if selected:
        if selected in allowed:
            return selected
        raise ApiError(403, "无权操作所选仓库：%s" % selected)
    codes = []
    try:
        if wave_no:
            rows = conn.execute(
                "SELECT DISTINCT warehouse_code FROM ship_lines WHERE wave_no=? "
                "AND warehouse_code IS NOT NULL AND warehouse_code<>''",
                (str(wave_no),),
            ).fetchall()
            codes = sorted({r["warehouse_code"] for r in rows if r["warehouse_code"] in allowed})
        elif group_no:
            rows = conn.execute(
                "SELECT DISTINCT warehouse_code FROM ship_lines WHERE "
                "COALESCE(NULLIF(group_no, ''), 'NOGROUP-' || wms_no)=? "
                "AND warehouse_code IS NOT NULL AND warehouse_code<>''",
                (str(group_no),),
            ).fetchall()
            codes = sorted({r["warehouse_code"] for r in rows if r["warehouse_code"] in allowed})
            if not codes and date:
                rows = conn.execute(
                    "SELECT DISTINCT warehouse_code FROM order_overrides "
                    "WHERE biz_date=? AND group_no=?",
                    (date, str(group_no)),
                ).fetchall()
                codes = sorted({r["warehouse_code"] for r in rows if r["warehouse_code"] in allowed})
    except Exception:  # noqa: BLE001 - 极简测试库没有这些表时走单仓/选择兜底
        codes = []
    if len(codes) == 1:
        return codes[0]
    if len(codes) > 1:
        raise ApiError(400, "该数据在多个仓库存在，请先选择目标仓库")
    if len(allowed) == 1:
        return allowed[0]
    raise ApiError(400, "请先选择目标仓库")


class DataMixin:

    def api_waves_list(self, _match, query):
        self.require("page.waves")
        date = self.biz_date(query)
        rows = self.conn.execute(
            "SELECT * FROM wave_registry WHERE biz_date=? AND deleted_at IS NULL ORDER BY wave_no",
            (date,),
        ).fetchall()
        data = rules.progress(self.conn, date, self.user["id"], self.with_amount(), CONFIG.get("cutoff_time", "16:00"))
        by_wave = {w["wave_no"]: w for w in data["waves"]}
        result = []
        for r in rows:
            info = by_wave.get(r["wave_no"], {})
            result.append(
                {
                    "id": r["id"],
                    "wave_no": r["wave_no"],
                    "warehouse_code": r["warehouse_code"],
                    "note": r["note"],
                    "carrier_override": r["carrier_override"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "groups": info.get("groups", 0),
                    "lines": info.get("lines", 0),
                    "amount": info.get("amount") if self.with_amount() else None,
                    "picked": info.get("picked", 0),
                    "checked": info.get("checked", 0),
                    "out": info.get("out", 0),
                    "rate": info.get("rate", 0.0),
                    "done": info.get("done", False),
                    "pending": info.get("pending", False) or (
                        not info and not rules.wave_has_data(self.conn, r["wave_no"], r["warehouse_code"])
                    ),
                    "excluded_all": info.get("excluded_all", False),
                    "tms_status": info.get("tms_status"),
                    "tms_carrier": info.get("tms_carrier"),
                }
            )
        self.json_out({"biz_date": date, "rows": result})

    def api_waves_candidates(self, _match, query):
        self.require("page.waves")
        date = self.biz_date(query)
        rows = rules.wave_candidates(self.conn)
        result = []
        for r in rows:
            result.append(
                {
                    "wave_no": r["wave_no"],
                    "warehouse_code": r.get("warehouse_code") or "",
                    "lines": r["lines"],
                    "groups": r["groups"],
                    "amount": round((r["amount"] or 0) / 10000.0, 2) if self.with_amount() else None,
                    "wave_time": r["wave_time"],
                    "order_date": r["order_date"],
                    "status": r["status"],
                    "note": r.get("note") or "",
                }
            )
        self.json_out({"biz_date": date, "rows": result})

    def api_waves_create(self, _match, _query):
        self.require("action.waves.create")
        body = self.read_json()
        date = body.get("date") or db.today_str()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(date)):
            raise ApiError(400, "日期格式应为 YYYY-MM-DD")
        raw = body.get("waves") or []
        if isinstance(raw, str):
            raw = re.split(r"[\s,，;；]+", raw)
        waves = [str(w).strip() for w in raw if str(w).strip()]
        if not waves:
            raise ApiError(400, "请提供波次号")
        # 登记时可以把候选表里已保存的备注一起带进来；显式传 notes 时以请求为准。
        notes = body.get("notes") if isinstance(body.get("notes"), dict) else {}
        requested_wh = body.get("warehouse_code")
        added, skipped, pending = [], [], []
        for wave in waves:
            if len(wave) > 40 or not re.match(r"^[A-Za-z0-9_.\-]+$", wave):
                skipped.append({"wave_no": wave, "reason": "波次号格式不正确"})
                continue
            try:
                target_wh = _resolve_target_warehouse(
                    self.conn, self.user, requested=requested_wh, wave_no=wave
                )
            except ApiError as exc:
                skipped.append({"wave_no": wave, "reason": exc.message})
                continue
            existing = self.conn.execute(
                "SELECT id, deleted_at, note FROM wave_registry "
                "WHERE biz_date=? AND warehouse_code=? AND wave_no=?",
                (date, target_wh, wave),
            ).fetchone()
            if existing and not existing["deleted_at"]:
                skipped.append({"wave_no": wave, "reason": "该波次已登记"})
                continue
            if wave in notes:
                note = _clean_text(notes.get(wave))
            else:
                cand = self.conn.execute(
                    "SELECT note FROM wave_candidate_notes WHERE warehouse_code=? AND wave_no=?",
                    (target_wh, wave),
                ).fetchone()
                note = cand["note"] if cand is not None else None
                if note is None and existing:
                    note = existing["note"]
            if existing:
                self.conn.execute(
                    "UPDATE wave_registry SET deleted_at=NULL, note=?, updated_by=?, updated_at=? "
                    "WHERE id=? AND warehouse_code=?",
                    (note, self.user["id"], db.now_str(), existing["id"], target_wh),
                )
            else:
                self.conn.execute(
                    "INSERT INTO wave_registry(biz_date, warehouse_code, wave_no, note, "
                    "created_by, created_at, updated_by, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (date, target_wh, wave, note, self.user["id"], db.now_str(),
                     self.user["id"], db.now_str()),
                )
            self.conn.execute(
                "DELETE FROM wave_candidate_notes WHERE warehouse_code=? AND wave_no=?",
                (target_wh, wave),
            )
            added.append(wave)
            if not rules.wave_has_data(self.conn, wave, target_wh):
                pending.append(wave)
        self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('data_version','1')")
        db.bump_version(self.conn)
        rules.schedule_rebuild_snapshots([date])
        archived = archive.auto_archive(self.conn, self.user)
        db.audit(
            self.conn, self.user, self.client_ip(), "waves.create", date,
            json.dumps({"added": added, "skipped": skipped, "pending": pending}, ensure_ascii=False),
        )
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "added": added, "skipped": skipped, "pending": pending, "archived": archived})

    def api_waves_update(self, match, _query):
        self.require("action.waves.update")
        wave_id = int(match.group(1))
        row = self.conn.execute("SELECT * FROM wave_registry WHERE id=?", (wave_id,)).fetchone()
        if not row:
            raise ApiError(404, "波次登记不存在")
        if not wh.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权修改该仓库的波次登记")
        body = self.read_json()
        note = _clean_text(body.get("note", row["note"]))
        # 前端编辑弹窗恒提交字符串，留空时应落 NULL 才能回落经销商映射，不能存空串
        carrier = _clean_text(body.get("carrier_override", row["carrier_override"]))
        if body.get("expected_updated_at") and row["updated_at"] != body["expected_updated_at"]:
            raise ApiError(409, "该波次刚被别人修改，请刷新后再试")
        self.conn.execute(
            "UPDATE wave_registry SET note=?, carrier_override=?, updated_by=?, updated_at=? "
            "WHERE id=? AND warehouse_code=?",
            (note, carrier, self.user["id"], db.now_str(), wave_id, row["warehouse_code"]),
        )
        db.bump_version(self.conn)
        rules.schedule_rebuild_snapshots([row["biz_date"]])
        db.audit(
            self.conn, self.user, self.client_ip(), "waves.update", row["wave_no"],
            json.dumps({"note": note, "carrier_override": carrier}, ensure_ascii=False),
        )
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_wave_candidate_note(self, match, _query):
        self.require("action.waves.create")
        wave_no = urllib.parse.unquote(match.group(1)).strip()
        if len(wave_no) > 40 or not re.match(r"^[A-Za-z0-9_.\-]+$", wave_no):
            raise ApiError(400, "波次号格式不正确")
        body = self.read_json()
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=body.get("warehouse_code"), wave_no=wave_no
        )
        note = _clean_text(body.get("note"))
        if note is None:
            self.conn.execute(
                "DELETE FROM wave_candidate_notes WHERE warehouse_code=? AND wave_no=?",
                (target_wh, wave_no),
            )
        else:
            self.conn.execute(
                "INSERT INTO wave_candidate_notes(warehouse_code, wave_no, note, updated_by, updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(warehouse_code, wave_no) DO UPDATE SET "
                "note=excluded.note, updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                (target_wh, wave_no, note, self.user["id"], db.now_str()),
            )
        db.audit(
            self.conn, self.user, self.client_ip(), "waves.candidate_note", wave_no,
            json.dumps({"warehouse_code": target_wh, "note": note}, ensure_ascii=False),
        )
        self.json_out({"ok": True, "note": note})

    def api_waves_delete(self, match, _query):
        self.require("action.waves.delete")
        wave_id = int(match.group(1))
        row = self.conn.execute("SELECT * FROM wave_registry WHERE id=?", (wave_id,)).fetchone()
        if not row:
            raise ApiError(404, "波次登记不存在")
        if not wh.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权删除该仓库的波次登记")
        self.conn.execute(
            "UPDATE wave_registry SET deleted_at=?, updated_by=?, updated_at=? "
            "WHERE id=? AND warehouse_code=?",
            (db.now_str(), self.user["id"], db.now_str(), wave_id, row["warehouse_code"]),
        )
        db.bump_version(self.conn)
        rules.schedule_rebuild_snapshots([row["biz_date"]])
        db.audit(self.conn, self.user, self.client_ip(), "waves.delete", row["wave_no"], row["biz_date"])
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_wave_orders(self, match, _query):
        self.require("page.waves")
        wave_id = int(match.group(1))
        row = self.conn.execute("SELECT * FROM wave_registry WHERE id=?", (wave_id,)).fetchone()
        if not row:
            raise ApiError(404, "波次登记不存在")
        if not wh.user_can_access_warehouse(self.conn, self.user, row["warehouse_code"]):
            raise ApiError(403, "无权查看该仓库的波次登记")
        data = rules.order_groups(
            self.conn, row["biz_date"], self.user["id"], self.with_amount(),
            mode="live", wave=row["wave_no"], included="all", sort="reg", page=1, size=1000,
            warehouse_code=row["warehouse_code"],
        )
        self.json_out(
            {
                "wave_no": row["wave_no"],
                "pending": not rules.wave_has_data(self.conn, row["wave_no"], row["warehouse_code"]),
                "total": data["total"],
                "summary": data["summary"],
                "rows": data["rows"],
            }
        )

    def api_order_groups(self, _match, query):
        self.require("page.orders")
        date = self.biz_date(query)
        mode = (query.get("mode") or ["live"])[0]
        data = rules.order_groups(
            self.conn, date, self.user["id"], self.with_amount(),
            mode="archive" if mode == "archive" else "live",
            wave=(query.get("wave") or [""])[0],
            route=_filter_values(query.get("route")),
            region=_filter_values(query.get("region")),
            q=(query.get("q") or [""])[0],
            included=(query.get("included") or ["all"])[0],
            sort=(query.get("sort") or ["reg"])[0],
            page=(query.get("page") or ["1"])[0],
            size=(query.get("size") or ["100"])[0],
        )
        zmap = rules.zone_name_map(self.conn)
        for row in data.get("rows") or []:
            row["zone"] = rules.zone_display(row.get("zone"), zmap)
        self.json_out(data)

    def api_order_group_filters(self, _match, query):
        self.require("page.orders")
        date = self.biz_date(query)
        mode = (query.get("mode") or ["live"])[0]
        self.json_out(
            rules.order_filter_options(
                self.conn, date, self.user["id"],
                mode="archive" if mode == "archive" else "live",
            )
        )

    def api_order_group_save(self, match, query):
        self.require("action.orders.override")
        group_no = urllib.parse.unquote(match.group(1))
        date = self.biz_date(query)
        body = self.read_json()
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=body.get("warehouse_code"),
            group_no=group_no, date=date,
        )
        existing = self.conn.execute(
            "SELECT * FROM order_overrides WHERE biz_date=? AND warehouse_code=? AND group_no=?",
            (date, target_wh, group_no),
        ).fetchone()
        if body.get("expected_updated_at") and existing and existing["updated_at"] != body["expected_updated_at"]:
            raise ApiError(409, "该订单组刚被别人修改，请刷新后再试")

        def pick(key, column):
            if key in body:
                value = body.get(key)
                return (str(value).strip() or None) if value is not None else None
            return existing[column] if existing else None

        route = pick("route_override", "route_override")
        region = pick("region_override", "region_override")
        assignee = pick("assign_override", "assign_override")
        note = pick("note", "note")
        dealer = pick("dealer_override", "dealer_override")
        if dealer is not None:
            if len(dealer) > 120:
                raise ApiError(400, "经销商名称最长 120 个字符")
            if any(ch in dealer for ch in "\r\n\t"):
                raise ApiError(400, "经销商名称不能包含换行或制表符")
        lines = _override_int(body, existing, "lines_override", "行数")
        if "amount_override" in body and not self.with_amount():
            raw_amount = body.get("amount_override")
            if raw_amount not in (None, "") and str(raw_amount).strip():
                raise ApiError(403, "没有金额字段权限，不能修改金额")
            amount = None
        else:
            amount = _override_amount(body, existing)
        if "include" in body:
            include = 1 if body.get("include") else 0
        elif existing:
            include = int(existing["include_flag"])
        else:
            include = 1
        self.conn.execute(
            "INSERT INTO order_overrides(biz_date, warehouse_code, group_no, route_override, "
            "region_override, assign_override, dealer_override, lines_override, amount_override, "
            "note, include_flag, updated_by, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(biz_date, warehouse_code, group_no) DO UPDATE SET "
            "route_override=excluded.route_override, "
            "region_override=excluded.region_override, assign_override=excluded.assign_override, "
            "dealer_override=excluded.dealer_override, lines_override=excluded.lines_override, "
            "amount_override=excluded.amount_override, "
            "note=excluded.note, include_flag=excluded.include_flag, updated_by=excluded.updated_by, "
            "updated_at=excluded.updated_at",
            (date, target_wh, group_no, route, region, assignee, dealer, lines, amount, note,
             include, self.user["id"], db.now_str()),
        )
        db.bump_version(self.conn)
        rules.schedule_rebuild_snapshots([date])
        db.audit(
            self.conn, self.user, self.client_ip(), "order.override", "%s/%s" % (date, group_no),
            json.dumps(
                {"warehouse_code": target_wh, "route": route, "region": region,
                 "assignee": assignee, "dealer": dealer,
                 "lines": lines, "amount": amount, "note": note, "include": include},
                ensure_ascii=False,
            ),
        )
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_order_group_reset(self, match, query):
        self.require("action.orders.override")
        group_no = urllib.parse.unquote(match.group(1))
        date = self.biz_date(query)
        body = self.read_json() if self.headers.get("Content-Length") not in (None, "", "0") else {}
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code"),
            group_no=group_no, date=date,
        )
        self.conn.execute(
            "DELETE FROM order_overrides WHERE biz_date=? AND warehouse_code=? AND group_no=?",
            (date, target_wh, group_no),
        )
        db.bump_version(self.conn)
        rules.schedule_rebuild_snapshots([date])
        db.audit(
            self.conn, self.user, self.client_ip(), "order.reset",
            "%s/%s" % (date, group_no), "warehouse=%s" % target_wh,
        )
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True})

    def api_dealers(self, _match, query):
        self.require("page.sources", "action.dealers.manage")
        q = (query.get("q") or [""])[0].strip()
        page = max(1, int((query.get("page") or ["1"])[0] or 1))
        size = min(200, max(10, int((query.get("size") or ["50"])[0] or 50)))
        where, params = "", []
        if q:
            where = "WHERE full_name LIKE ? OR short_name LIKE ? OR region LIKE ? OR route LIKE ?"
            like = "%" + q + "%"
            params = [like] * 4
        total = self.conn.execute("SELECT COUNT(*) AS c FROM dealer_map " + where, params).fetchone()["c"]
        rows = self.conn.execute(
            "SELECT * FROM dealer_map " + where + " ORDER BY full_name LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
        self.json_out(
            {
                "total": total,
                "page": page,
                "size": size,
                "rows": [dict(r) for r in rows],
            }
        )

    def api_dealer_save(self, _match, _query):
        self.require("action.dealers.manage")
        body = self.read_json()
        full = (body.get("full_name") or "").strip()
        if not full:
            raise ApiError(400, "缺少经销商全称")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        self.conn.execute(
            "INSERT INTO dealer_map(warehouse_code, full_name, short_name, region, route, updated_at) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(warehouse_code, full_name) DO UPDATE SET short_name=excluded.short_name, "
            "region=excluded.region, route=excluded.route, updated_at=excluded.updated_at",
            (
                target_wh,
                full,
                (body.get("short_name") or full).strip(),
                (body.get("region") or "").strip() or None,
                (body.get("route") or "").strip() or None,
                db.now_str(),
            ),
        )
        db.refresh_dealer_lookup(self.conn)
        db.bump_version(self.conn)
        db.audit(self.conn, self.user, self.client_ip(), "dealer.save", full,
                 json.dumps({"warehouse_code": target_wh, **body}, ensure_ascii=False))
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "warehouse_code": target_wh})

    def api_dealer_routes_replace(self, _match, _query):
        """把某个线路整体替换成新线路（按 route 精确匹配，只动 route 字段）。"""
        self.require("action.dealers.manage")
        body = self.read_json()
        old = (body.get("from") or "").strip()
        new = (body.get("to") or "").strip()
        if not old:
            raise ApiError(400, "缺少要替换的原线路")
        if not new:
            raise ApiError(400, "缺少替换后的新线路")
        if old == new:
            raise ApiError(400, "原线路与新线路相同")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        cur = self.conn.execute(
            "UPDATE dealer_map SET route=?, updated_at=? WHERE route=? AND warehouse_code=?",
            (new, db.now_str(), old, target_wh),
        )
        updated = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        db.audit(
            self.conn, self.user, self.client_ip(), "dealer.route.replace", "",
            json.dumps({"warehouse_code": target_wh, "from": old, "to": new, "updated": updated},
                       ensure_ascii=False),
        )
        if updated:
            db.refresh_dealer_lookup(self.conn)
            db.bump_version(self.conn)
            HUB.broadcast(db.get_version(self.conn))
        self.json_out({"ok": True, "from": old, "to": new, "updated": updated})

    def api_dealers_import(self, _match, _query):
        self.require("action.dealers.manage")
        raw = self.read_body()
        if not raw:
            raise ApiError(400, "没有内容")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(_query.get("warehouse_code") or [""])[0]
        )
        if raw[:4] == b"PK\x03\x04":
            tmp = tempfile.NamedTemporaryFile(prefix="dealers_", suffix=".xlsx", delete=False)
            try:
                tmp.write(raw)
                tmp.close()
                result = ingest.import_dealer_workbook(self.conn, tmp.name, warehouse_code=target_wh)
            except Exception as exc:  # noqa: BLE001
                raise ApiError(400, "Excel 导入失败：%s" % exc)
            finally:
                try:
                    os.remove(tmp.name)
                except OSError:
                    pass
            db.audit(self.conn, self.user, self.client_ip(), "dealers.import", "",
                     "仓库 %s / 普通 %d / 动力电池 %d" % (target_wh, result["base"], result["battery"]))
            HUB.broadcast(db.get_version(self.conn))
            self.json_out({
                "ok": True, "count": result["total"], "created": result["base"],
                "updated": result["battery"], "battery": result["battery"],
                "base": result["base"], "skipped": 0, "samples": [],
            })
            return
        text = raw.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
        if not rows:
            raise ApiError(400, "CSV 为空")
        header = [c.strip() for c in rows[0]]
        idx = {}
        for i, name in enumerate(header):
            if name in ("全称", "经销商全称"):
                idx["full"] = i
            elif name in ("简称", "经销商简称"):
                idx["short"] = i
            elif name == "区域":
                idx["region"] = i
            elif name in ("承运商", "线路", "承运商/线路", "承运商／线路", "承运商/路线"):
                idx["route"] = i
        if "full" not in idx:
            raise ApiError(400, "CSV 需要包含「全称」列")
        created = updated = skipped = 0
        skipped_names = []

        def pick(row, key):
            return row[idx[key]].strip() if key in idx and idx[key] < len(row) else ""

        for row in rows[1:]:
            if not row:
                skipped += 1
                continue
            full = pick(row, "full")
            if not full:
                skipped += 1
                if len(skipped_names) < 10:
                    skipped_names.append(row[:1])
                continue
            existing = self.conn.execute(
                "SELECT * FROM dealer_map WHERE warehouse_code=? AND full_name=?", (target_wh, full)
            ).fetchone()
            short, region, route = pick(row, "short"), pick(row, "region"), pick(row, "route")
            if existing:
                # 只覆盖非空字段，空值保持原值（避免批量导入把已有映射清空）
                new_short = short or existing["short_name"] or full
                new_region = region or existing["region"]
                new_route = route or existing["route"]
                if (new_short, new_region, new_route) != (
                    existing["short_name"], existing["region"], existing["route"]
                ):
                    self.conn.execute(
                        "UPDATE dealer_map SET short_name=?, region=?, route=?, updated_at=? "
                        "WHERE warehouse_code=? AND full_name=?",
                        (new_short, new_region, new_route, db.now_str(), target_wh, full),
                    )
                    updated += 1
                else:
                    skipped += 1
            else:
                self.conn.execute(
                    "INSERT INTO dealer_map(warehouse_code, full_name, short_name, region, route, updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (target_wh, full, short or full, region or None, route or None, db.now_str()),
                )
                created += 1
        count = created + updated
        db.refresh_dealer_lookup(self.conn)
        db.bump_version(self.conn)
        db.audit(
            self.conn, self.user, self.client_ip(), "dealers.import", "",
            "仓库 %s / 新增 %d / 更新 %d / 跳过 %d" % (target_wh, created, updated, skipped),
        )
        HUB.broadcast(db.get_version(self.conn))
        self.json_out({
            "ok": True, "count": count, "created": created, "updated": updated,
            "skipped": skipped, "samples": skipped_names,
        })

    def api_dealers_unmapped(self, _match, _query):
        self.require("page.sources", "action.dealers.manage")
        rows = self._unmapped_dealers()
        self.json_out({"count": len(rows), "rows": rows[:300]})
    def _unmapped_dealers(self):
        rows = self.conn.execute(
            "SELECT s.dealer_full AS full_name, COUNT(*) AS lines, COALESCE(SUM(s.amount),0) AS amount "
            "FROM ship_lines s "
            "WHERE s.dealer_full IS NOT NULL AND s.dealer_full <> '' "
            "AND NOT EXISTS (SELECT 1 FROM dealer_lookup d WHERE d.key = s.dealer_full "
            "AND d.warehouse_code = s.warehouse_code) "
            "GROUP BY s.dealer_full ORDER BY lines DESC"
        ).fetchall()
        result = []
        for r in rows:
            result.append(
                {
                    "full_name": r["full_name"],
                    "lines": r["lines"],
                    "amount": round((r["amount"] or 0) / 10000.0, 2) if self.with_amount() else None,
                }
            )
        return result

    # ------------------------------------------------------------ 备件主数据（调拨价）
    def api_parts(self, _match, _query):
        """备件主数据概况：SKU 数、有价数、单据命中率。"""
        self.require("page.sources")
        total = int(self.conn.execute("SELECT COUNT(*) AS n FROM part_master").fetchone()["n"] or 0)
        priced = int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM part_master WHERE price > 0"
            ).fetchone()["n"] or 0
        )
        zero = int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM part_master WHERE price <= 0"
            ).fetchone()["n"] or 0
        )
        updated = self.conn.execute(
            "SELECT MAX(updated_at) AS ts FROM part_master"
        ).fetchone()["ts"]
        report_parts = int(
            self.conn.execute(
                "SELECT COUNT(DISTINCT part_code) AS n FROM inbound_lines "
                "WHERE part_code IS NOT NULL AND TRIM(part_code) <> ''"
            ).fetchone()["n"] or 0
        )
        matched = int(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM ("
                "  SELECT DISTINCT TRIM(i.part_code) AS sku FROM inbound_lines i"
                "  WHERE i.part_code IS NOT NULL AND TRIM(i.part_code) <> ''"
                "    AND EXISTS (SELECT 1 FROM part_master p WHERE p.sku = TRIM(i.part_code))"
                ")"
            ).fetchone()["n"] or 0
        )
        unmatched_rows = self.conn.execute(
            "SELECT TRIM(i.part_code) AS sku, COUNT(*) AS lines FROM inbound_lines i "
            "WHERE i.part_code IS NOT NULL AND TRIM(i.part_code) <> '' "
            "AND NOT EXISTS (SELECT 1 FROM part_master p WHERE p.sku = TRIM(i.part_code)) "
            "GROUP BY sku ORDER BY lines DESC LIMIT 20"
        ).fetchall()
        self.json_out({
            "ok": True,
            "total_skus": total,
            "priced_skus": priced,
            "zero_price_skus": zero,
            "updated_at": updated,
            "report_parts": report_parts,
            "matched_parts": matched,
            "unmatched_parts": max(0, report_parts - matched),
            "unmatched_rows": [
                {"sku": r["sku"], "lines": r["lines"]} for r in unmatched_rows
            ],
            "import": dict(PART_IMPORT_STATE),
        })

    def api_parts_import(self, _match, _query):
        """导入备件主数据（调拨价）：只接受请求体上传的 xlsx 文件。

        解析耗时 1~2 分钟，放到后台线程，立刻返回 started；进度由 GET /api/parts 的 import 字段返回。
        历史「从数据源目录（Z 盘）自动找最新主数据」入口已下线，统一走页面上传文件。
        """
        self.require("action.parts.import")
        if not wh.is_hq_user(self.conn, self.user["id"]):
            raise ApiError(403, "仅总部管理员可导入备件主数据")
        raw = self.read_body(limit=256 * 1024 * 1024)
        if PART_IMPORT_STATE["state"] == "running":
            raise ApiError(409, "备件主数据正在导入，请稍候")
        if not raw:
            raise ApiError(400, "请选择要上传的备件主数据 xlsx 文件")
        if raw[:4] != b"PK\x03\x04":
            raise ApiError(400, "备件主数据需要 xlsx 文件（CSV 不支持，单价表通常是多 sheet）")
        tmp = tempfile.NamedTemporaryFile(prefix="parts_", suffix=".xlsx", delete=False)
        tmp.write(raw)
        tmp.close()
        path = tmp.name
        source = (self.headers.get("X-Filename") or "上传文件").strip()[:120]
        with PART_IMPORT_LOCK:
            if PART_IMPORT_STATE["state"] == "running":
                # 判重与置位原子化：两个请求同时到达时只会启动一个 worker。
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise ApiError(409, "备件主数据正在导入，请稍候")
            PART_IMPORT_STATE.update({
                "state": "running",
                "imported": 0,
                "skipped": 0,
                "error": None,
                "source": source,
                "started_at": db.now_str(),
                "finished_at": None,
                "user_id": self.user["id"],
            })
            worker = threading.Thread(
                target=_part_import_worker,
                args=(path, source, self.user["id"], self.user["username"], self.client_ip()),
                kwargs={"remove_after": True},
                daemon=True,
                name="part-import",
            )
            worker.start()
        self.json_out({"ok": True, "started": True, "source": source, "status": dict(PART_IMPORT_STATE)})
