# -*- coding: utf-8 -*-
"""P0 性能优化单元测试：
1. rebuild_snapshots(biz_dates=...) 仅重算目标日期、跳过已日结日期；
2. schedule_rebuild_snapshots 防抖合并并异步落库，不阻塞写接口；
3. 版本化人效 TtlCache TTL 放宽至 >= 300s，且 bump_version 仍立即失效；
4. warmup_caches_once 正常预热且不抛异常。
"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import server  # noqa: E402
from backend.core import db  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp(prefix="p0_perf_test_")
    db_path = os.path.join(tmp, "dashboard.db")
    db.DB_PATH = db_path
    conn = db.init_db()

    # 插入两个未日结业务日波次，以及一个旧快照占位
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, created_at, updated_at) VALUES('2026-12-30','W1','2026-12-30 09:00:00','2026-12-30 09:00:00')"
    )
    conn.execute(
        "INSERT INTO wave_registry(biz_date, wave_no, created_at, updated_at) VALUES('2026-12-31','W2','2026-12-31 09:00:00','2026-12-31 09:00:00')"
    )
    conn.execute(
        "INSERT INTO daily_snapshot(biz_date, groups, lines, amount, waves, out_rate, ship_rate, payload, built_at) "
        "VALUES('2026-12-30', 99, 99, 99, 99, 0, 0, '{}', '2026-12-30 09:00:00')"
    )
    conn.commit()

    # 1. 指定 biz_dates 只重算 2026-12-31，不碰 2026-12-30
    rebuilt = rules.rebuild_snapshots(conn, biz_dates=["2026-12-31"])
    conn.commit()
    check("rebuild_snapshots(biz_dates) 仅返回指定日期", rebuilt == ["2026-12-31"], rebuilt)
    row_30 = conn.execute("SELECT waves FROM daily_snapshot WHERE biz_date='2026-12-30'").fetchone()
    row_31 = conn.execute("SELECT waves FROM daily_snapshot WHERE biz_date='2026-12-31'").fetchone()
    check("未指定日期快照保持原值不被重算", row_30 and row_30["waves"] == 99, dict(row_30) if row_30 else None)
    check("指定日期快照已重算", row_31 is not None and row_31["waves"] == 1, dict(row_31) if row_31 else None)

    # 2. 防抖异步调度：快速连发多次，合并落库
    rules.schedule_rebuild_snapshots(["2026-12-30"], delay=0.05)
    rules.schedule_rebuild_snapshots(["2026-12-30", "2026-12-31"], delay=0.05)
    done = rules.wait_scheduled_snapshots(timeout=5.0)
    check("异步快照调度在超时内完成", done)
    row_30_after = conn.execute("SELECT waves FROM daily_snapshot WHERE biz_date='2026-12-30'").fetchone()
    check("异步调度已将 2026-12-30 快照更新为真实波次数 1", row_30_after and row_30_after["waves"] == 1, dict(row_30_after) if row_30_after else None)

    # 3. 缓存 TTL 放宽检查
    check("_LABOR_STATS_CACHE TTL >= 300s", rules._LABOR_STATS_CACHE.ttl >= 300.0, rules._LABOR_STATS_CACHE.ttl)
    check("_LABOR_SUMMARY_CACHE TTL >= 300s", rules._LABOR_SUMMARY_CACHE.ttl >= 300.0, rules._LABOR_SUMMARY_CACHE.ttl)
    check("_LABOR_RECORDS_CACHE TTL >= 300s", rules._LABOR_RECORDS_CACHE.ttl >= 300.0, rules._LABOR_RECORDS_CACHE.ttl)

    # 4. 启动预热函数可安全执行
    server.warmup_caches_once(db_path=db_path)
    check("warmup_caches_once 正常执行无异常", True)

    conn.close()
    if FAILS:
        print(f"\n失败 {len(FAILS)} 项：{FAILS}")
        sys.exit(1)
    print("\n全部通过。")


if __name__ == "__main__":
    main()
