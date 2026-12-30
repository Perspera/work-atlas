# -*- coding: utf-8 -*-
"""夜间结算批处理（施工版 §6.2）：T+1、取数窗口之外、逐仓串行、单实例锁。

当前范围：结算（engine.SCOPE）→ 自动 finalize 当刻门禁全过的 provisional 仓日 →
自动清理（仅对 cold_archive_policy.enabled=1 且归档/盘外确认/行级门禁全部通过的仓日）。
导出与盘外确认仍是人工步骤；未确认的仓库清理策略保持 enabled=0，本线程不会删除任何行。

配置（meta，均可缺省）：
  settle_enabled  默认 '1'；设 '0' 关闭夜间批处理
  settle_start    默认 '01:30'（服务器本地时间；生产主机为北京时间 +08:00）
  settle_end      默认 '08:05'（与发运取数窗口起点一致）
  settle_days     默认 7（结算最近 N 个未 finalized 的日子：昨天起往前 N 天）
  settle_auto_finalize 默认 '1'；设 '0' 关闭夜间自动 finalize（只结算不 finalize）
  settle_finalize_start 默认 '02:00'；到点后每晚只自动 finalize 一次（动态对账较重，避免每分钟空转）
  settle_auto_cleanup  默认 '1'；设 '0' 关闭夜间自动清理调用（策略未启用的仓仍然不删）

幂等：同一晚（>= 当日 settle_start）对同一 (仓, 日) 只自动尝试一次：
  - latest run 的 started_at >= 当晚 settle_start → 跳过（无论 done/failed）
  - 已 finalized → 跳过（需人工 reopen 后下一晚/手动再算）
  - 源数据没有任何行且从未结算过 → 跳过（不给 16 仓 × N 天空造 pending）
  手动 CLI 结算不受此限制（触发新 revision，受 ledger 的 running/finalized 不变量约束）。
"""
import datetime
import os
import time
import traceback

from backend.core import db
from backend.settlement import engine, ledger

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


def _main_db_file(conn):
    """当前连接实际指向的 main 库文件；测试临时库/生产库各不相同，避免清理连错库。"""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if str(row[1]) == "main":
                return row[2] or None
    except Exception:
        pass
    return None


def _auto_finalize(conn, operator, now, today):
    """对所有 settled 仓日重新评估当刻 finalize 门禁；通过的才 finalize，不通过的留待下轮。"""
    out = {"finalized": 0, "blocked": 0, "errors": 0, "items": []}
    rows = conn.execute(
        "SELECT warehouse_code, biz_date FROM settle_state WHERE status='settled' "
        "ORDER BY biz_date, warehouse_code"
    ).fetchall()
    for row in rows:
        wh, d = row[0], row[1]
        try:
            blockers = engine.finalize_blockers(conn, wh, d, today=today)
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


def _auto_cleanup(conn, operator, today, now):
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
    try:
        rows = conn.execute(
            "SELECT code FROM wh_warehouse WHERE COALESCE(enabled,1)=1 ORDER BY COALESCE(priority,999), code"
        ).fetchall()
        codes = [r[0] for r in rows if r[0]]
        if codes:
            return codes
    except Exception:
        pass
    try:
        rows = conn.execute("SELECT DISTINCT warehouse_code FROM inbound_lines WHERE warehouse_code IS NOT NULL ORDER BY warehouse_code").fetchall()
        return [r[0] for r in rows if r[0]]
    except Exception:
        return []


def nightly_tick(conn, now=None, operator="nightly", trigger="nightly", lock_path=None, max_runs=48):
    """尝试执行一轮夜间批处理；返回摘要 dict（结算、finalize、清理各自计数）。"""
    if not _enabled(conn):
        return {"ran": False, "reason": "disabled", "settled": 0, "failed": 0, "skipped": {}, "runs": []}
    now = now or datetime.datetime.now()
    start = _parse_hm(_meta(conn, "settle_start", DEFAULT_START), DEFAULT_START)
    end = _parse_hm(_meta(conn, "settle_end", DEFAULT_END), DEFAULT_END)
    t = now.time()
    if not (start <= t < end):
        return {"ran": False, "reason": "outside_window", "settled": 0, "failed": 0, "skipped": {}, "runs": []}
    try:
        days = int(_meta(conn, "settle_days", str(DEFAULT_DAYS)))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    days = max(1, min(days, 31))
    path = lock_path or os.path.join(db.DATA_DIR, "settle_nightly.lock")
    if not _acquire_lock(path):
        return {"ran": False, "reason": "locked", "settled": 0, "failed": 0, "skipped": {}, "runs": []}
    skipped = {"finalized": 0, "no_data": 0, "attempted_tonight": 0, "locked_run": 0, "errors": 0}
    runs = []
    settled = failed = 0
    today = now.date()
    batch_start = datetime.datetime.combine(today, start).strftime("%Y-%m-%d %H:%M:%S")
    dates = [(today - datetime.timedelta(days=i)).isoformat() for i in range(1, days + 1)]
    try:
        for wh in _warehouses(conn):
            for d in dates:
                if len(runs) >= max(1, int(max_runs)):
                    break
                state = ledger.get_settle_state(conn, wh, d)
                if state and state.get("status") == "finalized":
                    skipped["finalized"] += 1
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
                    res = engine.run_settle(conn, wh, d, trigger=trigger, operator=operator)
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
            finalize = _auto_finalize(conn, operator, now, today)
            db.set_meta(conn, "settle_auto_finalize_night", today.isoformat())
        cleanup = _auto_cleanup(conn, operator, today, now)
        return {"ran": True, "date": today.isoformat(), "window": "%s-%s" % (start.strftime("%H:%M"), end.strftime("%H:%M")),
                "settled": settled, "failed": failed, "skipped": skipped, "runs": runs,
                "finalize": finalize, "cleanup": cleanup}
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
                                   or fin.get("finalized") or fin.get("errors") or cln.get("deleted") or cln.get("error")):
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
    return "date=%s window=%s settled=%s failed=%s skipped=%s finalized=%s finalize_blocked=%s cleanup_deleted=%s" % (
        res.get("date"), res.get("window"), res.get("settled"), res.get("failed"),
        ",".join("%s:%s" % (k, v) for k, v in sorted((res.get("skipped") or {}).items())),
        fin.get("finalized"), fin.get("blocked"), cln.get("deleted"),
    )
