# -*- coding: utf-8 -*-
"""指标监控：非新品拦截率 / 新品拦截率 / BO 订单七天满足率"""

import traceback

from api.runtime import CONFIG, ApiError, log_line
from backend.domain import metrics

# PMS 走「半自动」：登录要人工验证码、服务端导出又是现算（很慢），
# 所以系统只负责「扫描导出目录 → 入库 → 重算」，下载由人工在 PMS 里点。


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
        return self.json_out(metrics.summary(self.conn, CONFIG))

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
        "半自动模式：在 PMS 里导出《派单监控表.xlsx》，放到 %s 下（月目录或 11月NN日 日期子目录都行），"
        "再点「重新计算」即可入库重算。"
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
            message = "没有发现新的导出文件，仍按库内 %s 行计算（%s）" % (
                after.get("line_count") or 0,
                path or "PMS 目录",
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
        "  WHERE o.dealer_code NOT IN (SELECT dealer_code FROM seen)"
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
        sql = self._DEALER_UNIVERSE + "SELECT dealer_code, dealer_name, region_group, owner, lines FROM uni"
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
        stat = self.conn.execute(
            self._DEALER_UNIVERSE
            + "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN owner IS NULL OR TRIM(owner) = '' THEN 1 ELSE 0 END) AS unmapped"
            " FROM uni"
        ).fetchone()
        return self.json_out(
            {
                "rows": [dict(r) for r in rows],
                "regions": regions,
                "total": stat["total"] or 0,
                "unmapped": stat["unmapped"] or 0,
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
            "region_group=COALESCE(NULLIF(excluded.region_group,''), pms_dealer_owner.region_group), "
            "owner=excluded.owner, updated_at=excluded.updated_at",
            (
                code,
                (body.get("dealer_name") or "").strip(),
                (body.get("region_group") or "").strip(),
                (body.get("owner") or "").strip() or None,
            ),
        )

    def api_metrics_dealer_save(self, _match, _query):
        self.require("page.metrics")
        self._metrics_dealer_upsert(self.read_json() or {})
        metrics.ensure_view(self.conn)
        return self.json_out({"ok": True})

    def api_metrics_dealer_bulk(self, _match, _query):
        """批量改负责人：按勾选的经销商（或整个区域组）一次性写入。"""
        self.require("page.metrics")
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
        for row in rows:
            self._metrics_dealer_upsert(
                {
                    "dealer_code": row["dealer_code"],
                    "dealer_name": row["dealer_name"],
                    "region_group": row["region_group"],
                    "owner": owner,
                }
            )
        metrics.ensure_view(self.conn)
        return self.json_out({"ok": True, "updated": len(rows), "owner": owner or "未分配"})
