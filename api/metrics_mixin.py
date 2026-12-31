# -*- coding: utf-8 -*-
"""指标监控：非新品拦截率 / 新品拦截率 / BO 订单七天满足率"""

import os
import sqlite3
import tempfile
import traceback
import urllib.parse
from datetime import date

from api.runtime import CONFIG, HUB, ApiError, log_line
from api.data_mixin import _resolve_target_warehouse
from backend.collect import pms_ingest
from backend.core import db, warehouses as wh
from backend.domain import metrics

# PMS 走「半自动」：登录要人工验证码、服务端导出又是现算（很慢），
# 所以系统只负责「扫描导出目录 → 入库 → 重算」，下载由人工在 PMS 里点。

# summary 是这一页最重的请求（几条视图聚合 + 8 类质量检查）。数据只在
# 采集/映射/新品清单变更时变化，用「数据日 + loaded_at + 业务日 + 最近错误」当键缓存，
# 翻页来回切不用重算；映射与新品清单由写入口显式清缓存。不要用全局库版本当键：
# DM 增量每 5 分钟 bump 一次 data_version，会把与 DM 无关的指标缓存全部误杀。
_SUMMARY_CACHE = {}  # type: dict
# 本地拦截分析：整页聚合与按维度汇总都是视图全扫，用同样的键缓存一份
_ESCAPE_CACHE = {}  # type: dict
_ESCAPE_AGG_CACHE = {}  # type: dict
_ESCAPE_AGG_MAX = 64
# 负责人映射的经销商全集：原来每次打开/搜索/切筛选都把 pms_line 最新导出日整表扫一遍，
# 这个弹窗又必须等其他接口跑完才打开，等待时间被放大。经销商全集只在采集或映射变更时
# 变化，缓存后打开弹窗、输入搜索、切换筛选都只是内存过滤。
_DEALER_CACHE = {}  # type: dict
_DEALER_EPOCH = [0]


def _invalidate_dealer_cache():
    _DEALER_EPOCH[0] += 1
    _DEALER_CACHE.clear()


def _clear_pms_caches():
    _SUMMARY_CACHE.clear()
    _ESCAPE_CACHE.clear()
    _ESCAPE_AGG_CACHE.clear()
    _invalidate_dealer_cache()


class MetricsMixin:

    def _metrics_scope(self):
        """解析当前请求的仓库可见范围与缓存槽位键：(warehouse_codes | None, scope_key)。"""
        user = getattr(self, "user", None)
        if self.conn is None or not user or user.get("id") is None:
            return None, "all"
        try:
            scope_key = wh.cache_scope_key(self.conn, user)
            if scope_key == "all":
                return None, "all"
            return wh.effective_warehouse_codes(self.conn, user), scope_key
        except sqlite3.OperationalError:
            # 极简离线测试库可能只建了 meta/pms_* 表而无 wh_warehouse/users，回退全局范围
            return None, "all"

    def _pms_loaded_at(self, wh_codes):
        if wh_codes and len(wh_codes) == 1:
            code = wh_codes[0]
            fallback = pms_ingest.meta(self.conn, "loaded_at") if code == pms_ingest.DEFAULT_WAREHOUSE else None
            return pms_ingest.meta(self.conn, "loaded_at:" + code) or fallback
        return pms_ingest.meta(self.conn, "loaded_at")

    def _resolve_upload_warehouse(self, query):
        """按上传账号归属解析目标仓库：分公司单仓自动绑定，总部/多仓必须显式选仓。"""
        user = getattr(self, "user", None) or {}
        req_wh = (query.get("warehouse_code") or [""])[0].strip()
        selected = str(user.get("selected_warehouse") or "").strip()
        uid = user.get("id")
        if uid is None:
            raise ApiError(401, "未登录，无法确定上传仓库归属")
        try:
            is_hq = wh.is_hq_user(self.conn, int(uid))
        except sqlite3.OperationalError:
            return req_wh or selected or pms_ingest.DEFAULT_WAREHOUSE
        if is_hq:
            target = req_wh or selected
            if not target:
                raise ApiError(400, "总部账号上传派单监控表前请先选择目标仓库（或传入 warehouse_code 参数）")
            if not wh.get_warehouse(self.conn, target):
                raise ApiError(400, "无效的目标仓库：%s" % target)
            return target
        base_user = {k: v for k, v in dict(user).items() if k != "selected_warehouse"}
        visible = wh.effective_warehouse_codes(self.conn, base_user)
        if not visible:
            raise ApiError(403, "当前账号未绑定任何仓库，无法上传派单监控表")
        if len(visible) == 1:
            target = visible[0]
            if req_wh and req_wh != target:
                raise ApiError(403, "无权向其他仓库（%s）上传派单监控表" % req_wh)
            return target
        target = req_wh or selected
        if not target:
            raise ApiError(400, "当前账号绑定多个仓库，请先选择目标仓库")
        if target not in visible:
            raise ApiError(403, "无权向未授权仓库（%s）上传派单监控表" % target)
        return target

    def _metrics_ensure(self):
        """首次打开页面时若库是空的，就地采集一次，避免空白页。"""
        try:
            row = self.conn.execute("SELECT COUNT(*) AS c FROM pms_line").fetchone()
        except Exception:  # noqa: BLE001  表还没建
            row = None
        if row and row["c"]:
            return
        try:
            report = metrics.scan(self.conn, CONFIG)
            if not report.get("skipped"):
                log_line(
                    "PMS 指标采集完成：%s 行（导出日 %s）"
                    % (report.get("lines"), report.get("export_date"))
                )
        except Exception:  # noqa: BLE001
            log_line("PMS 指标采集失败\n%s" % traceback.format_exc())

    def api_metrics_summary(self, _match, _query):
        self.require("page.metrics")
        wh_codes, scope_key = self._metrics_scope()
        if wh_codes is None:
            self._metrics_ensure()
        slot = "hit" if scope_key == "all" else scope_key
        day = metrics.data_date(self.conn, warehouse_codes=wh_codes)
        # loaded_at 由采集写入：后台线程重新采集（不 bump version）时也能让缓存失效。
        # summary 输出里的 is_today 依赖业务日（跨零点要换一份），latest_error 依赖扫描结果，
        # 都不是 pms_line 的数据日/loaded_at 能覆盖的，直接进键。
        key = (
            day,
            self._pms_loaded_at(wh_codes),
            pms_ingest.biz_today(CONFIG).isoformat(),
            pms_ingest.meta(self.conn, "last_error"),
        )
        cached = _SUMMARY_CACHE.get(slot)
        if cached and cached[0] == key:
            return self.json_out(cached[1])
        payload = metrics.summary(self.conn, CONFIG, warehouse_codes=wh_codes)
        # 每个仓库范围只保留最近一份，避免内存里堆历史版本
        _SUMMARY_CACHE[slot] = (key, payload)
        return self.json_out(payload)

    def api_metrics_lines(self, _match, query):
        self.require("page.metrics")
        wh_codes, _scope = self._metrics_scope()
        day = metrics.data_date(self.conn, warehouse_codes=wh_codes)
        if not day:
            return self.json_out({"total": 0, "rows": [], "page": 1, "pages": 1, "size": 50})
        start, end = metrics.month_bounds(day)
        only_miss = (query.get("miss") or ["0"])[0] in ("1", "true", "yes")
        return self.json_out(
            metrics.line_page(
                self.conn,
                start,
                end,
                owner=(query.get("owner") or [None])[0],
                brand=(query.get("brand") or [None])[0],
                only_miss=only_miss,
                page=(query.get("page") or ["1"])[0],
                size=(query.get("size") or ["50"])[0],
                warehouse_codes=wh_codes,
            )
        )

    def api_metrics_scan(self, _match, _query):
        self._wh_require_admin()
        try:
            report = metrics.scan(self.conn, CONFIG, force=True)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "采集失败：%s" % exc)
        if not report.get("skipped"):
            _clear_pms_caches()
            log_line(
                "PMS 指标重新采集：%s 行（导出日 %s，用时 %ss）"
                % (report.get("lines"), report.get("export_date"), report.get("seconds"))
            )
        return self.json_out(report)

    # ---------------------------------------------------------- 重新计算（半自动）
    _SEMI_AUTO_HINT = (
        "当天取数：把 PMS 导出的《派单监控表.xlsx》放进 Z 盘当天文件夹 %s\\<YYYY>年<M>月<M月D日>\\，"
        "或直接点右上「上传派单监控表」；再点「重新计算」即可入库重算。"
    )

    def _pms_meta(self):
        try:
            rows = self.conn.execute("SELECT k, v FROM pms_meta").fetchall()
        except Exception:  # noqa: BLE001  表还没建
            return {}
        return {r["k"]: r["v"] for r in rows or []}

    def api_metrics_download(self, _match, _query):
        """点「重新计算」：扫一遍 PMS 导出目录，有更新就入库并重算。

        半自动模式（PMS 登录要人工验证码，服务端导出又慢）：系统只负责
        「发现文件 → 入库 → 重算」，下载动作由人工在 PMS 里完成。
        """
        self._wh_require_admin()
        try:
            report = metrics.scan(self.conn, CONFIG, force=False)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "采集失败：%s" % exc)
        if not report.get("skipped"):
            _clear_pms_caches()
        after = self._pms_meta()

        picked = bool(report.get("lines")) and bool(report.get("changed"))
        path = str(after.get("source_file") or report.get("path") or "")
        root = str(CONFIG.get("pms_root") or "")
        hint = self._SEMI_AUTO_HINT % (root or "配置里的 pms_root")
        lines = report.get("lines") or after.get("line_count") or 0
        if report.get("skipped"):
            loaded = after.get("export_date") or ""
            tail = (
                ""
                if loaded == pms_ingest.biz_today(CONFIG).isoformat()
                else "；今天的数据还没到（最近导出 %s）" % (loaded or "-")
            )
            message = "没有发现新的导出文件，仍按库内 %s 行计算（%s）%s" % (
                after.get("line_count") or 0,
                path or "PMS 目录",
                tail,
            )
        elif picked:
            message = "已按新导出重算：%s 行（导出日 %s，文件 %s）" % (
                lines,
                report.get("export_date") or "",
                path,
            )
        else:
            message = "已重算：%s 行（导出日 %s）" % (lines, report.get("export_date") or "")
        log_line(
            "PMS 重新计算：%s 行（导出日 %s，%s）"
            % (lines, report.get("export_date"), "新文件" if picked else "无更新")
        )
        payload = dict(report)
        payload.update(
            {
                "downloaded": False,
                "semi_auto": True,
                "picked": picked,
                "message": message,
                "path": path,
                "pms_root": root,
                "hint": hint,
            }
        )
        return self.json_out(payload)

    # ---------------------------------------------------------- 页面直传

    def api_metrics_pms_upload(self, _match, query):
        """上传当天《派单监控表.xlsx》：按上传账号归属仓库分区入库并重算。"""
        self.require("action.metrics.pms_upload")
        target_wh = self._resolve_upload_warehouse(query)
        raw = self.read_body(limit=64 * 1024 * 1024)
        # 导出日默认取上传当天；补录昨天的表时必须能显式指定，否则会被标成今天
        day = (query.get("export_date") or [""])[0].strip() or None
        if day:
            try:
                parsed = date.fromisoformat(day)
            except ValueError:
                raise ApiError(400, "export_date 格式应为 YYYY-MM-DD")
            if parsed > pms_ingest.biz_today(CONFIG):
                raise ApiError(400, "export_date 不能晚于今天")
        try:
            path = pms_ingest.save_upload(CONFIG, raw, day=day, warehouse_code=target_wh)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        try:
            report = metrics.scan(
                self.conn,
                CONFIG,
                force=True,
                warehouse_code=target_wh,
                upload_path=path,
                export_date=day,
            )
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "上传已保存但入库失败：%s" % exc)
        _clear_pms_caches()
        lines = report.get("lines") or 0
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.pms.upload",
            target_wh,
            "warehouse=%s path=%s lines=%s" % (target_wh, path, lines),
        )
        HUB.broadcast(db.get_version(self.conn))
        log_line(
            "PMS 页面上传（%s）：%s 行（导出日 %s）"
            % (target_wh, lines, report.get("export_date"))
        )
        return self.json_out(
            {
                "ok": True,
                "warehouse_code": target_wh,
                "lines": lines,
                "export_date": report.get("export_date"),
                "source_file": pms_ingest.meta(self.conn, "source_file:" + target_wh)
                or pms_ingest.meta(self.conn, "source_file"),
                "changed": bool(report.get("changed")),
                "message": "已上传并重算（%s）：%s 行（导出日 %s）"
                % (target_wh, lines, report.get("export_date") or ""),
            }
        )

    def api_metrics_newpart_import(self, _match, _query):
        """上传新品明细 CSV/XLSX：整表替换清单并记清单月份。"""
        self.require("action.metrics.newpart_import")
        if not wh.is_hq_user(self.conn, self.user["id"]):
            raise ApiError(403, "仅总部管理员可导入新品清单")
        raw = self.read_body(limit=32 * 1024 * 1024)
        if not raw:
            raise ApiError(400, "没有内容")
        suffix = ".xlsx" if raw[:4] == b"PK\x03\x04" else ".csv"
        tmp = tempfile.NamedTemporaryFile(prefix="pms_newpart_", suffix=suffix, delete=False)
        try:
            tmp.write(raw)
            tmp.close()
            try:
                result = pms_ingest.import_newpart(self.conn, tmp.name)
            except ValueError as exc:
                raise ApiError(400, "新品清单导入失败：%s" % exc)
        finally:
            try:
                os.remove(tmp.name)
            except OSError:
                pass
        # 新品清单参与 v_pms_calc.is_new（summary / 本地拦截分析都依赖它），
        # 导入只改 pms_newpart / pms_meta（newpart_*），既不动 loaded_at 也不 bump version，
        # 所以写入成功后显式清掉相关缓存；经销商全集不依赖新品清单，不用清。
        metrics.ensure_view(self.conn)
        # 视图就绪后再清，避免清空与重建之间的并发请求把旧视图结果重新写回缓存。
        _SUMMARY_CACHE.clear()
        _ESCAPE_CACHE.clear()
        _ESCAPE_AGG_CACHE.clear()
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.newpart.import",
            "",
            "count=%s month=%s" % (result.get("count"), result.get("list_month")),
        )
        HUB.broadcast(db.get_version(self.conn))
        log_line(
            "新品清单导入：%s 条（清单月份 %s）" % (result.get("count"), result.get("list_month"))
        )
        self.json_out({"ok": True, **result})

    def api_metrics_newpart_template(self, _match, _query):
        """下载新品明细 CSV 模板（带示例行与当月）。"""
        self.require("page.metrics")
        month = pms_ingest.biz_today(CONFIG).strftime("%Y-%m")
        body = (
            "\ufeff备件编码,备件名称,清单月份\n"
            "C857F210714-0190,进水管总成,%s\n" % month
        ).encode("utf-8")
        filename = "新品明细模板.csv"
        self._send(
            200,
            body,
            "text/csv; charset=utf-8",
            {
                "Content-Disposition": "attachment; filename*=UTF-8''%s"
                % urllib.parse.quote(filename)
            },
        )

    # ---------------------------------------------------------- 经销商负责人
    _DEALER_UNIVERSE = (
        "WITH seen AS ("
        "  SELECT warehouse_code, dealer_code, MAX(dealer_name) AS dealer_name, COUNT(*) AS lines"
        "  FROM pms_line WHERE export_date = (SELECT MAX(export_date) FROM pms_line)"
        "  GROUP BY warehouse_code, dealer_code"
        "), uni AS ("
        "  SELECT s.warehouse_code AS warehouse_code, s.dealer_code,"
        "         COALESCE(NULLIF(TRIM(o.dealer_name),''), s.dealer_name) AS dealer_name,"
        "         o.region_group AS region_group, o.owner AS owner, s.lines AS lines"
        "  FROM seen s LEFT JOIN pms_dealer_owner o"
        "    ON o.warehouse_code = s.warehouse_code AND o.dealer_code = s.dealer_code"
        "  UNION ALL"
        "  SELECT o.warehouse_code, o.dealer_code, o.dealer_name, o.region_group, o.owner, 0 AS lines"
        "  FROM pms_dealer_owner o"
        # 不能用 NOT IN：seen 里的 dealer_code 允许为 NULL，一旦有 NULL 分组，
        # NOT IN 对所有不匹配的行返回 UNKNOWN，这个分支会整片变空。
        "  WHERE NOT EXISTS (SELECT 1 FROM seen s"
        "    WHERE s.warehouse_code = o.warehouse_code AND s.dealer_code = o.dealer_code)"
        ") "
    )

    def _metrics_dealer_universe(self):
        epoch = _DEALER_EPOCH[0]
        wh_codes, scope_key = self._metrics_scope()
        slot = "hit" if scope_key == "all" else scope_key
        # 不含全局库版本：DM 增量会定期 bump data_version，但与本缓存依赖的
        # pms_line / pms_dealer_owner 无关。epoch 只负责映射写入时的显式失效与防并发回填。
        key = (
            metrics.data_date(self.conn, warehouse_codes=wh_codes),
            self._pms_loaded_at(wh_codes),
            epoch,
        )
        cached = _DEALER_CACHE.get(slot)
        if cached and cached[0] == key:
            return cached[1]
        if wh_codes is None:
            sql = (
                self._DEALER_UNIVERSE
                + "SELECT warehouse_code, dealer_code, dealer_name, region_group, owner, lines FROM uni"
            )
            params = []
        else:
            wh_clause, wh_params = metrics._wh_clause(wh_codes)
            # 非总部范围只返回本账号可见仓里出现过的经销商，避免 UNION 全量
            # pms_dealer_owner 泄露其他分公司的经销商/负责人映射。
            sql = (
                "WITH seen AS ("
                "  SELECT warehouse_code, dealer_code, MAX(dealer_name) AS dealer_name, COUNT(*) AS lines"
                "  FROM pms_line WHERE " + wh_clause +
                "  AND export_date = (SELECT MAX(export_date) FROM pms_line WHERE " + wh_clause + ")"
                "  GROUP BY warehouse_code, dealer_code"
                "), uni AS ("
                "  SELECT s.warehouse_code AS warehouse_code, s.dealer_code,"
                "         COALESCE(NULLIF(TRIM(o.dealer_name),''), s.dealer_name) AS dealer_name,"
                "         o.region_group AS region_group, o.owner AS owner, s.lines AS lines"
                "  FROM seen s LEFT JOIN pms_dealer_owner o"
                "    ON o.warehouse_code = s.warehouse_code AND o.dealer_code = s.dealer_code"
                ") SELECT warehouse_code, dealer_code, dealer_name, region_group, owner, lines FROM uni"
            )
            params = wh_params + wh_params
        rows = [
            {
                "warehouse_code": r["warehouse_code"],
                "dealer_code": r["dealer_code"],
                "dealer_name": r["dealer_name"],
                "region_group": r["region_group"],
                "owner": r["owner"],
                "lines": int(r["lines"] or 0),
            }
            for r in self.conn.execute(sql, params).fetchall()
        ]
        if _DEALER_EPOCH[0] == epoch:
            _DEALER_CACHE[slot] = (key, rows)
        return rows

    def api_metrics_dealers(self, _match, query):
        self.require("page.metrics")
        keyword = (query.get("q") or [""])[0].strip()
        region = (query.get("region") or [""])[0].strip()
        unmapped = (query.get("unmapped") or ["0"])[0] in ("1", "true", "yes")
        needle = keyword.casefold()

        def is_unmapped(row):
            return not (row["owner"] or "").strip()

        def in_region(row, wanted):
            current = row["region_group"]
            if wanted == "__blank__":
                return not (current or "").strip()
            return current == wanted

        universe = self._metrics_dealer_universe()
        regions_map = {}
        for row in universe:
            current = row["region_group"]
            name = current if (current or "").strip() else "__blank__"
            item = regions_map.setdefault(
                name, {"region_group": name, "total": 0, "unmapped": 0}
            )
            item["total"] += 1
            if is_unmapped(row):
                item["unmapped"] += 1
        regions = sorted(regions_map.values(), key=lambda item: (-item["total"], item["region_group"]))

        if needle:
            def matches(row):
                return any(
                    needle in (row.get(field) or "").casefold()
                    for field in ("dealer_code", "dealer_name", "owner")
                )
        else:
            def matches(_row):
                return True

        filtered = [
            row
            for row in universe
            if matches(row)
            and (not region or in_region(row, region))
            and (not unmapped or is_unmapped(row))
        ]
        filtered.sort(
            key=lambda row: (
                0 if is_unmapped(row) else 1,
                -int(row["lines"] or 0),
                row["dealer_code"] or "",
            )
        )
        rows = filtered[:2000]
        # 每个 uni 行恰好落进一个区域组，所以分组求和就是全量口径
        return self.json_out(
            {
                "rows": rows,
                "regions": regions,
                "total": sum(r["total"] or 0 for r in regions),
                "unmapped": sum(r["unmapped"] or 0 for r in regions),
                "filtered_total": len(filtered),
                "filtered_unmapped": sum(1 for r in filtered if is_unmapped(r)),
                "truncated": len(rows) < len(filtered),
            }
        )

    def _metrics_dealer_upsert(self, body, warehouse_code="WMWHSE1"):
        code = (body.get("dealer_code") or "").strip()
        if not code:
            raise ApiError(400, "缺少经销商编码")
        warehouse_code = str(warehouse_code or "WMWHSE1").strip() or "WMWHSE1"
        self.conn.execute(
            "INSERT INTO pms_dealer_owner "
            "(warehouse_code, dealer_code, dealer_name, region_group, owner, updated_at) "
            "VALUES (?,?,?,?,?,datetime('now')) "
            "ON CONFLICT(warehouse_code, dealer_code) DO UPDATE SET "
            "dealer_name=COALESCE(NULLIF(excluded.dealer_name,''), pms_dealer_owner.dealer_name), "
            # region_group 按传入值原样落库：两个调用方都显式传值（批量路径传的是现值），
            # 留 COALESCE 的话界面上清空区域组会静默失效。
            "region_group=excluded.region_group, "
            "owner=excluded.owner, updated_at=excluded.updated_at",
            (
                warehouse_code,
                code,
                (body.get("dealer_name") or "").strip(),
                (body.get("region_group") or "").strip(),
                (body.get("owner") or "").strip() or None,
            ),
        )

    def api_metrics_dealer_save(self, _match, _query):
        self.require("action.metrics.dealer_map")
        body = self.read_json() or {}
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        self._metrics_dealer_upsert(body, warehouse_code=target_wh)
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.dealer.save",
            str(body.get("dealer_code") or ""),
            "warehouse=%s owner=%s" % (
                target_wh, (body.get("owner") or "").strip() or "未分配"
            ),
        )
        # 映射会改变 v_pms_calc 的 owner_name，summary 缓存必须立即失效
        _SUMMARY_CACHE.clear()
        _ESCAPE_CACHE.clear()
        _ESCAPE_AGG_CACHE.clear()
        _invalidate_dealer_cache()
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "warehouse_code": target_wh})

    def api_metrics_dealer_bulk(self, _match, _query):
        """批量改负责人：按勾选的经销商（或整个区域组）一次性写入。"""
        self.require("action.metrics.dealer_map")
        body = self.read_json() or {}
        owner = (body.get("owner") or "").strip()
        region = (body.get("region") or "").strip()
        only_unmapped = bool(body.get("only_unmapped"))
        codes = [str(item).strip() for item in (body.get("codes") or []) if str(item).strip()]
        if not codes and not region:
            raise ApiError(400, "请先勾选经销商，或指定要批量处理的区域组")
        target_wh = _resolve_target_warehouse(
            self.conn, self.user, requested=(body or {}).get("warehouse_code")
        )
        universe = [
            row for row in self._metrics_dealer_universe()
            if (row.get("warehouse_code") or "WMWHSE1") == target_wh
        ]
        if codes:
            wanted = set(codes)
            rows = [row for row in universe if row["dealer_code"] in wanted]
        else:
            rows = [
                row
                for row in universe
                if (
                    not (row["region_group"] or "").strip()
                    if region == "__blank__"
                    else row["region_group"] == region
                )
            ]
            if only_unmapped:
                rows = [row for row in rows if not (row["owner"] or "").strip()]
        # 连接是 autocommit，不包事务的话中途失败会留下一半改完的状态
        with db.transaction(self.conn):
            for row in rows:
                self._metrics_dealer_upsert(
                    {
                        "dealer_code": row["dealer_code"],
                        "dealer_name": row["dealer_name"],
                        "region_group": row["region_group"],
                        "owner": owner,
                    },
                    warehouse_code=target_wh,
                )
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.dealer.bulk",
            region or "codes=%d" % len(codes),
            "warehouse=%s owner=%s updated=%d" % (
                target_wh, owner or "未分配", len(rows)
            ),
        )
        _SUMMARY_CACHE.clear()
        _ESCAPE_CACHE.clear()
        _ESCAPE_AGG_CACHE.clear()
        _invalidate_dealer_cache()
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "updated": len(rows), "owner": owner or "未分配"})

    # ---------------------------------------------------------- 本地拦截分析

    def _escape_key(self, wh_codes=None):
        # 真实依赖只有 PMS 数据（数据日 + loaded_at）与经销商映射（写入口显式清缓存），
        # 不能用全局库版本，否则 DM 每 5 分钟一次 bump 会误杀本地拦截分析缓存。
        return (
            metrics.data_date(self.conn, warehouse_codes=wh_codes),
            self._pms_loaded_at(wh_codes),
        )

    def api_metrics_escape(self, _match, _query):
        self.require("page.metrics")
        wh_codes, scope_key = self._metrics_scope()
        if wh_codes is None:
            self._metrics_ensure()
        slot = "hit" if scope_key == "all" else scope_key
        key = self._escape_key(wh_codes)
        cached = _ESCAPE_CACHE.get(slot)
        if cached and cached[0] == key:
            return self.json_out(cached[1])
        payload = metrics.escape_analysis(self.conn, warehouse_codes=wh_codes)
        _ESCAPE_CACHE[slot] = (key, payload)
        return self.json_out(payload)

    def api_metrics_escape_agg(self, _match, query):
        """未拦截明细的合并汇总：按经销商 / 备件 / 满足方式 / 金额维度。"""
        self.require("page.metrics")
        wh_codes, scope_key = self._metrics_scope()
        if wh_codes is None:
            self._metrics_ensure()
        dim = (query.get("dim") or ["dealer"])[0].strip()
        if dim not in ("dealer", "part", "mode", "amount"):
            raise ApiError(400, "未知的汇总维度：%s" % dim)
        q = (query.get("q") or [""])[0].strip()[:40]
        owner = (query.get("owner") or [""])[0].strip()[:40]
        brand = (query.get("brand") or [""])[0].strip()[:20]
        page = _int((query.get("page") or ["1"])[0], 1)
        size = _int((query.get("size") or ["20"])[0], 20)
        base_key = self._escape_key(wh_codes) + (dim, q, owner, brand, page, size)
        key = base_key if scope_key == "all" else (scope_key,) + base_key
        cached = _ESCAPE_AGG_CACHE.get(key)
        if cached is not None:
            return self.json_out(cached)
        if dim == "amount":
            payload = metrics.escape_amount(
                self.conn, q=q, owner=owner, brand=brand, warehouse_codes=wh_codes
            )
        else:
            payload = metrics.escape_groups(
                self.conn, dim, q=q, owner=owner, brand=brand, page=page, size=size,
                warehouse_codes=wh_codes,
            )
        if len(_ESCAPE_AGG_CACHE) >= _ESCAPE_AGG_MAX:
            _ESCAPE_AGG_CACHE.clear()
        _ESCAPE_AGG_CACHE[key] = payload
        return self.json_out(payload)



def _int(value, fallback):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return number
