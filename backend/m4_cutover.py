# -*- coding: utf-8 -*-
"""M4 单仓切换：只读预检、单事务接管与切换后校验。

本模块只负责数据切换本身；旧下载任务的暂停/恢复、部署与线上重启在运维步骤里完成。
离线演练与线上执行共用同一套 preflight / apply 逻辑，区别只在数据库连接指向副本还是正式库。
"""
import hashlib
import json
from datetime import datetime, timedelta

from backend import dm_ledger as ledger
from backend.core import db

M4_VERSION = "m4-cutover-v1"
Q_SHIP = ledger.QUERY_SHIP
Q_INBOUND = ledger.QUERY_INBOUND
QUERY_ORDER = (Q_SHIP, Q_INBOUND)
QUERY_TABLES = {Q_SHIP: ledger.SHIP_TABLE, Q_INBOUND: ledger.INBOUND_TABLE}
QUERY_LABELS = {Q_SHIP: "发运（39列）", Q_INBOUND: "收货上架（25列）"}
_CHUNK = 400


class CutoverError(ValueError):
    pass


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(rows):
    h = hashlib.sha256()
    for row in rows:
        h.update(_canonical(row).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _norm_ts(value, label):
    if value is None or not str(value).strip():
        raise CutoverError("%s 不能为空" % label)
    text = str(value).strip().replace("T", " ")
    if len(text) == 10:
        text += " 00:00:00"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    raise CutoverError("%s 时间格式应为 YYYY-MM-DD HH:MM:SS：%r" % (label, value))


def _dup_stats(keys, label):
    counts = {}
    for key in keys:
        counts[key] = counts.get(key, 0) + 1
    return {
        "label": label,
        "distinct": len(counts),
        "duplicate_groups": sum(1 for n in counts.values() if n > 1),
        "excess_rows": sum(n - 1 for n in counts.values() if n > 1),
        "max_group_size": max(counts.values()) if counts else 0,
    }


def _chunks(items, size=_CHUNK):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _dm_match_identities(q, rows):
    """返回每行 DM 对应的旧行匹配键：(legacy_fact_key, line_key|None)。"""
    out = []
    if q == Q_SHIP:
        for row in rows:
            out.append((ledger.legacy_ship_fact_key(row.get("wms单号"), row.get("wms单行号")), None))
    elif q == Q_INBOUND:
        for row in rows:
            line_key = ledger.legacy_inbound_line_key(row)
            out.append((ledger.legacy_inbound_fact_key(line_key), line_key))
    else:
        raise CutoverError("未知查询：%s" % q)
    return out


def _load_matching_legacy(conn, q, wh, identities):
    """按 apply_dm_rows 同样的键规则找出 DM 会命中的旧行（只读）。"""
    fact_keys = sorted({ik[0] for ik in identities if ik[0]})
    line_keys = sorted({ik[1] for ik in identities if ik[1]})
    table = QUERY_TABLES[q]
    by_fact = {}
    by_line = {}
    for part in _chunks(fact_keys):
        marks = ",".join("?" * len(part))
        for raw in conn.execute(
            "SELECT * FROM %s WHERE warehouse_code=? AND authority='legacy' AND fact_key IN (%s)"
            % (table, marks), [wh] + part
        ):
            row = dict(raw)
            by_fact[row.get("fact_key")] = row
    if q == Q_INBOUND:
        for part in _chunks(line_keys):
            marks = ",".join("?" * len(part))
            for raw in conn.execute(
                "SELECT * FROM inbound_lines WHERE warehouse_code=? AND authority='legacy' "
                "AND line_key IN (%s)" % marks, [wh] + part
            ):
                row = dict(raw)
                by_line[row.get("line_key")] = row
    matched = {}
    rows_by_id = {}
    for fact_key, line_key in identities:
        cand = by_fact.get(fact_key)
        if cand is None and line_key:
            cand = by_line.get(line_key)
        if cand is not None:
            rid = cand["id"]
            matched[rid] = matched.get(rid, 0) + 1
            rows_by_id[rid] = cand
    return matched, rows_by_id


def _old_window_rows(conn, q, wh, ws, we):
    """旧账本中落在本次回追窗口内的行（按业务时间；只读）。

    发运旧表只有日期粒度：起始日包含、结束日 00:00:00 时不含结束日；否则包含整个结束日。
    收货旧表有完整时间：收货时间或上架时间任一落在 [ws, we) 即算窗口内。
    """
    if q == Q_SHIP:
        start_day = ws[:10]
        end_day = we[:10]
        if we[11:19] == "00:00:00":
            end_exclusive = end_day
        else:
            end_exclusive = (datetime.strptime(end_day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        sql = (
            "SELECT * FROM ship_lines WHERE warehouse_code=? AND authority='legacy' "
            "AND COALESCE(biz_date, substr(order_date,1,10)) >= ? "
            "AND COALESCE(biz_date, substr(order_date,1,10)) < ? ORDER BY id"
        )
        params = (wh, start_day, end_exclusive)
    elif q == Q_INBOUND:
        sql = (
            "SELECT * FROM inbound_lines WHERE warehouse_code=? AND authority='legacy' AND ("
            "(COALESCE(recv_time, recv_date || ' 00:00:00') >= ? AND COALESCE(recv_time, recv_date || ' 00:00:00') < ?) "
            "OR (COALESCE(put_time, put_date || ' 00:00:00') >= ? AND COALESCE(put_time, put_date || ' 00:00:00') < ?)"
            ") ORDER BY id"
        )
        params = (wh, ws, we, ws, we)
    else:
        raise CutoverError("未知查询：%s" % q)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _legacy_inbound_five_key(row):
    """旧收货行的业务五元键（与 M0/M4 复核口径一致，不改展示字段）。"""
    return (
        row.get("recv_no"), row.get("batch_no"), row.get("part_code"),
        row.get("lpn"), row.get("recv_time"),
    )


def apply_business_confirmations(q, unmatched, window_rows_by_id, matched_rows_by_id, confirmations):
    """按业务已确认口径收窄旧未完成“未匹配”清单；不改旧行，不放宽 DM SQL。

    返回 (remaining_unmatched_ids, detail)。
    - 发运：只从清单剔除已确认“业务已结束”的旧行 id；其余（继续跟进）保留。
    - 收货：只把与被 DM 命中的旧行同五元键的未匹配旧行标为已确认旧重复；
      其余仍未匹配旧行保留，继续进入 P1 清单。
    """
    raw = [int(x) for x in (unmatched or [])]
    detail = {
        "enabled": False, "mode": "none", "raw_unmatched": len(raw),
        "resolved": 0, "remaining": len(raw),
    }
    if not confirmations:
        return raw, detail
    conf = (confirmations or {}).get(q) or {}
    if not isinstance(conf, dict):
        return raw, detail
    if q == Q_SHIP and "closed_ids" in conf:
        closed = {int(x) for x in (conf.get("closed_ids") or [])}
        follow = {int(x) for x in (conf.get("follow_up_ids") or [])}
        remaining = [rid for rid in raw if rid not in closed]
        detail.update({
            "enabled": True, "mode": "ship_business_closed",
            "resolved": len(raw) - len(remaining), "remaining": len(remaining),
            "remaining_ids": remaining,
            "follow_up_count": sum(1 for rid in remaining if rid in follow),
        })
        return remaining, detail
    if q == Q_INBOUND and conf.get("readonly_duplicates"):
        matched_keys = {_legacy_inbound_five_key(matched_rows_by_id[rid]) for rid in matched_rows_by_id}
        resolved_ids = sorted(
            rid for rid in raw
            if _legacy_inbound_five_key(window_rows_by_id[rid]) in matched_keys
        )
        resolved_set = set(resolved_ids)
        remaining = [rid for rid in raw if rid not in resolved_set]
        detail.update({
            "enabled": True, "mode": "receipt_readonly_duplicates",
            "resolved": len(resolved_ids), "remaining": len(remaining),
            "resolved_ids_sha256": hashlib.sha256(
                ",".join(str(x) for x in resolved_ids).encode("ascii")
            ).hexdigest(),
        })
        return remaining, detail
    return raw, detail


def _legacy_scan(conn, q, wh, excluded_ids=None):
    """扫描某仓旧权威行：总数、终态数及排除指定 id（预期被接管的开行）后的不可变指纹。"""
    table = QUERY_TABLES[q]
    excluded = excluded_ids or set()
    h = hashlib.sha256()
    total = terminal = open_count = kept = 0
    for raw in conn.execute(
        "SELECT * FROM %s WHERE warehouse_code=? AND authority='legacy' ORDER BY id" % table, (wh,)
    ):
        row = dict(raw)
        total += 1
        if ledger.is_terminal_row(q, row):
            terminal += 1
        else:
            open_count += 1
        if row["id"] not in excluded:
            h.update(_canonical(row).encode("utf-8"))
            h.update(b"\n")
            kept += 1
    return {
        "legacy_total": total,
        "legacy_terminal": terminal,
        "legacy_open": open_count,
        "untouched_count": kept,
        "untouched_sha256": h.hexdigest(),
    }


def preflight_cutover(conn, warehouse_code, window_start, window_end, rows_by_query, manifests,
                      operator="", note="", extra=None, confirmations=None):
    """只读预检：不写业务账本，不写审计表。返回可 JSON 序列化的报告。"""
    ws = _norm_ts(window_start, "window_start")
    we = _norm_ts(window_end, "window_end")
    if not ws < we:
        raise CutoverError("window_start 必须早于 window_end")
    wh_code = str(warehouse_code or "").strip()
    if not wh_code:
        raise CutoverError("warehouse_code 不能为空")
    row = conn.execute(
        "SELECT w.*, b.name AS branch_name FROM wh_warehouse w "
        "LEFT JOIN wh_branch b ON b.id=w.branch_id WHERE w.code=?", (wh_code,)
    ).fetchone()
    if row is None:
        raise CutoverError("仓库配置不存在：%s" % wh_code)
    wh = dict(row)
    if not isinstance(manifests, dict):
        manifests = {m["code"]: m for m in manifests}
    if not isinstance(rows_by_query, dict):
        raise CutoverError("rows_by_query 必须是 {query_code: rows} 字典")

    now = db.now_str()
    checks = []
    blockers = []
    warnings = []

    def add_check(cid, ok, level, message, detail=None):
        item = {"id": cid, "ok": bool(ok), "level": level, "message": message}
        if detail is not None:
            item["detail"] = detail
        checks.append(item)
        if not ok:
            if level == "P0":
                blockers.append({"id": cid, "message": message, "detail": detail})
            elif level == "P1":
                warnings.append({"id": cid, "message": message, "detail": detail})

    add_check("warehouse.enabled", bool(wh.get("enabled")), "P0",
              "仓库配置存在且已启用", {"code": wh_code, "enabled": wh.get("enabled")})
    add_check("warehouse.branch", bool(wh.get("branch_id")) and bool(wh.get("branch_name")), "P0",
              "试点仓已绑定分公司", {"branch_id": wh.get("branch_id"), "branch_name": wh.get("branch_name")})
    add_check("warehouse.schema", bool(wh.get("schema_name")) and int(wh.get("ds_id") or 0) == 5, "P0",
              "仓库 schema/ds_id 配置有效", {"schema": wh.get("schema_name"), "ds_id": wh.get("ds_id")})

    queries = {}
    for q in QUERY_ORDER:
        manifest = manifests.get(q)
        if not isinstance(manifest, dict) or not manifest.get("columns"):
            add_check("%s.manifest" % q, False, "P0", "缺少查询 manifest：%s" % q)
            queries[q] = {"query_code": q, "incoming_rows": 0}
            continue
        rows = rows_by_query.get(q)
        if not isinstance(rows, list):
            rows = []
        columns = list(manifest.get("columns") or [])
        key_fields = list(manifest.get("key_fields") or [])
        entry = {
            "query_code": q,
            "label": QUERY_LABELS.get(q, q),
            "incoming_rows": len(rows),
            "columns_expected": columns,
            "key_fields": key_fields,
        }
        add_check("%s.dm_rows_present" % q, len(rows) > 0, "P0", "DM 返回行数大于 0", {"rows": len(rows)})

        cols_ok = bool(rows) and all(
            isinstance(r, dict) and len(r) == len(columns) and set(r.keys()) == set(columns) for r in rows
        )
        entry["columns_valid"] = cols_ok
        add_check("%s.dm_columns" % q, cols_ok, "P0", "DM 行字段与 manifest 列清单一致",
                  {"expected": len(columns), "sample_keys": sorted(next(iter(rows)).keys()) if rows else []})

        max_rows = int(manifest.get("max_rows") or 0)
        entry["max_rows"] = max_rows
        if max_rows and len(rows) >= max_rows:
            add_check("%s.dm_max_rows" % q, False, "P1", "DM 返回行数达到 manifest.max_rows，需确认没有截断",
                      {"rows": len(rows), "max_rows": max_rows})
        else:
            add_check("%s.dm_max_rows" % q, True, "P0", "DM 返回行数低于 manifest.max_rows", {"max_rows": max_rows})

        dup = _dup_stats(
            [json.dumps([r.get(f) for f in key_fields], ensure_ascii=False) for r in rows], "manifest.key_fields"
        )
        entry["dm_duplicates"] = dup
        add_check("%s.dm_keys_unique" % q, dup["duplicate_groups"] == 0, "P0", "DM 业务键无重复", dup)

        date_field = "订单日期" if q == Q_SHIP else "收货日期"
        date_values = [str(r.get(date_field) or "") for r in rows if r.get(date_field) not in (None, "")]
        entry["dm_business_date_min"] = min(date_values) if date_values else None
        entry["dm_business_date_max"] = max(date_values) if date_values else None
        entry["dm_rows_sha256"] = _sha(rows)

        existing_dm = conn.execute(
            "SELECT COUNT(*) AS c FROM %s WHERE warehouse_code=? AND authority='dm'" % QUERY_TABLES[q], (wh_code,)
        ).fetchone()["c"]
        entry["existing_dm_rows"] = existing_dm
        add_check("%s.no_existing_dm" % q, existing_dm == 0, "P0",
                  "切换前该仓无既有 DM 权威行（本工具只执行首次切换；重复执行需人工复核）",
                  {"existing_dm_rows": existing_dm})

        identities = []
        try:
            identities = _dm_match_identities(q, rows)
        except Exception as exc:  # noqa: BLE001
            add_check("%s.dm_legacy_identity" % q, False, "P0", "无法由 DM 行计算旧键：%s" % exc)
        legacy_dup = _dup_stats(
            [lk for lk, _line_key in identities if lk], "DM→旧行 fact_key"
        )
        line_dup = _dup_stats(
            [line_key for _lk, line_key in identities if line_key], "DM→旧行 line_key"
        )
        entry["dm_legacy_fact_duplicates"] = legacy_dup
        entry["dm_legacy_line_duplicates"] = line_dup
        add_check("%s.dm_legacy_keys_unique" % q, legacy_dup["duplicate_groups"] == 0, "P0",
                  "DM 行映射到旧业务键无重复", legacy_dup)
        if q == Q_INBOUND:
            add_check("%s.dm_line_keys_unique" % q, line_dup["duplicate_groups"] == 0, "P0",
                      "DM 行映射到旧 line_key 无重复", line_dup)

        dry = None
        try:
            dry = ledger.apply_dm_rows(conn, wh_code, q, rows, manifest, now=now, dry_run=True)
        except Exception as exc:  # noqa: BLE001
            add_check("%s.simulation" % q, False, "P0", "接管 dry-run 失败：%s" % exc)
        entry["simulation"] = dry

        matched, rows_by_id = ({}, {})
        if identities:
            try:
                matched, rows_by_id = _load_matching_legacy(conn, q, wh_code, identities)
            except Exception as exc:  # noqa: BLE001
                add_check("%s.old_matching" % q, False, "P0", "旧行匹配查询失败：%s" % exc)

        multi = sorted([rid for rid, n in matched.items() if n > 1])
        matched_open_ids = {rid for rid in matched if not ledger.is_terminal_row(q, rows_by_id[rid])}
        matched_terminal_ids = {rid for rid in matched if ledger.is_terminal_row(q, rows_by_id[rid])}
        entry["matched_old_rows"] = len(matched)
        entry["matched_old_open"] = len(matched_open_ids)
        entry["matched_old_terminal"] = len(matched_terminal_ids)
        add_check("%s.dm_matches_old_one_to_one" % q, not multi, "P0",
                  "同一旧行最多被一条 DM 行命中", {"multi_matched_ids": multi[:50], "count": len(multi)})

        if dry is not None:
            conflicts = dry.get("conflicts") or []
            add_check("%s.simulation_conflicts" % q, not conflicts, "P0",
                      "接管模拟无键冲突", {"conflict_count": len(conflicts), "sample": conflicts[:5]})
            add_check("%s.simulation_matches_matching" % q,
                      int(dry.get("taken_over") or 0) == len(matched_open_ids)
                      and int(dry.get("frozen_legacy") or 0) == len(matched_terminal_ids),
                      "P0", "接管模拟与旧行匹配计数一致",
                      {"sim_taken_over": dry.get("taken_over"), "matched_open": len(matched_open_ids),
                       "sim_frozen_legacy": dry.get("frozen_legacy"),
                       "matched_terminal": len(matched_terminal_ids)})

        try:
            window_rows = _old_window_rows(conn, q, wh_code, ws, we)
        except Exception as exc:  # noqa: BLE001
            window_rows = []
            add_check("%s.old_window" % q, False, "P0", "旧窗口读取失败：%s" % exc)
        window_open_ids = {r["id"] for r in window_rows if not ledger.is_terminal_row(q, r)}
        window_terminal = len(window_rows) - len(window_open_ids)
        entry["old_window"] = {
            "rows": len(window_rows),
            "terminal": window_terminal,
            "open": len(window_open_ids),
        }
        raw_unmatched = sorted(window_open_ids - matched_open_ids)
        extra_matched = sorted(matched_open_ids - window_open_ids)
        window_by_id = {r["id"]: r for r in window_rows}
        unmatched, confirmation_detail = apply_business_confirmations(
            q, raw_unmatched, window_by_id, rows_by_id, confirmations
        )
        entry["business_confirmation"] = confirmation_detail
        entry["old_window"]["open_unmatched_raw"] = len(raw_unmatched)
        entry["old_window"]["open_unmatched"] = len(unmatched)
        entry["old_window"]["open_unmatched_ids_sample"] = unmatched[:50]
        entry["old_window"]["old_open_matched_outside_window"] = len(extra_matched)
        if confirmation_detail.get("enabled"):
            add_check("%s.business_confirmation" % q, True, "INFO",
                      "已按业务确认记录收窄旧未完成清单", confirmation_detail)
        add_check("%s.old_window_unmatched_open" % q, not unmatched, "P1",
                  "回追窗口内旧未完成行均被 DM 同键命中或已按业务确认处理（未处理者只列清单，不阻断）",
                  {"unmatched_count": len(unmatched), "raw_unmatched_count": len(raw_unmatched),
                   "confirmed_resolved_count": confirmation_detail.get("resolved", 0),
                   "sample_ids": unmatched[:20]})
        if extra_matched:
            add_check("%s.old_open_matched_outside_window" % q, True, "P1",
                      "DM 命中了窗口外旧未完成行（可能是结案补录，已纳入接管）",
                      {"count": len(extra_matched), "sample_ids": extra_matched[:20]})

        baseline = _legacy_scan(conn, q, wh_code, matched_open_ids)
        expected_dm_rows = existing_dm
        if dry is not None:
            expected_dm_rows += int(dry.get("inserted") or 0) + int(dry.get("taken_over") or 0)
        entry["legacy_baseline"] = baseline
        entry["expected_after"] = {
            "legacy_rows": baseline["untouched_count"],
            "legacy_sha256": baseline["untouched_sha256"],
            # 被冻结的旧终态行仍归 legacy；接管后的行 authority 改为 dm，新插入的行也为 dm。
            "dm_rows": expected_dm_rows,
        }
        queries[q] = entry

    status = "BLOCKED" if blockers else ("PASS_WITH_WARNINGS" if warnings else "PASS")
    report = {
        "version": M4_VERSION,
        "generated_at": now,
        "warehouse": {
            "code": wh.get("code"), "name": wh.get("name"), "schema": wh.get("schema_name"),
            "ds_id": wh.get("ds_id"), "branch_id": wh.get("branch_id"),
            "branch_name": wh.get("branch_name"), "enabled": wh.get("enabled"),
        },
        "window_start": ws,
        "window_end": we,
        "operator": operator,
        "note": note,
        "status": status,
        "blockers": blockers,
        "warnings": warnings,
        "checks": checks,
        "queries": queries,
        "extra": extra or {},
        "business_confirmations": {
            q: (queries.get(q) or {}).get("business_confirmation") for q in QUERY_ORDER
        },
    }
    return report


def _post_verify(conn, report):
    wh = report["warehouse"]["code"]
    out = {}
    all_ok = True
    for q in QUERY_ORDER:
        entry = report["queries"][q]
        expected = entry["expected_after"]
        scan = _legacy_scan(conn, q, wh, set())
        dm_count = conn.execute(
            "SELECT COUNT(*) AS c FROM %s WHERE warehouse_code=? AND authority='dm'" % QUERY_TABLES[q], (wh,)
        ).fetchone()["c"]
        legacy_ok = (
            scan["untouched_count"] == expected["legacy_rows"]
            and scan["untouched_sha256"] == expected["legacy_sha256"]
        )
        dm_ok = dm_count == expected["dm_rows"]
        out[q] = {
            "legacy_rows_after": scan["untouched_count"],
            "legacy_sha256_after": scan["untouched_sha256"],
            "dm_rows_after": dm_count,
            "expected_legacy_sha256": expected["legacy_sha256"],
            "expected_dm_rows": expected["dm_rows"],
            "legacy_untouched_ok": legacy_ok,
            "dm_rows_ok": dm_ok,
        }
        all_ok = all_ok and legacy_ok and dm_ok
    from backend.collect import ingest
    blocked = bool(ingest.legacy_wms_blocked(conn))
    return {
        "ok": bool(all_ok and blocked),
        "legacy_untouched_ok": all(v["legacy_untouched_ok"] for v in out.values()),
        "dm_rows_ok": all(v["dm_rows_ok"] for v in out.values()),
        "legacy_wms_blocked": blocked,
        "queries": out,
    }


def apply_cutover(conn, report, rows_by_query, manifests, operator="", note="",
                  backup_path=None, backup_sha256=None, mode="rehearsal"):
    """单事务执行切换并写入 dm_cutover_runs。任何校验失败都会回滚整个事务。"""
    if report.get("status") == "BLOCKED":
        raise CutoverError("预检为 BLOCKED，禁止切换")
    if not isinstance(manifests, dict):
        manifests = {m["code"]: m for m in manifests}
    wh = report["warehouse"]["code"]
    ws = report["window_start"]
    we = report["window_end"]
    started = db.now_str()
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO dm_cutover_runs(warehouse_code, window_start, window_end, status, mode, "
            "operator, note, preflight_json, backup_path, backup_sha256, started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (wh, ws, we, "running", mode, operator, note,
             json.dumps(report, ensure_ascii=False), backup_path, backup_sha256, started),
        )
        cutover_id = cur.lastrowid
        counts = {}
        for q in QUERY_ORDER:
            if q not in manifests:
                raise CutoverError("缺少 manifest：%s" % q)
            result = ledger.apply_dm_rows(
                conn, wh, q, rows_by_query.get(q) or [], manifests[q], now=started,
                dry_run=False, manage_transaction=False,
            )
            counts[q] = result
            if result.get("conflicts"):
                raise CutoverError("%s 接管出现键冲突，切换已回滚" % q)
            sim = report["queries"][q].get("simulation") or {}
            for key in ("incoming_rows", "inserted", "taken_over", "updated",
                        "frozen_legacy", "frozen_dm"):
                if int(result.get(key) or 0) != int(sim.get(key) or 0):
                    raise CutoverError("%s 接管计数与预检不一致（%s：实际 %s / 预检 %s），切换已回滚"
                                       % (q, key, result.get(key), sim.get(key)))
        verify = _post_verify(conn, report)
        if not verify.get("ok"):
            raise CutoverError("切换后校验失败，整个事务已回滚：%s" % json.dumps(verify, ensure_ascii=False))
        completed = db.now_str()
        conn.execute(
            "UPDATE dm_cutover_runs SET status='completed', counts_json=?, completed_at=? WHERE id=?",
            (json.dumps(counts, ensure_ascii=False), completed, cutover_id),
        )
    return {
        "cutover_id": cutover_id,
        "warehouse_code": wh,
        "status": "completed",
        "mode": mode,
        "started_at": started,
        "completed_at": completed,
        "counts": counts,
        "verify": verify,
    }


def ledger_fingerprint(conn):
    """全库两张账本表的只读指纹，用于回滚后核对恢复是否一致。"""
    out = {}
    for q in QUERY_ORDER:
        table = QUERY_TABLES[q]
        h = hashlib.sha256()
        total = 0
        for raw in conn.execute("SELECT * FROM %s ORDER BY id" % table):
            h.update(_canonical(dict(raw)).encode("utf-8"))
            h.update(b"\n")
            total += 1
        out[q] = {"rows": total, "sha256": h.hexdigest()}
    return out
