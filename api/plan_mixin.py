# -*- coding: utf-8 -*-
"""分仓调拨计划的 HTTP 接口。"""
import urllib.parse

from api.runtime import CONFIG, HUB, ApiError, log_line
from backend.core import db
from backend.planning import engine, export, forecast, jobs, ml, parsers, repo, schema, sources


def _q(query, name, default=""):
    values = (query or {}).get(name)
    return values[0] if values else default


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class PlanMixin:
    # ---------------------------------------------------------- 元信息/源文件
    def api_plan_meta(self, _match, _query):
        self.require("page.plan")
        latest = repo.latest_sources(self.conn)
        return self.json_out({
            "warehouses": schema.warehouse_map(self.conn),
            "analysis_warehouses": schema.ANALYSIS_WAREHOUSES,
            "versions": [
                {"key": "v1.0", "label": "V1.0 现行", "enabled": True},
                {"key": "v1.5", "label": "V1.5 预测版", "enabled": bool(CONFIG.get("plan_v15_enabled", True))},
                {"key": "v2.0", "label": "V2.0 多仓版", "enabled": bool(CONFIG.get("plan_v2_enabled", True))},
            ],
            "params": repo.params(self.conn),
            "kinds": sources.KINDS,
            "required": list(sources.REQUIRED_KINDS),
            "optional": list(sources.OPTIONAL_KINDS),
            "latest": latest,
            "counts": repo.counts_by_status(self.conn),
            "active_run": jobs.active_run(),
            "history_root": sources.history_root(CONFIG),
            "history_upload_dir": sources.history_upload_dir(CONFIG),
            "history_files": len(sources.all_history_files(CONFIG)),
        })

    def api_plan_sources(self, _match, _query):
        self.require("page.plan")
        rows = [
            dict(row)
            for row in self.conn.execute(
                "SELECT * FROM plan_source ORDER BY id DESC LIMIT 200"
            )
        ]
        return self.json_out({
            "rows": rows,
            "latest": repo.latest_sources(self.conn),
            "history_root": sources.history_root(CONFIG),
            "history_upload_dir": sources.history_upload_dir(CONFIG),
            "history_files": sources.all_history_files(CONFIG),
        })

    def api_plan_upload(self, _match, query):
        self.require("action.plan.upload")
        kind = _q(query, "kind")
        if kind not in sources.KINDS:
            raise ApiError(400, "未知文件类型：%s" % kind)
        name = _q(query, "name") or ("%s.xlsx" % kind)
        limit = int(CONFIG.get("plan_max_upload_mb", 64) or 64) * 1024 * 1024
        raw = self.read_body(limit=limit)
        if not raw:
            raise ApiError(400, "没有文件内容")
        if raw[:4] != b"PK\x03\x04":
            raise ApiError(400, "只支持 .xlsx 文件")
        try:
            saved = sources.save_upload(CONFIG, kind, raw, name)
            info = parsers.inspect_file(saved["path"])
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, "文件无法解析：%s" % exc)
        stamp = db.now_str()
        with db.transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO plan_source(kind, name, path, sha256, size, rows, status, "
                "uploaded_at, uploaded_by) VALUES(?,?,?,?,?,?,'ok',?,?)",
                (kind, name, saved["path"], saved["sha256"], saved["size"], info["rows"],
                 stamp, self.user["username"] or ""),
            )
            source_id = cur.lastrowid
        refresh = {}
        try:
            if kind == "master":
                refresh = engine.refresh_master(self.conn, saved["path"])
            elif kind == "substitution":
                refresh = engine.refresh_substitution(self.conn, saved["path"])
            elif kind == "price":
                refresh = engine.refresh_price(self.conn, saved["path"])
            if kind in ("supply", "price"):
                latest = repo.latest_sources(self.conn)
                if "supply" in latest and "price" in latest:
                    refresh["no_transfer"] = engine.refresh_no_transfer(
                        self.conn, latest["supply"]["path"], latest["price"]["path"]
                    )
        except Exception as exc:  # noqa: BLE001
            log_line("计划源文件已保存但缓存刷新失败：%s" % exc)
            refresh = {"error": str(exc)}
        db.audit(
            self.conn, self.user, self.client_ip(), "plan.source.upload", kind,
            "id=%s rows=%s name=%s" % (source_id, info["rows"], name),
        )
        HUB.broadcast(db.get_version(self.conn))
        log_line("计划源文件上传：%s %s 行" % (kind, info["rows"]))
        return self.json_out({
            "ok": True,
            "id": source_id,
            "kind": kind,
            "rows": info["rows"],
            "sheet": info["sheet"],
            "refresh": refresh,
        })

    def api_plan_history_upload(self, _match, query):
        """历史订单池批量上传；只落盘，计算时由 ensure_sales_panel 解析。"""
        self.require("action.plan.upload")
        name = _q(query, "name") or "订单池明细.xlsx"
        limit = int(CONFIG.get("plan_max_upload_mb", 64) or 64) * 1024 * 1024
        raw = self.read_body(limit=limit)
        if not raw:
            raise ApiError(400, "没有文件内容")
        if raw[:4] != b"PK\x03\x04":
            raise ApiError(400, "只支持 .xlsx 文件")
        try:
            saved = sources.save_history(CONFIG, raw, name)
            info = parsers.inspect_file(saved["path"])
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, "文件无法解析：%s" % exc)
        db.audit(self.conn, self.user, self.client_ip(), "plan.history.upload", name,
                 "rows=%s path=%s" % (info["rows"], saved["path"]))
        # 新历史文件可能补更早月份，清掉面板“已解析到”标记，下次计算重扫。
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM meta WHERE key LIKE 'plan_sales_panel_through:%'")
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "name": saved["name"], "rows": info["rows"]})

    # ---------------------------------------------------------- 计划运行
    def api_plan_runs(self, _match, query):
        self.require("page.plan")
        limit = min(200, max(1, _int(_q(query, "limit", "50"), 50)))
        offset = max(0, _int(_q(query, "offset", "0"), 0))
        version = _q(query, "version") or None
        return self.json_out(repo.list_runs(self.conn, limit=limit, offset=offset, plan_version=version))

    def api_plan_run_create(self, _match, _query):
        self.require("action.plan.run")
        body = self.read_json()
        try:
            run = repo.create_run(
                self.conn,
                body.get("period"),
                body.get("warehouse") or "华南分仓",
                self.user,
                note=body.get("note") or "",
                source_mode=body.get("source_mode") or "new",
                plan_version=body.get("plan_version") or "v1.0",
                strategy=body.get("strategy") or "",
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run, 201)

    def api_plan_run_get(self, match, _query):
        self.require("page.plan")
        run = repo.get_run(self.conn, _int(match.group(1)))
        if not run:
            raise ApiError(404, "计划不存在")
        run["quality"] = repo.quality(self.conn, run["id"])
        return self.json_out(run)

    def api_plan_run_compute(self, match, _query):
        self.require("action.plan.run")
        run_id = _int(match.group(1))
        try:
            jobs.start(run_id, CONFIG, conn=self.conn)
        except ValueError as exc:
            raise ApiError(409, str(exc))
        run = repo.get_run(self.conn, run_id)
        return self.json_out({"ok": True, "run": run}, 202)

    def api_plan_run_recompute(self, match, _query):
        # 重算与首次计算共用同一个入口；jobs 会拒绝覆盖过的 ready。
        return self.api_plan_run_compute(match, _query)

    def api_plan_run_lines(self, match, query):
        self.require("page.plan")
        run_id = _int(match.group(1))
        data = repo.get_lines(
            self.conn, run_id,
            q=_q(query, "q"),
            only_suggest=_q(query, "only_suggest") in ("1", "true", "yes"),
            page=_int(_q(query, "page", "1"), 1),
            page_size=_int(_q(query, "page_size", "50"), 50),
            warehouse=_q(query, "warehouse"),
        )
        data["run"] = repo.get_run(self.conn, run_id)
        if not data["run"]:
            raise ApiError(404, "计划不存在")
        return self.json_out(data)

    def api_plan_line_override(self, match, _query):
        self.require("action.plan.override")
        body = self.read_json()
        try:
            line = repo.set_line_override(
                self.conn, _int(match.group(1)), body.get("qty"), body.get("reason"),
                self.user, self.client_ip(),
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(line)

    def api_plan_run_bulk_override(self, match, _query):
        self.require("action.plan.override")
        body = self.read_json()
        try:
            count = repo.bulk_override(
                self.conn, _int(match.group(1)), body.get("items") or [],
                body.get("reason"), self.user, self.client_ip(),
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "count": count})

    def api_plan_run_submit(self, match, _query):
        self.require("action.plan.review")
        try:
            run = repo.submit_review(self.conn, _int(match.group(1)), self.user, self.client_ip())
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run)

    def api_plan_run_approve(self, match, _query):
        self.require("action.plan.review")
        try:
            run = repo.approve(self.conn, _int(match.group(1)), self.user, self.client_ip())
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run)

    def api_plan_run_reject(self, match, _query):
        self.require("action.plan.review")
        body = self.read_json()
        try:
            run = repo.reject(
                self.conn, _int(match.group(1)), self.user,
                body.get("reason") or body.get("note") or "",
                body.get("code") or "",
                self.client_ip(),
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run)

    def api_plan_run_publish(self, match, _query):
        self.require("action.plan.publish")
        try:
            run = repo.publish(self.conn, _int(match.group(1)), self.user, self.client_ip())
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run)

    def api_plan_run_publish_check(self, match, _query):
        self.require("page.plan")
        return self.json_out(repo.publish_checks(self.conn, _int(match.group(1))))

    def api_plan_run_archive(self, match, _query):
        self.require("action.plan.publish")
        try:
            run = repo.archive(self.conn, _int(match.group(1)), self.user, self.client_ip())
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run)

    def api_plan_run_export(self, match, query):
        self.require("action.export")
        run_id = _int(match.group(1))
        fmt = (_q(query, "fmt", "xlsx") or "xlsx").lower()
        only_suggest = _q(query, "only_suggest") in ("1", "true", "yes")
        try:
            content, content_type, filename = export.run_export(
                self.conn, run_id, fmt=fmt, only_suggest=only_suggest
            )
        except ValueError as exc:
            raise ApiError(404, str(exc))
        quoted = urllib.parse.quote(filename)
        self._send(
            200, content, content_type,
            headers={"Content-Disposition": "attachment; filename*=UTF-8''%s" % quoted},
        )

    def api_plan_run_columns(self, match, _query):
        self.require("page.plan")
        run = repo.get_run(self.conn, _int(match.group(1)))
        if not run:
            raise ApiError(404, "计划不存在")
        return self.json_out(export.column_spec(run.get("period")))

    def api_plan_quality(self, _match, query):
        self.require("page.plan")
        return self.json_out({"rows": repo.quality(self.conn, _int(_q(query, "run_id")))})

    def api_plan_overrides(self, _match, query):
        self.require("page.plan")
        return self.json_out({"rows": repo.overrides(self.conn, _int(_q(query, "run_id")))})

    # ---------------------------------------------------------- 预测/回测
    def api_plan_forecast(self, _match, query):
        self.require("page.plan")
        period = _q(query, "period")
        warehouse = _q(query, "warehouse", "华南分仓")
        source = _q(query, "source") or None
        rows = []
        if period:
            rows = [
                dict(row) for row in self.conn.execute(
                    "SELECT f.warehouse, f.period, f.part_code, "
                    "COALESCE(NULLIF(f.part_name,''), p.part_name, '') AS part_name, "
                    "f.qty, f.safety_stock, f.target_stock, f.method, f.wape, "
                    "f.demand_class, f.source, f.model_id, f.updated_at "
                    "FROM plan_forecast f LEFT JOIN plan_part p ON p.part_code=f.part_code "
                    "WHERE f.period=? AND f.warehouse=? "
                    + ("AND f.source=? " if source else "")
                    + "ORDER BY f.qty DESC, f.part_code LIMIT 20000",
                    tuple([period, warehouse] + ([source] if source else [])),
                )
            ]
        return self.json_out({"rows": rows, "total": len(rows), "period": period, "warehouse": warehouse})

    def api_plan_forecast_run(self, _match, _query):
        self.require("action.plan.run")
        body = self.read_json()
        period = str(body.get("period") or "").strip()
        warehouse = str(body.get("warehouse") or "华南分仓").strip()
        if not period:
            raise ApiError(400, "请填写计划期")
        try:
            result = forecast.generate(self.conn, period, warehouse)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(400, "预测失败：%s" % exc)
        db.audit(self.conn, self.user, self.client_ip(), "plan.forecast.run", warehouse,
                 "%s %s" % (period, result))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "result": result})

    def api_plan_backtest(self, _match, query):
        self.require("page.plan")
        warehouse = _q(query, "warehouse")
        where = "WHERE warehouse=?" if warehouse else ""
        args = [warehouse] if warehouse else []
        rows = [
            dict(row) for row in self.conn.execute(
                "SELECT * FROM plan_backtest " + where + " ORDER BY id DESC LIMIT 50", args
            )
        ]
        return self.json_out({"rows": rows})

    def api_plan_model(self, _match, _query):
        self.require("page.plan")
        return self.json_out(ml.status(self.conn, CONFIG))

    def api_plan_model_train(self, _match, _query):
        self.require("action.plan.ml_train")
        body = self.read_json()
        period = str(body.get("period") or "").strip()
        if not period:
            raise ApiError(400, "请填写训练目标期")
        try:
            result = ml.train(self.conn, CONFIG, period, self.user)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(result)

    def api_plan_model_activate(self, match, _query):
        self.require("action.plan.ml_train")
        try:
            result = ml.activate(self.conn, _int(match.group(1)))
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(result)

    # ---------------------------------------------------------- 不做调拨/参数
    def api_plan_no_transfer(self, _match, query):
        self.require("page.plan")
        return self.json_out(repo.no_transfer_list(
            self.conn,
            q=_q(query, "q"),
            source=_q(query, "source", "all"),
            page=_int(_q(query, "page", "1"), 1),
            page_size=_int(_q(query, "page_size", "100"), 100),
        ))

    def api_plan_no_transfer_add(self, _match, _query):
        self.require("action.plan.no_transfer")
        body = self.read_json()
        try:
            result = repo.no_transfer_add(
                self.conn, body.get("part_code"), body.get("part_name"), body.get("reason"),
                self.user, self.client_ip(),
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(result)

    def api_plan_no_transfer_delete(self, match, _query):
        self.require("action.plan.no_transfer")
        try:
            result = repo.no_transfer_delete(
                self.conn, urllib.parse.unquote(match.group(1)), self.user, self.client_ip()
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(result)

    def api_plan_no_transfer_restore(self, match, _query):
        self.require("action.plan.no_transfer")
        try:
            result = repo.no_transfer_restore(
                self.conn, urllib.parse.unquote(match.group(1)), self.user, self.client_ip()
            )
            refreshed = repo.refresh_no_transfer(self.conn, CONFIG)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({**result, "refreshed": refreshed})

    def api_plan_no_transfer_refresh(self, _match, _query):
        self.require("action.plan.no_transfer")
        try:
            result = repo.refresh_no_transfer(self.conn, CONFIG)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, **result})

    def api_plan_no_transfer_export(self, _match, _query):
        self.require("action.export")
        content, filename = export.no_transfer_export(self.conn)
        quoted = urllib.parse.quote(filename)
        self._send(
            200, content,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''%s" % quoted},
        )

    def api_plan_params(self, _match, query):
        self.require("page.plan")
        warehouse = ((query or {}).get("warehouse") or [""])[0]
        return self.json_out({
            "warehouse": warehouse,
            "values": repo.params(self.conn, warehouse),
        })

    def api_plan_params_save(self, _match, query):
        self.require("action.plan.params")
        body = self.read_json()
        warehouse = str(body.get("warehouse") or ((query or {}).get("warehouse") or [""])[0])
        values = body.get("values") if isinstance(body.get("values"), dict) else body
        try:
            saved = repo.save_params(
                self.conn, values, self.user, self.client_ip(), warehouse=warehouse
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"warehouse": warehouse, "values": saved})

    # ---------------------------------------------------------- 历史面板
    def api_plan_bootstrap_history(self, _match, _query):
        self.require("action.plan.run")
        body = self.read_json() if self.headers.get("Content-Length") else {}
        period = body.get("period") or db.today_str()[:7]
        warehouse = body.get("warehouse") or "华南分仓"
        months = engine.months_before(period, engine.MONTHS + engine.NATIONAL_MONTHS)
        try:
            result = engine.ensure_sales_panel(self.conn, CONFIG, months, warehouse)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "历史订单池聚合失败：%s" % exc)
        return self.json_out({"ok": True, **result})
