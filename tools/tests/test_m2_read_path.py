# -*- coding: utf-8 -*-
"""M2 读路径回归：按仓版本、SSE 作用域、快照重算窗口、空快照不覆盖。"""
import os
import shutil
import sys
import tempfile
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db
from backend.core import cache  # noqa: F401
from backend.domain import rules
from backend.archives import archive, labor_archive
from api.runtime import Hub
from api.runtime import ApiError


def main():
    passed = failed = 0

    def check(name, cond, detail=None):
        nonlocal passed, failed
        if cond:
            passed += 1
            print("OK   " + name)
        else:
            failed += 1
            print("FAIL " + name + " :: " + repr(detail))

    base_tmp = os.path.join(ROOT, ".tmp", "ops")
    os.makedirs(base_tmp, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="wa_m2_", dir=base_tmp)
    old_path = db.DB_PATH
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        conn = db.init_db()
        check("data_versions 回填 global 与仓",
              db.get_version(conn) == 1 and db.get_version(conn, "warehouse:WMWHSE1") == 1,
              db.warehouse_versions(conn))
        other = "warehouse:WMWHSE2"
        v_other = db.get_version(conn, other)
        db.bump_version(conn, ["warehouse:WMWHSE1"])
        check("scoped bump 只推进目标仓",
              db.get_version(conn, "warehouse:WMWHSE1") == 2 and db.get_version(conn, other) == v_other,
              (db.get_version(conn, "warehouse:WMWHSE1"), db.get_version(conn, other)))
        check("scoped bump 同时推进全局版本（旧缓存键不串值）", db.get_version(conn) == 2, db.get_version(conn))
        db.bump_version(conn)
        check("无参 bump 只推进 global 行，不动仓版本",
              db.get_version(conn) == 3 and db.get_version(conn, "warehouse:WMWHSE1") == 2,
              (db.get_version(conn), db.get_version(conn, "warehouse:WMWHSE1")))
        check("warehouse_versions 返回全部仓",
              db.warehouse_versions(conn).get("WMWHSE1") == 2 and "WMWHSE10" in db.warehouse_versions(conn),
              db.warehouse_versions(conn))

        hub = Hub()
        # 生产 Hub 会按 MIN_INTERVAL 合并并随机错峰投递；这里只验证广播载荷，
        # 关闭节流与错峰，避免队列断言依赖后台定时器。
        hub.MIN_INTERVAL = 0.0
        hub.SPREAD = 0.0
        q = hub.register()
        hub.broadcast(5, "warehouse:WMWHSE1")
        item = q.get_nowait()
        check("SSE 广播带 scope/version", item == {"version": 5, "scope": "warehouse:WMWHSE1"}, item)
        hub.broadcast(6)
        item = q.get_nowait()
        check("SSE 默认 global", item == {"version": 6, "scope": "global"}, item)
        hub.unregister(q)

        today = date.today()
        old_day = (today - timedelta(days=100)).isoformat()
        recent = (today - timedelta(days=1)).isoformat()
        for d, w in ((old_day, "OLD-W"), (recent, "NEW-W")):
            conn.execute("INSERT INTO wave_registry(biz_date, wave_no) VALUES(?,?)", (d, w))
        refreshed = rules.rebuild_snapshots(conn)
        check("rebuild_snapshots 只重算窗口内日期", refreshed == [recent], refreshed)
        rows = {r["biz_date"] for r in conn.execute("SELECT biz_date FROM daily_snapshot")}
        check("旧日期快照未被重算", old_day not in rows and recent in rows, rows)

        # finalized 仓日受旧快照保护；settled/pending 等非 finalized 仓日不阻止刷新。
        finalized_day = (today - timedelta(days=2)).isoformat()
        conn.execute("INSERT INTO wave_registry(biz_date, wave_no) VALUES(?,?)", (finalized_day, "FIN-W"))
        conn.execute(
            "INSERT INTO settle_state(warehouse_code, biz_date, current_revision, status, finalized_at, updated_at) "
            "VALUES(?,?,?,?,?,?)",
            ("WMWHSE1", finalized_day, 1, "finalized", "2026-12-30 02:00:00", "2026-12-30 02:00:00"),
        )
        conn.commit()
        check("_settled_snapshot_dates 只认 finalized 状态",
              rules._settled_snapshot_dates(conn) == {finalized_day},
              rules._settled_snapshot_dates(conn))
        refreshed2 = rules.rebuild_snapshots(conn)
        check("已定稿仓日快照不被重算、未定稿仓日照常刷新",
              finalized_day not in refreshed2 and recent in refreshed2, refreshed2)

        # 空结果绝不覆盖已有存档
        a = archive.snapshot(conn, recent, None, force=True)
        b = labor_archive.snapshot(conn, recent, None, force=True)
        check("空结果不覆盖订单存档", a.get("ok") is False and a.get("reason") == "empty", a)
        check("空结果不覆盖人效存档", b.get("ok") is False and b.get("reason") == "empty", b)
        # 已有内容 + 强制重算但取数为空：原行保留
        conn.execute("INSERT INTO daily_archive(biz_date, seq, group_no, lines) VALUES(?,?,?,?)",
                     (recent, 1, "G-1", 5))
        conn.execute("INSERT INTO labor_archive(biz_date, person, role, rows) VALUES(?,?,?,?)",
                     (recent, "张三", "pick", 3))
        conn.commit()
        a2 = archive.snapshot(conn, recent, None, force=True)
        b2 = labor_archive.snapshot(conn, recent, None, force=True)
        check("强制重算为空不删除原存档",
              a2.get("reason") == "empty" and b2.get("reason") == "empty"
              and conn.execute("SELECT COUNT(*) c FROM daily_archive WHERE biz_date=?", (recent,)).fetchone()["c"] == 1
              and conn.execute("SELECT COUNT(*) c FROM labor_archive WHERE biz_date=?", (recent,)).fetchone()["c"] == 1,
              (a2, b2))

        # ---- POST /api/widgets/batch：一次返回多项，单项失败不影响整屏 ----
        from api.dashboard_mixin import DashboardMixin

        class FakeApi:
            _widget_calc = DashboardMixin._widget_calc
            api_widgets_batch = DashboardMixin.api_widgets_batch

            def __init__(self, conn):
                self.conn = conn
                self.user = {"id": 1, "name": "tester"}
                self.perms = {"widget.text", "widget.bar"}
                self.body = None
                self.output = None

            def read_json(self):
                return self.body

            def require(self, *perms):
                if not any(p in self.perms for p in perms):
                    raise ApiError(403, "无权限")

            def form_amount_guard(self, spec):
                return spec

            def with_amount(self):
                return True

            def json_out(self, payload):
                self.output = payload

        api = FakeApi(conn)
        api.body = {"items": [
            {"widget_type": "text", "text": "你好"},
            {"widget_type": "nope"},
            "bad",
        ]}
        api.api_widgets_batch(None, {})
        out = api.output["items"]
        check("batch 按顺序返回文本组件结果",
              len(out) == 3 and out[0]["index"] == 0 and out[0]["data"] == {"kind": "text", "text": "你好"},
              out)
        check("batch 单项错误只标记该项",
              "error" in out[1] and "error" in out[2] and out[1]["index"] == 1 and out[2]["index"] == 2, out)
        api.body = {"items": []}
        try:
            api.api_widgets_batch(None, {})
            check("batch 空 items 拒绝", False, "no error")
        except ApiError as exc:
            check("batch 空 items 拒绝", exc.status == 400, exc.message)
        api.body = {"items": [{"widget_type": "text", "text": "x"}] * 41}
        try:
            api.api_widgets_batch(None, {})
            check("batch 超过 40 项拒绝", False, "no error")
        except ApiError as exc:
            check("batch 超过 40 项拒绝", exc.status == 400, exc.message)
        print("PASSED=%d FAILED=%d" % (passed, failed))
        return 0 if failed == 0 else 1
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH = old_path
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
