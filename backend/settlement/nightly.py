# -*- coding: utf-8 -*-
"""夜间结算批处理：业务日先退出 DM 取数窗口并静默，再结算；来源变化自动重算暂定仓日。

当前范围：结算（engine.SCOPE）→ 自动 finalize 当刻门禁全过的 provisional 仓日 →
自动清理（仅对 cold_archive_policy.enabled=1 且归档/盘外确认/行级门禁全部通过的仓日）。
导出与盘外确认仍是人工步骤；未确认的仓库清理策略保持 enabled=0，本线程不会删除任何行。

业务日策略（window_policy.py）：
  - 只有业务日 <= 今天-(最大生效取数窗口+缓冲天数) 才首次结算/自动重算；
  - 候选日期来源：已有 settle_state 的全部仓日 + [settle_since 或今天-settle_days, 昨天]
    内有来源行（发运/入库）的日期；settle_since 可阻止上线时追溯生成更早的历史 states；
  - 来源水位（source_watermark）自上次结算后未变化且最新 run done 的 settled 仓日：跳过，
    不再每晚制造无意义的新 revision；
  - 来源水位最后更新时间距今 < settle_quiet_minutes：不结算/不重算；
  - finalized 仓日绝不自动覆盖；其水位与定稿 run 留存的 source_watermark 不同时只告警。

配置（meta，均可缺省）：
  settle_enabled  默认 '1'；设 '0' 关闭夜间批处理
  settle_start    默认 '01:30'（服务器本地时间；生产主机为北京时间 +08:00）
  settle_end      默认 '08:05'（与发运取数窗口起点一致）
  settle_days     默认 7（新日期回溯范围；已有 settle_state 的仓日不受该范围限制）
  settle_since    可选 YYYY-MM-DD；新日期不早于该日（已有状态仍会检查）
  settle_window_buffer_days 默认 1；业务日还需在最大取数窗口之外多等的天数
  settle_lag_days 可选正整数；显式指定业务日最小年龄，覆盖“最大窗口+缓冲”
  settle_quiet_minutes 默认 120；来源最后更新时间（各查询取最大）距今至少多久才结算
  settle_auto_finalize 默认 '1'；设 '0' 关闭夜间自动 finalize（只结算不 finalize）
  settle_finalize_start 默认 '02:00'；到点后每晚只自动 finalize 一次（动态对账较重，避免每分钟空转）
  settle_auto_cleanup  默认 '1'；设 '0' 关闭夜间自动清理调用（策略未启用的仓仍然不删）
  settle_warehouses  默认空（全部启用仓）；逗号分隔的仓编码清单（如 'WMWHSE1'），
                     同时限定夜间自动结算、自动 finalize 与自动清理的范围；
                     手动 CLI 结算不受影响

幂等：同一晚（>= 当日 settle_start）对同一 (仓, 日) 只自动尝试一次：
  - latest run 的 started_at >= 当晚 settle_start → 跳过（无论 done/failed）
  - 已 finalized → 跳过（需人工 reopen 后下一晚/手动再算）
  - 源数据没有任何行且从未结算过 → 跳过（不给 16 仓 × N 天空造 pending）
  手动 CLI 结算不受此限制（触发新 revision，受 ledger 的 running/finalized 不变量约束）。
"""
import datetime
import json
import os
import time
import traceback

from backend.core import db
from backend.settlement import engine, ledger, source_watermark, window_policy

DEFAULT_START = "01:30"
DEFAULT_END = "08:05"
DEFAULT_DAYS = 7
DEFAULT_FINALIZE_START = "02:00"
LOCK_STALE_SECONDS = 300


def _meta(conn, key, default=None):
    try:
        value = db.get_meta(conn, key)
    except Exception:
        value = None
    return default if value is None or str(value).strip() == "" else str(value).strip()


def _parse_hm(text, default):
    value = str(text or default)
    try:
        hh, mm = value.split(":")[:2]
        hh, mm = int(hh), int(mm)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return datetime.time(hh, mm)
    except (TypeError, ValueError):
        pass
    return _parse_hm(default, default)


def _enabled(conn):
    return _meta(conn, "settle_enabled", "1").lower() not in ("0", "false", "off", "no")


def _flag(conn, key, default="1"):
    return _meta(conn, key, default).lower() not in ("0", "false", "off", "no")


def _configured_warehouses(conn):
    """夜间自动范围；缺省/空返回 None（不额外限制），否则返回规范化后的仓编码清单。"""
    raw = _meta(conn, "settle_warehouses", "")
    if not raw:
        return None
    codes = []
    seen = set()
    for part in raw.replace("，", ",").split(","):
        code = part.strip().upper()
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def _main_db_file(conn):
    """当前连接实际指向的 main 库文件；测试临时库/生产库各不相同，避免清理连错库。"""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if str(row[1]) == "main":
                return row[2] or None
    except Exception:
        pass
    return None


def _auto_finalize(conn, operator, now, today, warehouses=None):
    """对范围内的 settled 仓日重新评估当刻 finalize 门禁；通过的才 finalize，不通过的留待下轮。"""
    out = {"finalized": 0, "blocked": 0, "errors": 0, "items": []}
    sql = "SELECT warehouse_code, biz_date FROM settle_state WHERE status='settled'"
    params = []
    if warehouses is not None:
        warehouses = sorted(set(warehouses))
        if not warehouses:
            return out
        sql += " AND warehouse_code IN (%s)" % ",".join("?" for _ in warehouses)
        params.extend(warehouses)
    rows = conn.execute(sql + " ORDER BY biz_date, warehouse_code", params).fetchall()
    for row in rows:
        wh, d = row[0], row[1]
        try:
            blockers = engine.finalize_blockers(conn, wh, d, today=today, now=now)
            if blockers:
                out["blocked"] += 1
                continue
            engine.finalize_checked(
                conn, wh, d, operator=operator, today=today,
                now=now.strftime("%Y-%m-%d %H:%M:%S"),
            )
            out["finalized"] += 1
            out["items"].append({"warehouse": wh, "date": d, "ok": True, "action": "finalized"})
        except Exception as exc:  # noqa: BLE001
            out["errors"] += 1
            out["items"].append({
                "warehouse": wh, "date": d, "ok": False,
                "error": "%s: %s" % (type(exc).__name__, exc),
            })
    return out


def _auto_cleanup(conn, operator, today, now, warehouses=None):
    """调用 M5 清理；策略默认全部关闭，只有显式 enabled=1 且全部门禁通过的仓日才会真删。"""
    out = {"ran": False, "deleted": 0, "warehouses": [], "error": None}
    if not _flag(conn, "settle_auto_cleanup", "1"):
        return out
    path = _main_db_file(conn)
    if not path:
        return out
    try:
        from tools.cold_archive import cleanup as cleanup_mod
        try:
            enabled = [r[0] for r in conn.execute(
                "SELECT warehouse_code FROM cold_archive_policy WHERE enabled=1 ORDER BY warehouse_code"
            ).fetchall()]
        except Exception:
            enabled = []
        if warehouses is not None:
            allowed = set(warehouses)
            enabled = [code for code in enabled if code in allowed]
        whs = []
        for code in enabled:
            report = cleanup_mod.cleanup_days(
                path, warehouse_code=code, table=None, today=today.isoformat(),
                apply=True, by=operator or "nightly",
                now=now.strftime("%Y-%m-%d %H:%M:%S"),
            )
            for w in report.get("warehouses") or []:
                deleted = sum(int(t.get("deleted") or 0) for t in w.get("tables") or [])
                whs.append({"warehouse": w.get("warehouse_code"), "deleted": deleted})
                out["deleted"] += deleted
        out["ran"] = True
        out["warehouses"] = whs
    except Exception as exc:  # noqa: BLE001
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
    return out


def _acquire_lock(path):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(fd, str(os.getpid()).encode("ascii", "ignore"))
        finally:
            os.close(fd)
        return True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(path) > LOCK_STALE_SECONDS:
                os.remove(path)
                return _acquire_lock(path)
        except OSError:
            pass
        return False


def _release_lock(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _warehouses(conn):
    configured = _configured_warehouses(conn)
    codes = None
    try:
        rows = conn.execute(
            "SELECT code FROM wh_warehouse WHERE COALESCE(enabled,1)=1 ORDER BY COALESCE(priority,999), code"
        ).fetchall()
        codes = [r[0] for r in rows if r[0]]
    except Exception:
        pass
    if configured is not None:
        if codes is None:
            return configured
        allowed = set(codes)
        return [code for code in configured if code in allowed]
    if codes:
        return codes
    try:
        rows = conn.execute("SELECT DISTINCT warehouse_code FROM inbound_lines WHERE warehouse_code IS NOT NULL ORDER BY warehouse_code").fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def _finalized_alerts(conn, warehouses, now):
    """检查 finalized 仓日的来源水位；变化只告警并记 meta 去重，绝不改状态/fact。"""
    out = {"alerts": [], "new": 0, "missing_watermark": 0, "errors": 0}
    try:
        rows = conn.execute(
            "SELECT warehouse_code, biz_date, finalized_at, finalized_by FROM settle_state "
            "WHERE status='finalized' ORDER BY warehouse_code, biz_date"
        ).fetchall()
    except Exception:
        return out
    allowed = set(warehouses or [])
    seen_raw = _meta(conn, "settle_finalized_alert_seen", "")
    try:
        seen = json.loads(seen_raw) if seen_raw else {}
    except (TypeError, ValueError):
        seen = {}
    if not isinstance(seen, dict):
        seen = {}
    current_seen = {}
    for row in rows:
        wh, d = row[0], row[1]
        if wh not in allowed:
            continue
        last = ledger.latest_settle_run(conn, wh, d)
        stored = source_watermark.from_text((last or {}).get("source_watermark"))
        if not stored:
            # 部署此功能之前的历史 finalized run 没有水位；没有基线就只计数，不猜测变化。
            out["missing_watermark"] += 1
            continue
        try:
            wm = source_watermark.collect(conn, wh, d)
        except Exception:
            out["errors"] += 1
            continue
        if source_watermark.same(stored, wm):
            continue
        key = "%s|%s" % (wh, d)
        signature = source_watermark.to_text(wm)
        current_seen[key] = signature
        changed = [k for k in source_watermark.SOURCE_KEYS if stored.get(k) != wm.get(k)]
        item = {
            "warehouse": wh, "biz_date": d, "type": "finalized_source_changed",
            "changed_sources": changed,
            "stored_last": {k: (stored.get(k) or {}).get("last") for k in source_watermark.SOURCE_KEYS},
            "current_last": {k: (wm.get(k) or {}).get("last") for k in source_watermark.SOURCE_KEYS},
            "finalized_at": row[2], "finalized_by": row[3],
            "is_new": seen.get(key) != signature,
        }
        if item["is_new"]:
            out["new"] += 1
        out["alerts"].append(item)
    if current_seen != seen:
        try:
            db.set_meta(conn, "settle_finalized_alert_seen",
                        json.dumps(current_seen, ensure_ascii=False, sort_keys=True))
        except Exception:
            pass
    return out


def nightly_tick(conn, now=None, operator="nightly", trigger="nightly", lock_path=None, max_runs=48):
    """尝试执行一轮夜间批处理；返回摘要 dict（结算、finalize、清理、告警各自计数）。"""
    if not _enabled(conn):
        return {"ran": False, "reason": "disabled", "settled": 0, "failed": 0, "skipped": {}, "runs": []}
    now = now or datetime.datetime.now()
    start = _parse_hm(_meta(conn, "settle_start", DEFAULT_START), DEFAULT_START)
    end = _parse_hm(_meta(conn, "settle_end", DEFAULT_END), DEFAULT_END)
    t = now.time()
    if not (start <= t < end):
        return {"ran": False, "reason": "outside_window", "settled": 0, "failed": 0, "skipped": {}, "runs": []}
    path = lock_path or os.path.join(db.DATA_DIR, "settle_nightly.lock")
    if not _acquire_lock(path):
        return {"ran": False, "reason": "locked", "settled": 0, "failed": 0, "skipped": {}, "runs": []}
    skipped = {
        "finalized": 0, "no_data": 0, "attempted_tonight": 0, "locked_run": 0, "errors": 0,
        "not_due": 0, "source_not_quiet": 0, "invalid_timestamp": 0, "unchanged": 0,
        "watermark_error": 0,
    }
    runs = []
    settled = failed = 0
    today = now.date()
    batch_start = datetime.datetime.combine(today, start).strftime("%Y-%m-%d %H:%M:%S")
    configured = _configured_warehouses(conn)
    warehouses = _warehouses(conn)
    scope_codes = set(warehouses) if configured is not None else None
    policies = {}
    try:
        for wh in warehouses:
            policy = window_policy.resolve_policy(conn, wh, now)
            policies[wh] = policy
            try:
                existing = [r[0] for r in conn.execute(
                    "SELECT biz_date FROM settle_state WHERE warehouse_code=?", (wh,)
                ).fetchall() if r[0]]
            except Exception:
                existing = []
            dates = set(existing)
            try:
                cur = datetime.datetime.strptime(policy["source_start"], "%Y-%m-%d").date()
                end_day = today - datetime.timedelta(days=1)
                while cur <= end_day:
                    dates.add(cur.isoformat())
                    cur += datetime.timedelta(days=1)
            except (TypeError, ValueError):
                pass
            # 老账先处理：避免每晚 max_runs 被较新的仓日占满，旧 pending/settled 一直追不上。
            for d in sorted(dates):
                if len(runs) >= max(1, int(max_runs)):
                    break
                state = ledger.get_settle_state(conn, wh, d)
                if state and state.get("status") == "finalized":
                    skipped["finalized"] += 1
                    continue
                if d > policy["eligible_before"]:
                    skipped["not_due"] += 1
                    continue
                raw_count = int(conn.execute(
                    "SELECT COUNT(*) FROM inbound_lines WHERE warehouse_code=? AND (recv_date=? OR put_date=?)",
                    (wh, d, d),
                ).fetchone()[0] or 0)
                ship_count = int(conn.execute(
                    "SELECT COUNT(*) FROM ship_lines WHERE warehouse_code=? AND biz_date=?",
                    (wh, d),
                ).fetchone()[0] or 0)
                if raw_count == 0 and ship_count == 0 and not state:
                    skipped["no_data"] += 1
                    continue
                last = ledger.latest_settle_run(conn, wh, d)
                if last and (last.get("started_at") or "") >= batch_start:
                    skipped["attempted_tonight"] += 1
                    continue
                try:
                    wm = source_watermark.collect(conn, wh, d)
                except Exception:
                    skipped["watermark_error"] += 1
                    continue
                quiet = window_policy.quiet_status(wm, now, policy["quiet_minutes"])
                if not quiet["ok"]:
                    reason = quiet.get("reason") or "source_not_quiet"
                    skipped[reason] = skipped.get(reason, 0) + 1
                    continue
                # 只有“当前状态是 settled + 最新 run done”才按水位未变跳过；
                # pending/reopened 即使来源没变也必须算；settled 但最新 run failed 要重试。
                if (state and state.get("status") == "settled"
                        and last and last.get("status") == "done"):
                    stored = source_watermark.from_text(last.get("source_watermark"))
                    if stored is not None and source_watermark.same(stored, wm):
                        skipped["unchanged"] += 1
                        continue
                try:
                    res = engine.run_settle(conn, wh, d, trigger=trigger, operator=operator,
                                            now=now.strftime("%Y-%m-%d %H:%M:%S"))
                except ledger.SettlementError as exc:
                    if "running" in str(exc):
                        skipped["locked_run"] += 1
                    else:
                        skipped["errors"] += 1
                    continue
                except Exception as exc:  # noqa: BLE001
                    skipped["errors"] += 1
                    runs.append({"warehouse": wh, "date": d, "ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})
                    continue
                if res.get("ok"):
                    settled += 1
                else:
                    failed += 1
                runs.append({
                    "warehouse": wh, "date": d, "ok": bool(res.get("ok")),
                    "revision": (res.get("run") or {}).get("revision"),
                    "status": (res.get("run") or {}).get("status"),
                    "error": res.get("error"),
                })
        finalize = {"finalized": 0, "blocked": 0, "errors": 0, "items": []}
        fin_start = _parse_hm(_meta(conn, "settle_finalize_start", DEFAULT_FINALIZE_START), DEFAULT_FINALIZE_START)
        fin_night = _meta(conn, "settle_auto_finalize_night", "")
        if (_flag(conn, "settle_auto_finalize", "1") and t >= fin_start
                and fin_night != today.isoformat()):
            finalize = _auto_finalize(conn, operator, now, today, warehouses=scope_codes)
            db.set_meta(conn, "settle_auto_finalize_night", today.isoformat())
        cleanup = _auto_cleanup(conn, operator, today, now, warehouses=scope_codes)
        alert_out = _finalized_alerts(conn, warehouses, now)
        return {"ran": True, "date": today.isoformat(), "window": "%s-%s" % (start.strftime("%H:%M"), end.strftime("%H:%M")),
                "settled": settled, "failed": failed, "skipped": skipped, "runs": runs,
                "finalize": finalize, "cleanup": cleanup,
                "alerts": alert_out["alerts"], "new_alerts": alert_out["new"],
                "alerts_meta": {"missing_watermark": alert_out["missing_watermark"],
                                "errors": alert_out["errors"]},
                "policies": policies}
    finally:
        _release_lock(path)


def nightly_loop(interval=60.0):
    """生产 server 的后台线程：每分钟尝试一次夜间批处理（窗口外/已处理会立即返回）。"""
    conn = None
    while True:
        try:
            if conn is None:
                conn = db.connect()
            res = nightly_tick(conn)
            fin = res.get("finalize") or {}
            cln = res.get("cleanup") or {}
            if res.get("ran") and (res.get("settled") or res.get("failed") or (res.get("skipped") or {}).get("errors")
                                   or fin.get("finalized") or fin.get("errors") or cln.get("deleted") or cln.get("error")
                                   or res.get("new_alerts") or (res.get("alerts_meta") or {}).get("errors")):
                db.log("夜间结算：%s" % _brief(res))
        except Exception:  # noqa: BLE001
            try:
                db.log("夜间结算线程异常\n%s" % traceback.format_exc())
            except Exception:
                pass
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            conn = None
        time.sleep(interval)


def _brief(res):
    fin = res.get("finalize") or {}
    cln = res.get("cleanup") or {}
    meta = res.get("alerts_meta") or {}
    return ("date=%s window=%s settled=%s failed=%s skipped=%s finalized=%s finalize_blocked=%s "
            "cleanup_deleted=%s new_alerts=%s alerts_errors=%s") % (
        res.get("date"), res.get("window"), res.get("settled"), res.get("failed"),
        ",".join("%s:%s" % (k, v) for k, v in sorted((res.get("skipped") or {}).items())),
        fin.get("finalized"), fin.get("blocked"), cln.get("deleted"),
        res.get("new_alerts"), meta.get("errors"),
    )
