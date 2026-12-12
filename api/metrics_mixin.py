# -*- coding: utf-8 -*-
"""指标监控：非新品拦截率 / 新品拦截率 / BO 订单七天满足率"""

import os
import tempfile
import traceback
import urllib.parse
from datetime import date

from api.runtime import CONFIG, HUB, ApiError, log_line
from backend.collect import pms_ingest
from backend.core import db
from backend.domain import metrics

# PMS 走「半自动」：登录要人工验证码、服务端导出又是现算（很慢），
# 所以系统只负责「扫描导出目录 → 入库 → 重算」，下载由人工在 PMS 里点。

# summary 是这一页最重的请求（几条视图聚合 + 8 类质量检查）。数据只在
# 采集/映射变更时变化，用「库版本 + 数据日」当键缓存，翻页来回切不用重算。
_SUMMARY_CACHE = {}  # type: dict
# 本地拦截分析：整页聚合与按维度汇总都是视图全扫，用同样的键缓存一份
_ESCAPE_CACHE = {}  # type: dict
_ESCAPE_AGG_CACHE = {}  # type: dict
_ESCAPE_AGG_MAX = 64


class MetricsMixin:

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
        self._metrics_ensure()
        day = metrics.data_date(self.conn)
        # loaded_at 由采集写入：后台线程重新采集（不 bump version）时也能让缓存失效
        key = (db.get_version(self.conn), day, pms_ingest.meta(self.conn, "loaded_at"))
        cached = _SUMMARY_CACHE.get("hit")
        if cached and cached[0] == key:
            return self.json_out(cached[1])
        payload = metrics.summary(self.conn, CONFIG)
        # 只保留最近一份，避免内存里堆历史版本
        _SUMMARY_CACHE["hit"] = (key, payload)
        return self.json_out(payload)

    def api_metrics_lines(self, _match, query):
        self.require("page.metrics")
        day = metrics.data_date(self.conn)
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
            )
        )

    def api_metrics_scan(self, _match, _query):
        self.require("page.metrics")
        try:
            report = metrics.scan(self.conn, CONFIG, force=True)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "采集失败：%s" % exc)
        if not report.get("skipped"):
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
        self.require("page.metrics")
        try:
            report = metrics.scan(self.conn, CONFIG, force=False)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "采集失败：%s" % exc)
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
        """上传当天《派单监控表.xlsx》：只存服务器本机 data/pms_upload，再重算。"""
        self.require("action.metrics.pms_upload")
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
            path = pms_ingest.save_upload(CONFIG, raw, day=day)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        try:
            report = metrics.scan(self.conn, CONFIG, force=True)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "上传已保存但入库失败：%s" % exc)
        lines = report.get("lines") or 0
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.pms.upload",
            "",
            "path=%s lines=%s" % (path, lines),
        )
        HUB.broadcast(db.get_version(self.conn))
        log_line("PMS 页面上传：%s 行（导出日 %s）" % (lines, report.get("export_date")))
        self.json_out(
            {
                "ok": True,
                "lines": lines,
                "export_date": report.get("export_date"),
                "source_file": pms_ingest.meta(self.conn, "source_file"),
                "changed": bool(report.get("changed")),
                "message": "已上传并重算：%s 行（导出日 %s）"
                % (lines, report.get("export_date") or ""),
            }
        )

    def api_metrics_newpart_import(self, _match, _query):
        """上传新品明细 CSV/XLSX：整表替换清单并记清单月份。"""
        self.require("action.metrics.newpart_import")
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
        metrics.ensure_view(self.conn)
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
        "  SELECT dealer_code, MAX(dealer_name) AS dealer_name, COUNT(*) AS lines"
        "  FROM pms_line WHERE export_date = (SELECT MAX(export_date) FROM pms_line)"
        "  GROUP BY dealer_code"
        "), uni AS ("
        "  SELECT s.dealer_code,"
        "         COALESCE(NULLIF(TRIM(o.dealer_name),''), s.dealer_name) AS dealer_name,"
        "         o.region_group AS region_group, o.owner AS owner, s.lines AS lines"
        "  FROM seen s LEFT JOIN pms_dealer_owner o ON o.dealer_code = s.dealer_code"
        "  UNION ALL"
        "  SELECT o.dealer_code, o.dealer_name, o.region_group, o.owner, 0 AS lines"
        "  FROM pms_dealer_owner o"
        # 不能用 NOT IN：seen 里的 dealer_code 允许为 NULL，一旦有 NULL 分组，
        # NOT IN 对所有不匹配的行返回 UNKNOWN，这个分支会整片变空。
        "  WHERE NOT EXISTS (SELECT 1 FROM seen s WHERE s.dealer_code = o.dealer_code)"
        ") "
    )

    def api_metrics_dealers(self, _match, query):
        self.require("page.metrics")
        keyword = (query.get("q") or [""])[0].strip()
        region = (query.get("region") or [""])[0].strip()
        unmapped = (query.get("unmapped") or ["0"])[0] in ("1", "true", "yes")
        where = []
        params = []
        if keyword:
            where.append("(dealer_code LIKE ? OR dealer_name LIKE ? OR owner LIKE ?)")
            params.extend(["%%%s%%" % keyword] * 3)
        if region:
            if region == "__blank__":
                where.append("(region_group IS NULL OR TRIM(region_group) = '')")
            else:
                where.append("region_group = ?")
                params.append(region)
        if unmapped:
            where.append("(owner IS NULL OR TRIM(owner) = '')")
        sql = (
            self._DEALER_UNIVERSE
            + "SELECT dealer_code, dealer_name, region_group, owner, lines,"
            # 窗口函数一次拿到过滤后的总数，省掉第三条展开同一 CTE 的查询
            " COUNT(*) OVER () AS filtered_total,"
            " SUM(CASE WHEN owner IS NULL OR TRIM(owner) = '' THEN 1 ELSE 0 END) OVER ()"
            "   AS filtered_unmapped"
            " FROM uni"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY (owner IS NULL OR TRIM(owner) = '') DESC, lines DESC, dealer_code LIMIT 2000"
        rows = self.conn.execute(sql, params).fetchall()
        regions = [
            dict(r)
            for r in self.conn.execute(
                self._DEALER_UNIVERSE
                + "SELECT CASE WHEN region_group IS NULL OR TRIM(region_group) = '' THEN '__blank__'"
                " ELSE region_group END AS region_group, COUNT(*) AS total,"
                " SUM(CASE WHEN owner IS NULL OR TRIM(owner) = '' THEN 1 ELSE 0 END) AS unmapped"
                " FROM uni GROUP BY 1 ORDER BY 2 DESC"
            ).fetchall()
        ]
        # 每个 uni 行恰好落进一个区域组，所以分组求和就是全量口径
        filtered_total = rows[0]["filtered_total"] if rows else 0
        return self.json_out(
            {
                "rows": [
                    {
                        "dealer_code": r["dealer_code"],
                        "dealer_name": r["dealer_name"],
                        "region_group": r["region_group"],
                        "owner": r["owner"],
                        "lines": r["lines"],
                    }
                    for r in rows
                ],
                "regions": regions,
                "total": sum(r["total"] or 0 for r in regions),
                "unmapped": sum(r["unmapped"] or 0 for r in regions),
                "filtered_total": filtered_total,
                "filtered_unmapped": rows[0]["filtered_unmapped"] if rows else 0,
                "truncated": len(rows) < filtered_total,
            }
        )

    def _metrics_dealer_upsert(self, body):
        code = (body.get("dealer_code") or "").strip()
        if not code:
            raise ApiError(400, "缺少经销商编码")
        self.conn.execute(
            "INSERT INTO pms_dealer_owner (dealer_code, dealer_name, region_group, owner, updated_at) "
            "VALUES (?,?,?,?,datetime('now')) "
            "ON CONFLICT(dealer_code) DO UPDATE SET "
            "dealer_name=COALESCE(NULLIF(excluded.dealer_name,''), pms_dealer_owner.dealer_name), "
            # region_group 按传入值原样落库：两个调用方都显式传值（批量路径传的是现值），
            # 留 COALESCE 的话界面上清空区域组会静默失效。
            "region_group=excluded.region_group, "
            "owner=excluded.owner, updated_at=excluded.updated_at",
            (
                code,
                (body.get("dealer_name") or "").strip(),
                (body.get("region_group") or "").strip(),
                (body.get("owner") or "").strip() or None,
            ),
        )

    def api_metrics_dealer_save(self, _match, _query):
        self.require("action.metrics.dealer_map")
        body = self.read_json() or {}
        self._metrics_dealer_upsert(body)
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.dealer.save",
            str(body.get("dealer_code") or ""),
            "owner=%s" % ((body.get("owner") or "").strip() or "未分配"),
        )
        # 映射会改变 v_pms_calc 的 owner_name，summary 缓存必须立即失效
        _SUMMARY_CACHE.clear()
        _ESCAPE_CACHE.clear()
        _ESCAPE_AGG_CACHE.clear()
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True})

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
        if codes:
            placeholders = ",".join("?" * len(codes))
            rows = self.conn.execute(
                self._DEALER_UNIVERSE
                + "SELECT dealer_code, dealer_name, region_group FROM uni WHERE dealer_code IN (%s)"
                % placeholders,
                codes,
            ).fetchall()
        else:
            sql = self._DEALER_UNIVERSE + "SELECT dealer_code, dealer_name, region_group FROM uni"
            params = []
            where = []
            if region == "__blank__":
                where.append("(region_group IS NULL OR TRIM(region_group) = '')")
            else:
                where.append("region_group = ?")
                params.append(region)
            if only_unmapped:
                where.append("(owner IS NULL OR TRIM(owner) = '')")
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows = self.conn.execute(sql, params).fetchall()
        # 连接是 autocommit，不包事务的话中途失败会留下一半改完的状态
        with db.transaction(self.conn):
            for row in rows:
                self._metrics_dealer_upsert(
                    {
                        "dealer_code": row["dealer_code"],
                        "dealer_name": row["dealer_name"],
                        "region_group": row["region_group"],
                        "owner": owner,
                    }
                )
        db.audit(
            self.conn,
            self.user,
            self.client_ip(),
            "metrics.dealer.bulk",
            region or "codes=%d" % len(codes),
            "owner=%s updated=%d" % (owner or "未分配", len(rows)),
        )
        _SUMMARY_CACHE.clear()
        _ESCAPE_CACHE.clear()
        _ESCAPE_AGG_CACHE.clear()
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "updated": len(rows), "owner": owner or "未分配"})

    # ---------------------------------------------------------- 本地拦截分析

    def _escape_key(self):
        return (
            db.get_version(self.conn),
            metrics.data_date(self.conn),
            pms_ingest.meta(self.conn, "loaded_at"),
        )

    def api_metrics_escape(self, _match, _query):
        self.require("page.metrics")
        self._metrics_ensure()
        key = self._escape_key()
        cached = _ESCAPE_CACHE.get("hit")
        if cached and cached[0] == key:
            return self.json_out(cached[1])
        payload = metrics.escape_analysis(self.conn)
        _ESCAPE_CACHE["hit"] = (key, payload)
        return self.json_out(payload)

    def api_metrics_escape_agg(self, _match, query):
        """未拦截明细的合并汇总：按经销商 / 备件 / 满足方式 / 金额维度。"""
        self.require("page.metrics")
        self._metrics_ensure()
        dim = (query.get("dim") or ["dealer"])[0].strip()
        if dim not in ("dealer", "part", "mode", "amount"):
            raise ApiError(400, "未知的汇总维度：%s" % dim)
        q = (query.get("q") or [""])[0].strip()[:40]
        owner = (query.get("owner") or [""])[0].strip()[:40]
        brand = (query.get("brand") or [""])[0].strip()[:20]
        page = _int((query.get("page") or ["1"])[0], 1)
        size = _int((query.get("size") or ["20"])[0], 20)
        key = self._escape_key() + (dim, q, owner, brand, page, size)
        cached = _ESCAPE_AGG_CACHE.get(key)
        if cached is not None:
            return self.json_out(cached)
        if dim == "amount":
            payload = metrics.escape_amount(self.conn, q=q, owner=owner, brand=brand)
        else:
            payload = metrics.escape_groups(
                self.conn, dim, q=q, owner=owner, brand=brand, page=page, size=size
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
