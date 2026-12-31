# -*- coding: utf-8 -*-
"""导出：界面按钮一律出 XLSX；行数超过 config 的 export_xlsx_max_rows 时回退 CSV。"""

from backend.domain import battery
from backend.archives import battery_archive
from backend.core import db
from backend.core import warehouses as wh
from backend import exporting
from backend import export_jobs
import os
from backend.archives import outbound_archive, outbound_ship
import re
from backend.domain import rules
import urllib.parse

from api.runtime import CONFIG, ApiError


def _outbound_source(conn, date):
    """与出库归档页面一致的来源选择：指定日期有发运数据优先；否则回退旧快照。"""
    day = (date or "").strip()
    if day:
        if outbound_ship.get_meta(conn, day):
            return "ship", day
        if outbound_archive.get_meta(conn, day):
            return "archive", day
        return None, day
    ship_dates = outbound_ship.list_dates(conn)
    old_dates = outbound_archive.list_dates(conn)
    best_ship = ship_dates[0]["biz_date"] if ship_dates else ""
    best_old = old_dates[0]["biz_date"] if old_dates else ""
    if best_old > best_ship:
        return "archive", best_old
    if best_ship:
        return "ship", best_ship
    return None, ""


class ExportMixin:

    def _xlsx_max_rows(self):
        try:
            return int(CONFIG.get("export_xlsx_max_rows") or exporting.DEFAULT_XLSX_MAX_ROWS)
        except (TypeError, ValueError):
            return exporting.DEFAULT_XLSX_MAX_ROWS

    def _export_async_rows(self):
        try:
            return int(CONFIG.get("export_async_rows") or 5000)
        except (TypeError, ValueError):
            return 5000

    def _table_export(self, name, sheet, header, rows, preamble=()):
        """优先 XLSX；超过行数上限时回退 CSV。name 为不含扩展名的文件名。

        行数超过 export_async_rows（默认 5000）时改为后台任务构建，立即返回
        {job_id}，前端轮询 /api/export/jobs/<id> 完成后再下载文件，避免大导出
        长时间占住请求线程。
        """
        use_csv = self._xlsx_max_rows() > 0 and len(rows) > self._xlsx_max_rows()
        if self._export_async_rows() > 0 and len(rows) > self._export_async_rows():
            snapshot = (list(preamble), list(header), list(rows))
            if use_csv:
                filename = name + ".csv"
                content_type = "text/csv; charset=utf-8"
                builder = lambda: exporting.csv_bytes(  # noqa: E731
                    snapshot[0] + [snapshot[1]] + snapshot[2]
                )
            else:
                filename = name + ".xlsx"
                content_type = exporting.XLSX_CT
                builder = lambda: exporting.xlsx_bytes(  # noqa: E731
                    sheet, snapshot[2], header=snapshot[1], preamble=snapshot[0]
                )
            job_id = export_jobs.submit(
                builder, filename, content_type, user_id=self.user["id"] if self.user else None
            )
            self.json_out(
                {"job_id": job_id, "status": "queued", "filename": filename}, status=202
            )
            return
        if use_csv:
            body = exporting.csv_bytes(list(preamble) + [header] + rows)
            filename = name + ".csv"
            self._send(
                200, body, "text/csv; charset=utf-8",
                {"Content-Disposition": "attachment; filename*=UTF-8''%s" % urllib.parse.quote(filename)},
            )
            return
        body = exporting.xlsx_bytes(sheet, rows, header=header, preamble=preamble)
        filename = name + ".xlsx"
        self._send(
            200, body, exporting.XLSX_CT,
            {"Content-Disposition": "attachment; filename*=UTF-8''%s" % urllib.parse.quote(filename)},
        )

    def api_export_job_status(self, match, _query):
        self.require("action.export")
        job = export_jobs.status(match.group(1), self.user["id"])
        if not job:
            raise ApiError(404, "导出任务不存在或已过期")
        self.json_out(job)

    def api_export_job_file(self, match, _query):
        self.require("action.export")
        job = export_jobs.fetch(match.group(1), self.user["id"])
        if not job:
            raise ApiError(404, "导出任务不存在或已过期")
        if job["status"] == "failed":
            raise ApiError(500, "导出失败：%s" % (job.get("error") or "未知错误"))
        if job["status"] != "done" or job.get("body") is None:
            raise ApiError(409, "导出尚未完成，请稍后重试")
        filename = job["filename"]
        self._send(
            200, job["body"], job["content_type"],
            {"Content-Disposition": "attachment; filename*=UTF-8''%s" % urllib.parse.quote(filename)},
        )

    def api_export_summary(self, _match, query):
        """导出与现行「单量表」同版式的文件：线路 × 库区（行数/金额）。"""
        self.require("action.export")
        date = self.biz_date(query)
        data = rules.summary_matrix(self.conn, date, self.user["id"], self.with_amount())
        header = ["承运商/线路"]
        for zone in data["zones"]:
            header.append(zone + " 行数")
            if data["with_amount"]:
                header.append(zone + " 金额(万)")
        header.extend(["合计行数", "订单组数"])
        if data["with_amount"]:
            header.append("合计金额(万)")

        rows = []
        for item in data["routes"]:
            row = [item["label"]]
            for zone in data["zones"]:
                cell = item["cells"].get(zone)
                row.append(cell["lines"] if cell else 0)
                if data["with_amount"]:
                    row.append(cell["amount"] if cell else 0)
            row.extend([item["lines"], item["groups"]])
            if data["with_amount"]:
                row.append(item["amount"])
            rows.append(row)

        row = ["合计"]
        for zone in data["zones"]:
            row.append(data["zone_totals"][zone]["lines"])
            if data["with_amount"]:
                row.append(data["zone_totals"][zone]["amount"])
        row.extend([data["totals"]["lines"], data["totals"]["groups"]])
        if data["with_amount"]:
            row.append(data["totals"]["amount"])
        rows.append(row)

        self._table_export("单量表_%s" % date, "单量表", header, rows,
                           preamble=[["业务日期", date]])

    def api_export_battery(self, _match, query):
        self.require("action.export")
        header, rows = battery.export_table(
            self.conn,
            order_from=(query.get("from") or query.get("order_from") or [""])[0].strip(),
            order_to=(query.get("to") or query.get("order_to") or [""])[0].strip(),
            reg_from=(query.get("reg_from") or [""])[0].strip(),
            reg_to=(query.get("reg_to") or [""])[0].strip(),
            q=(query.get("q") or [""])[0].strip(),
            status=(query.get("status") or [""])[0].strip(),
            with_amount=self.with_amount(),
        )
        self._table_export("动力电池登记", "动力电池登记", header, rows)

    def api_export_battery_monthly(self, _match, query):
        self.require("action.export")
        month_from = (query.get("from") or [""])[0].strip()
        month_to = (query.get("to") or [""])[0].strip()
        header, rows = battery.export_monthly(
            self.conn,
            month_from=month_from,
            month_to=month_to,
            q=(query.get("q") or [""])[0].strip(),
            include_history=True,
        )
        scope = "%s ~ %s" % (month_from or "最早", month_to or "最新")
        self._table_export("动力电池月度统计", "动力电池月度统计", header, rows,
                           preamble=[["统计范围", scope]])

    def api_export_battery_archive(self, _match, query):
        self.require("action.export")
        header, rows = battery_archive.export_table(
            self.conn,
            date_from=(query.get("from") or [""])[0].strip(),
            date_to=(query.get("to") or [""])[0].strip(),
            q=(query.get("q") or [""])[0].strip(),
            status=(query.get("status") or [""])[0].strip(),
        )
        self._table_export("动力电池存档", "动力电池存档", header, rows)

    def api_export_order_groups(self, _match, query):
        """导出订单组台账（与页面一致的列，支持实时/存档两种模式）。"""
        self.require("action.export")
        date = self.biz_date(query)
        mode = "archive" if (query.get("mode") or ["live"])[0] == "archive" else "live"
        collected = []
        page = 1
        while True:
            data = rules.order_groups(
                self.conn, date, self.user["id"], self.with_amount(),
                mode=mode, included=(query.get("included") or ["all"])[0],
                wave=(query.get("wave") or [""])[0],
                route=rules.filter_values(query.get("route")),
                region=rules.filter_values(query.get("region")),
                q=(query.get("q") or [""])[0],
                sort=(query.get("sort") or ["reg"])[0],
                page=page, size=1000,
            )
            collected.extend(data["rows"])
            if len(collected) >= (data.get("total") or 0) or not data["rows"]:
                break
            page += 1

        header = [
            "序号", "订单组号", "经销商", "行数", "金额", "库区", "单据类型",
            "是否免运费", "区域", "承运商", "波次号", "清洗", "指派", "备注", "是否计入",
        ]
        rows = []
        for item in collected:
            rows.append(
                [
                    item.get("seq"), item.get("group_no"), item.get("dealer"), item.get("lines"),
                    item.get("amount") if self.with_amount() else "",
                    item.get("zone"), item.get("doc_type"), item.get("freight_free"),
                    item.get("region"), item.get("route"), item.get("wave_no"),
                    item.get("tms_status"), item.get("assignee"), item.get("note"),
                    "计入" if item.get("included", 1) else "已移出",
                ]
            )
        self._table_export(
            "订单组台账_%s" % date, "订单组台账", header, rows,
            preamble=[["业务日期", date, "数据来源", "存档快照" if mode == "archive" else "实时"]],
        )

    def api_export_unmapped_dealers(self, _match, _query):
        """导出未映射经销商清单（可直接填好再批量导入）。"""
        self.require("action.dealers.manage")
        data = self._unmapped_dealers()
        header = ["全称", "简称", "区域", "承运商/线路", "行数", "金额(元)"]
        rows = []
        for item in data:
            amount = None if item.get("amount") is None else round(item["amount"] * 10000.0, 2)
            rows.append([item["full_name"], "", "", "", item["lines"], amount])
        db.audit(self.conn, self.user, self.client_ip(), "dealers.unmapped.export", "", "%d 条" % len(data))
        self._table_export("未映射经销商_%s" % db.today_str(), "未映射经销商", header, rows)

    def api_export_archive(self, _match, query):
        """导出归档：type=orders|labor，from/to 为业务日期区间（可同一天）。"""
        self.require("action.export")
        kind = (query.get("type") or ["orders"])[0]
        date_from = (query.get("from") or query.get("date") or [""])[0].strip()
        date_to = (query.get("to") or query.get("date") or [""])[0].strip()
        pattern = r"^\d{4}-\d{2}-\d{2}$"
        if not re.match(pattern, date_from) or not re.match(pattern, date_to):
            raise ApiError(400, "日期格式不正确")
        if date_to < date_from:
            date_from, date_to = date_to, date_from
        if kind == "labor":
            header = ["作业日期", "人员", "工种", "行数", "订单组数", "自动小时", "采用小时", "人效", "归档时间"]
            data = self.conn.execute(
                "SELECT * FROM labor_archive WHERE biz_date BETWEEN ? AND ? "
                "ORDER BY biz_date, role, rows DESC",
                (date_from, date_to),
            ).fetchall()
            rows = [
                [
                    r["biz_date"], r["person"],
                    "拣货" if r["role"] == "pick" else ("复核" if r["role"] == "check" else r["role"]),
                    r["rows"], r["groups"], r["hours_auto"], r["hours_used"], r["rate"],
                    r["archived_at"],
                ]
                for r in data
            ]
            name = "人效归档_%s_%s" % (date_from, date_to)
            sheet = "人效归档"
        else:
            header = [
                "业务日期", "序号", "订单组号", "经销商", "行数", "金额", "库区", "单据类型",
                "是否免运费", "区域", "承运商", "波次号", "清洗", "指派", "备注", "是否计入", "归档时间",
            ]
            data = self.conn.execute(
                "SELECT * FROM daily_archive WHERE biz_date BETWEEN ? AND ? ORDER BY biz_date, seq",
                (date_from, date_to),
            ).fetchall()
            rows = [
                [
                    r["biz_date"], r["seq"], r["group_no"], r["dealer_short"], r["lines"],
                    r["amount"] if self.with_amount() else "",
                    r["zone"], r["doc_type"], r["freight_free"], r["region"], r["route"],
                    r["wave_no"], r["tms_status"], r["assignee"], r["note"],
                    "计入" if r["included"] else "已移出", r["archived_at"],
                ]
                for r in data
            ]
            name = "订单组归档_%s_%s" % (date_from, date_to)
            sheet = "订单组归档"
        db.audit(self.conn, self.user, self.client_ip(), "archive.export", kind,
                 "%s~%s" % (date_from, date_to))
        self._table_export(name, sheet, header, rows)

    def api_export_outbound_archive(self, _match, query):
        self.require("page.outbound")
        self.require("action.export")
        filters = self._outbound_filters(query)
        date = (query.get("date") or [""])[0].strip()
        source, resolved = _outbound_source(self.conn, date)
        kwargs = dict(
            filters=filters,
            date_col=(query.get("date_col") or [""])[0].strip(),
            date_from=(query.get("from") or [""])[0].strip(),
            date_to=(query.get("to") or [""])[0].strip(),
            biz_date=resolved or None,
        )
        if source == "ship":
            table = outbound_ship.export_table(self.conn, **kwargs)
            meta = outbound_ship.get_meta(self.conn, resolved) or {}
        elif source == "archive":
            table = outbound_archive.export_table(self.conn, **kwargs)
            meta = outbound_archive.get_meta(self.conn, resolved) or {}
        else:
            table, meta = None, {}
        if table is None:
            raise ApiError(404, "还没有出库文件归档")
        header, rows = table
        db.audit(self.conn, self.user, self.client_ip(), "outbound_archive.export",
                 meta.get("name") or "", "筛选导出")
        name = os.path.splitext(meta.get("name") or "出库归档")[0] + "_" + (resolved or "最新") + "_筛选"
        self._table_export(name, "出库归档", header, rows)

    def api_export_labor_summary(self, _match, query):
        """人工作业量汇总导出 XLSX：周期汇总 / 每人明细 / 每日明细。"""
        import io as _io

        self.require("page.labor")
        self.require("action.export")
        date = (query.get("date") or [""])[0].strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            date = rules.default_biz_date(self.conn)
        period = (query.get("period") or ["week"])[0].strip()
        try:
            offset = int((query.get("offset") or ["0"])[0])
        except (TypeError, ValueError):
            offset = 0
        data = rules.labor_summary(
            self.conn, date, period, offset, self.user["id"], self.with_amount()
        )
        if not data.get("configured"):
            raise ApiError(400, "请先在「人员分组」里配置拣货组/复核组名单")
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Font, PatternFill
        except ImportError as exc:  # noqa: BLE001
            raise ApiError(500, "缺少 openpyxl，无法导出 XLSX：%s" % exc)

        with_amount = bool(data.get("with_amount"))
        wb = Workbook()
        head_fill = PatternFill("solid", fgColor="EEF1F4")
        head_font = Font(bold=True)
        title_font = Font(bold=True, size=14)
        money_fmt = "#,##0.00"
        int_fmt = "#,##0"
        pct_fmt = "0.0%"

        def header(ws, row, values):
            for col, value in enumerate(values, 1):
                cell = ws.cell(row=row, column=col, value=value)
                cell.fill = head_fill
                cell.font = head_font
                cell.alignment = Alignment(vertical="center")

        def widths(ws, mapping):
            for col, width in mapping.items():
                ws.column_dimensions[col].width = width

        ws = wb.active
        ws.title = "周期汇总"
        ws["A1"] = "人工作业量汇总"
        ws["A1"].font = title_font
        ws["A2"] = "统计区间"
        ws["B2"] = data["range"]["label"]
        ws["A3"] = "对比区间"
        ws["B3"] = data["range"]["prev_label"]
        ws["A4"] = "名单"
        ws["B4"] = " / ".join(
            "%s %s 人" % (rules.LABOR_GROUP_TITLE[group], data["roster"].get(group) or 0)
            for group in rules.LABOR_GROUPS
        )
        head = ["分组", "作业行数", "拣货行", "复核行", "收货行", "上架行",
                "有效工时(h)", "人效(行/小时)", "人数", "作业天数"]
        if with_amount:
            head.extend(["金额(万元)", "收货金额(万元)", "上架金额(万元)"])
        head.append("上期行数")
        if with_amount:
            head.append("上期金额(万元)")
        head.append("环比")
        header(ws, 6, head)
        groups = data["groups"]
        prev_groups = data["prev"]["groups"]
        prev_total_rows = sum((prev_groups.get(group) or {}).get("rows") or 0
                              for group in rules.LABOR_GROUPS)
        prev_total_amount = sum((prev_groups.get(group) or {}).get("amount") or 0
                                for group in rules.LABOR_GROUPS)
        rows_data = [
            (rules.LABOR_GROUP_TITLE[group], groups[group], prev_groups.get(group) or {})
            for group in rules.LABOR_GROUPS
        ]
        totals = data["totals"]
        rows_data.append(
            (
                "合计",
                {
                    "rows": totals["rows"],
                    "pick_rows": totals["pick_rows"],
                    "check_rows": totals["check_rows"],
                    "receive_rows": totals.get("receive_rows") or 0,
                    "putaway_rows": totals.get("putaway_rows") or 0,
                    "hours": totals["hours"],
                    "rate": totals["rate"],
                    "people": totals["people"],
                    "days": data["coverage"]["days"],
                    "amount": totals["amount"],
                    "receive_amount": totals.get("receive_amount"),
                    "putaway_amount": totals.get("putaway_amount"),
                },
                {"rows": prev_total_rows, "amount": prev_total_amount},
            )
        )
        current_row = 7
        for label, group, prev in rows_data:
            values = [
                label, group["rows"], group["pick_rows"], group["check_rows"],
                group.get("receive_rows") or 0, group.get("putaway_rows") or 0,
                group["hours"], group["rate"], group["people"], group["days"],
            ]
            if with_amount:
                values.extend([
                    group.get("amount"),
                    group.get("receive_amount"),
                    group.get("putaway_amount"),
                ])
            prev_rows = prev.get("rows") or 0
            values.append(prev_rows)
            if with_amount:
                values.append(prev.get("amount") if prev.get("amount") is not None else None)
            values.append(((group["rows"] - prev_rows) / prev_rows) if prev_rows else None)
            for col, value in enumerate(values, 1):
                cell = ws.cell(row=current_row, column=col, value=value)
                name = head[col - 1]
                if name in ("作业行数", "拣货行", "复核行", "收货行", "上架行", "人数", "作业天数", "上期行数"):
                    cell.number_format = int_fmt
                elif name == "有效工时(h)":
                    cell.number_format = "0.00"
                elif name == "人效(行/小时)":
                    cell.number_format = "0.0"
                elif "金额" in name:
                    cell.number_format = money_fmt
                elif name == "环比":
                    cell.number_format = pct_fmt
            current_row += 1
        letters = [chr(ord("A") + i) for i in range(len(head))]
        widths(ws, {letter: wide for letter, wide in zip(letters, [
            12, 12, 11, 11, 11, 11, 13, 16, 10, 10, 14, 15, 15, 12, 15, 10,
        ])})
        ws.freeze_panes = "A7"

        ws2 = wb.create_sheet("每人明细")
        head2 = ["分组", "人员",
                 "拣货行", "拣货工时", "拣货人效", "拣货金额(万元)",
                 "复核行", "复核工时", "复核人效", "复核金额(万元)",
                 "收货行", "收货工时", "收货人效", "收货金额(万元)",
                 "上架行", "上架工时", "上架人效", "上架金额(万元)",
                 "出勤天数", "合计行", "合计金额(万元)"]
        if not with_amount:
            head2 = [h for h in head2 if "金额" not in h]
        header(ws2, 1, head2)
        row_no = 2
        for person in data["people"]:
            values = [
                rules.LABOR_GROUP_TITLE.get(person["group"], person["group"] or "未分组"),
                person["person"],
                person["pick_rows"], person["pick_hours"], person["pick_rate"], person["pick_amount"],
                person["check_rows"], person["check_hours"], person["check_rate"], person["check_amount"],
                person.get("receive_rows") or 0, person.get("receive_hours") or 0,
                person.get("receive_rate"), person.get("receive_amount"),
                person.get("putaway_rows") or 0, person.get("putaway_hours") or 0,
                person.get("putaway_rate"), person.get("putaway_amount"),
                person["days"], person["rows"], person["amount"],
            ]
            values = [value for value, name in zip(values, head2)]
            for col, value in enumerate(values, 1):
                cell = ws2.cell(row=row_no, column=col, value=value)
                name = head2[col - 1]
                if "金额" in name:
                    cell.number_format = money_fmt
                elif "人效" in name:
                    cell.number_format = "0.0"
                elif "工时" in name:
                    cell.number_format = "0.00"
                elif name in ("拣货行", "复核行", "收货行", "上架行", "出勤天数", "合计行"):
                    cell.number_format = int_fmt
            row_no += 1
        letters2 = [chr(ord("A") + i) for i in range(len(head2))]
        widths(ws2, {letter: wide for letter, wide in zip(letters2, [
            10, 12, 10, 11, 11, 15, 10, 11, 11, 15,
            10, 11, 11, 15, 10, 11, 11, 15, 10, 10, 15,
        ])})
        ws2.freeze_panes = "A2"

        ws3 = wb.create_sheet("每日明细")
        head3 = ["日期"]
        for group in rules.LABOR_GROUPS:
            title = rules.LABOR_GROUP_TITLE[group]
            head3.extend(["%s行数" % title, "%s拣货行" % title, "%s复核行" % title
                          if False else "%s其中拣货" % title, "%s其中复核" % title,
                          "%s收货行" % title, "%s上架行" % title])
            if with_amount:
                head3.append("%s金额(万元)" % title)
        header(ws3, 1, head3)
        row_no = 2
        for day in data["daily"]:
            values = [day["date"]]
            for group in rules.LABOR_GROUPS:
                payload = day.get(group) or {}
                values.extend([
                    payload.get("rows") or 0, payload.get("pick_rows") or 0,
                    payload.get("check_rows") or 0, payload.get("receive_rows") or 0,
                    payload.get("putaway_rows") or 0,
                ])
                if with_amount:
                    values.append(payload.get("amount"))
            for col, value in enumerate(values, 1):
                cell = ws3.cell(row=row_no, column=col, value=value)
                if "金额" in head3[col - 1]:
                    cell.number_format = money_fmt
                elif col > 1:
                    cell.number_format = int_fmt
            row_no += 1
        widths(ws3, {"A": 12})
        ws3.freeze_panes = "A2"

        buffer = _io.BytesIO()
        wb.save(buffer)
        body = buffer.getvalue()
        filename = "人工作业量汇总_%s_%s.xlsx" % (
            data["range"]["start"], data["range"]["clipped_end"]
        )
        db.audit(
            self.conn, self.user, self.client_ip(), "labor.export", data["range"]["label"],
            "period=%s offset=%s" % (period, offset),
        )
        self._send(
            200, body, exporting.XLSX_CT,
            {"Content-Disposition": "attachment; filename*=UTF-8''%s" % urllib.parse.quote(filename)},
        )
