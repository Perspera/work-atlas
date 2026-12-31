# -*- coding: utf-8 -*-
"""分仓调拨计划的 HTTP 接口。"""
import json
import os
import tempfile
import urllib.parse

from api.runtime import CONFIG, HUB, ApiError, log_line
from backend.core import db
from backend.planning import engine, export, forecast, jobs, parsers, repo, schema, sources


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

    def api_plan_sources_precheck(self, _match, query):
        """上传前预校验：列齐全性/行数/日期范围 + 前 20 行预览（不落盘、不写库）。"""
        self.require("action.plan.upload")
        kind = _q(query, "kind")
        if kind not in sources.KINDS:
            raise ApiError(400, "未知文件类型：%s" % kind)
        limit = int(CONFIG.get("plan_max_upload_mb", 64) or 64) * 1024 * 1024
        raw = self.read_body(limit=limit)
        if not raw:
            raise ApiError(400, "没有文件内容")
        if raw[:4] != b"PK\x03\x04":
            raise ApiError(400, "只支持 .xlsx 文件")
        fd, tmp_path = tempfile.mkstemp(suffix=".xlsx")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            return self.json_out(parsers.precheck(tmp_path, kind))
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass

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
        # 上传预校验：列齐全性/行数/日期范围；缺列直接 4xx（F-09）。
        check = parsers.precheck(saved["path"], kind)
        if check["errors"]:
            try:
                os.remove(saved["path"])
            except OSError:
                pass
            raise ApiError(400, "文件校验失败：%s" % "；".join(check["errors"]))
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
            with db.transaction(self.conn):
                self.conn.execute(
                    "UPDATE plan_source SET status='error', error=? WHERE id=?",
                    (str(exc), source_id),
                )
            db.audit(
                self.conn, self.user, self.client_ip(), "plan.source.upload.failed", kind,
                "id=%s error=%s" % (source_id, exc),
            )
            HUB.broadcast(db.get_version(self.conn))
            raise ApiError(400, "文件已保存但数据刷新失败：%s" % exc)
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
            "precheck": check,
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

    def api_plan_run_archive(self, match, _query):
        """归档：计算完成并改完量后收尾。"""
        self.require("action.plan.run")
        try:
            run = repo.archive(self.conn, _int(match.group(1)), self.user, self.client_ip())
        except ValueError as exc:
            raise ApiError(409, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out(run)

    def api_plan_run_duplicate(self, match, _query):
        """复制批次（含明细与源文件绑定，不含人工调整），用于改过量后还想重算的场景。"""
        self.require("action.plan.run")
        body = self.read_json() or {}
        try:
            run = repo.duplicate_run(
                self.conn, _int(match.group(1)), self.user, self.client_ip(),
                str(body.get("note") or "").strip(),
            )
        except ValueError as exc:
            raise ApiError(404, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"ok": True, "run": run}, 201)

    def api_plan_run_lines(self, match, query):
        self.require("page.plan")
        run_id = _int(match.group(1))
        raw = _q(query, "filters")
        try:
            filters = json.loads(raw) if raw else []
            if not isinstance(filters, list):
                raise ValueError("filters 需为数组")
            data = repo.get_lines(
                self.conn, run_id,
                q=_q(query, "q"),
                only_suggest=_q(query, "only_suggest") in ("1", "true", "yes"),
                page=_int(_q(query, "page", "1"), 1),
                page_size=_int(_q(query, "page_size", "50"), 50),
                sort=_q(query, "sort"),
                sort_dir=_q(query, "sort_dir", "desc"),
                filters=filters,
            )
        except (ValueError, TypeError) as exc:
            raise ApiError(400, str(exc))
        data["run"] = repo.get_run(self.conn, run_id)
        if not data["run"]:
            raise ApiError(404, "计划不存在")
        return self.json_out(data)

    def api_plan_run_cards(self, match, query):
        """卡片改量的行集合（只走有建议的行），按服务端排序返回。"""
        self.require("page.plan")
        run_id = _int(match.group(1))
        run = repo.get_run(self.conn, run_id)
        if not run:
            raise ApiError(404, "计划不存在")
        sort = _q(query, "sort") or repo.card_prefs(self.conn, self.user)["sort"]
        rows = repo.card_lines(self.conn, run_id, sort=sort)
        seen = sum(1 for r in rows if r["seen_at"])
        counts = run.get("counts") or {}
        return self.json_out({
            "rows": rows,
            "total": len(rows),
            "seen": seen,
            "unseen": len(rows) - seen,
            "sort": sort,
            "editable": run["status"] in repo.EDITABLE,
            # 本批合计：与批次 KPI 同一口径（_counts），卡片顶栏做上下文
            "batch": {
                "amount_wan": counts.get("amount_wan") or 0,
                "final_qty": counts.get("final_qty") or 0,
                "volume": counts.get("suggest_volume") or 0,
            },
        })

    def api_plan_run_seen(self, match, _query):
        """标记/取消标记已看。"""
        self.require("action.plan.override")
        body = self.read_json() or {}
        seen = bool(body.get("seen", True))
        changed = repo.mark_seen(
            self.conn, _int(match.group(1)), body.get("line_ids") or [], self.user, seen
        )
        return self.json_out({"ok": True, "changed": changed, "seen": seen})

    def api_plan_card_prefs(self, _match, query):
        """卡片字段配置 + 字段池。

        字段池与表头取自 export.column_spec（与明细表「全列视图」同一份），
        传 run_id 时月份列的表头会按该批次计划期填成「2026-06 销量」。
        """
        self.require("page.plan")
        period = None
        run_id = _q(query, "run_id")
        if run_id:
            run = repo.get_run(self.conn, _int(run_id))
            if run:
                period = run["period"]
        pool = repo.card_field_pool(period)
        return self.json_out({
            "prefs": repo.card_prefs(self.conn, self.user),
            "pool": pool["fields"],
            "headers": pool["headers"],
            "identity": pool["identity"],
            "sorts": list(repo.CARD_SORTS),
            "reasons": list(repo.ADJUST_REASONS),
            "default_reason": repo.DEFAULT_ADJUST_REASON,
            "default_decision_fields": list(repo.DEFAULT_DECISION_FIELDS),
        })

    def api_plan_card_prefs_save(self, _match, _query):
        self.require("page.plan")
        body = self.read_json() or {}
        return self.json_out({
            "ok": True,
            "prefs": repo.save_card_prefs(
                self.conn, self.user, body.get("fields") or [], body.get("sort"),
                body.get("decision_fields"),
            ),
        })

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

    def api_plan_run_export(self, match, query):
        self.require("page.plan")
        self.require("action.export")
        run_id = _int(match.group(1))
        fmt = (_q(query, "fmt", "xlsx") or "xlsx").lower()
        only_suggest = _q(query, "only_suggest") in ("1", "true", "yes")
        scope = _q(query, "scope", "all") or "all"
        split = _q(query, "split", "none") or "none"
        content = None
        raw_content = _q(query, "content", "")
        if raw_content:
            try:
                content = json.loads(raw_content)
            except ValueError:
                raise ApiError(400, "content 参数需为 JSON 对象")
        try:
            export.resolve_content(content)
            export.resolve_split(split)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        try:
            eff_scope = export.resolve_scope(only_suggest, scope)
            content, content_type, filename = export.run_export(
                self.conn, run_id, fmt=fmt, only_suggest=only_suggest, scope=scope,
                content=content, split=split,
            )
            line_count = export.scope_count(
                self.conn, run_id, only_suggest=only_suggest, scope=scope
            )
            repo.record_export(
                self.conn, run_id, self.user, eff_scope, line_count,
                filename, fmt=fmt, ip=self.client_ip(),
            )
        except ValueError as exc:
            raise ApiError(404, str(exc))
        quoted = urllib.parse.quote(filename)
        self._send(
            200, content, content_type,
            headers={"Content-Disposition": "attachment; filename*=UTF-8''%s" % quoted},
        )

    def api_plan_run_exports(self, match, _query):
        self.require("page.plan")
        run_id = _int(match.group(1))
        if not repo.get_run(self.conn, run_id):
            raise ApiError(404, "计划不存在")
        return self.json_out({"rows": repo.exports(self.conn, run_id)})

    def api_plan_lines_prefs(self, _match, query):
        """明细表列配置 + 可选字段池 + 按本批数据算出的默认列宽。"""
        self.require("page.plan")
        run_id = _q(query, "run_id")
        defaults = {}
        facets = {}
        period = None
        if run_id:
            run = repo.get_run(self.conn, _int(run_id))
            if run:
                period = run["period"]
                defaults = export.column_widths(self.conn, _int(run_id))
                facets = repo.line_facets(self.conn, _int(run_id))
        spec = export.column_spec(period)
        return self.json_out({
            "prefs": repo.lines_prefs(self.conn, self.user),
            "pool": [
                {"field": f, "header": h,
                 "kind": "text" if f in repo.LINES_TEXT_FIELDS else "num"}
                for f, h in zip(spec["fields"], spec["headers"])
            ],
            "defaults": defaults,
            "facets": facets,
            "pinned": list(repo.LINES_PINNED_FIELDS),
            "default_fields": list(repo.DEFAULT_LINES_FIELDS),
            "min_width": repo.LINES_MIN_WIDTH,
            "max_width": repo.LINES_MAX_WIDTH,
        })

    def api_plan_lines_prefs_save(self, _match, _query):
        """保存明细表列配置（显示哪些字段、顺序、各列宽度）。"""
        self.require("page.plan")
        body = self.read_json() or {}
        return self.json_out({
            "ok": True,
            "prefs": repo.save_lines_prefs(
                self.conn, self.user, body.get("fields") or [], body.get("widths") or {}
            ),
        })

    def api_plan_run_overrides(self, match, _query):
        self.require("page.plan")
        run_id = _int(match.group(1))
        if not repo.get_run(self.conn, run_id):
            raise ApiError(404, "计划不存在")
        return self.json_out({
            "rows": repo.overrides(self.conn, run_id),
            "summary": repo.override_summary(self.conn, run_id),
        })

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
        self.require("page.plan")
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
            "sources": repo.param_sources(self.conn, warehouse),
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

    def api_plan_params_delete(self, _match, query):
        self.require("action.plan.params")
        body = self.read_json()
        warehouse = str(body.get("warehouse") or _q(query, "warehouse") or "")
        key = body.get("key") or _q(query, "key") or ""
        try:
            values = repo.delete_param(
                self.conn, key, self.user, self.client_ip(), warehouse=warehouse
            )
        except ValueError as exc:
            raise ApiError(400, str(exc))
        HUB.broadcast(db.get_version(self.conn))
        return self.json_out({"warehouse": warehouse, "values": values})
