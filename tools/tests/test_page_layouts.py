# -*- coding: utf-8 -*-
"""看板布局 v12 迁移测试：只给公共「人工作业量 / 汇总」页追加缺失组件并合并指标。

在临时库副本上运行，不碰 data/dashboard.db。
"""
import json
import os
import sqlite3
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.core import templates  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def find_widget(layout, widget_id):
    for item in layout.get("widgets") or []:
        if isinstance(item, dict) and item.get("id") == widget_id:
            return item
    return None


def main():
    scratch = os.path.join(BASE, ".scratch")
    os.makedirs(scratch, exist_ok=True)
    real_db = os.path.join(BASE, "data", "dashboard.db")
    tmp_path = os.path.join(scratch, "test_page_layouts_%s.db" % os.getpid())
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
    src = sqlite3.connect("file:%s?mode=ro" % real_db.replace("\\", "/"), uri=True)
    dst = sqlite3.connect(tmp_path)
    src.backup(dst)
    dst.close()
    src.close()

    db.DB_PATH = tmp_path
    db.DATA_DIR = os.path.dirname(tmp_path)
    db._local.conn = None
    conn = db.init_db()

    from api import startup  # noqa: E402

    try:
        # 造一份「旧布局」：公共实时页只有 6 个 KPI、表格缺指标；公共汇总页只有旧 period 指标。
        for page_key in ("labor", "labor_summary"):
            conn.execute("DELETE FROM dashboards WHERE page_key=? AND owner_user_id IS NULL", (page_key,))
        labor_widgets = [
            json.loads(json.dumps(w)) for w in templates.PAGE_LABOR
            if w["id"] not in ("pg-lb-receive-amount", "pg-lb-putaway-amount")
        ]
        for item in labor_widgets:
            if item["id"] == "pg-lb-table":
                item["spec"] = dict(item["spec"])
                item["spec"]["metrics"] = ["pick_rows", "pick_hours", "pick_rate"]
        conn.execute(
            "INSERT INTO dashboards(name, page_key, owner_user_id, layout_json, version, updated_at)"
            " VALUES('人工作业量','labor',NULL,?,3,'2026-11-01 00:00:00')",
            (json.dumps({"widgets": labor_widgets}, ensure_ascii=False),),
        )

        summary_widgets = [
            json.loads(json.dumps(w)) for w in templates.PAGE_LABOR_SUMMARY
            if w["id"] not in ("pg-ls-receive-amount", "pg-ls-flexible-amount")
        ]
        for item in summary_widgets:
            if item["id"] == "pg-ls-period-rows":
                item["spec"] = dict(item["spec"])
                item["spec"]["metrics"] = ["pick_rows", "check_rows"]
        conn.execute(
            "INSERT INTO dashboards(name, page_key, owner_user_id, layout_json, version, updated_at)"
            " VALUES('作业量汇总','labor_summary',NULL,?,5,'2026-11-01 00:00:00')",
            (json.dumps({"widgets": summary_widgets}, ensure_ascii=False),),
        )
        conn.execute("UPDATE meta SET value='11' WHERE key='page_layout_version'")
        conn.commit()

        added = startup.ensure_page_layouts_v12(conn)
        check("迁移报告新增组件", added > 0, added)

        rows = {
            row["page_key"]: row for row in conn.execute(
                "SELECT page_key, layout_json, version FROM dashboards WHERE owner_user_id IS NULL AND page_key IN ('labor','labor_summary')"
            )
        }
        labor_layout = json.loads(rows["labor"]["layout_json"])
        summary_layout = json.loads(rows["labor_summary"]["layout_json"])
        check("实时页补上收货金额组件", find_widget(labor_layout, "pg-lb-receive-amount") is not None)
        check("实时页补上上架金额组件", find_widget(labor_layout, "pg-lb-putaway-amount") is not None)
        check("汇总页补上收货组金额组件", find_widget(summary_layout, "pg-ls-receive-amount") is not None)
        check("汇总页补上机动组金额组件", find_widget(summary_layout, "pg-ls-flexible-amount") is not None)

        table = find_widget(labor_layout, "pg-lb-table")
        metrics = (table or {}).get("spec", {}).get("metrics") or []
        check("表格指标合并且保留原顺序", metrics[:3] == ["pick_rows", "pick_hours", "pick_rate"], metrics)
        check("表格指标补上收货/上架金额",
              "receive_amount" in metrics and "putaway_amount" in metrics, metrics)

        period = find_widget(summary_layout, "pg-ls-period-rows")
        period_metrics = (period or {}).get("spec", {}).get("metrics") or []
        check("期间柱补上四类行数",
              period_metrics[:2] == ["pick_rows", "check_rows"]
              and {"receive_rows", "putaway_rows"} <= set(period_metrics), period_metrics)

        check("版本号自增", rows["labor"]["version"] > 3, rows["labor"]["version"])
        check("布局版本标记为 12", db.get_meta(conn, "page_layout_version") == "12",
              db.get_meta(conn, "page_layout_version"))

        again = startup.ensure_page_layouts_v12(conn)
        check("重复执行为空操作", again == 0, again)

        # 用户私有副本不受影响
        private_id = conn.execute(
            "INSERT INTO dashboards(name, page_key, owner_user_id, layout_json, version, updated_at)"
            " VALUES('我的作业量','labor',1,?,9,'2026-11-01 00:00:00')",
            (json.dumps({"widgets": []}, ensure_ascii=False),),
        ).lastrowid
        conn.execute("UPDATE meta SET value='11' WHERE key='page_layout_version'")
        conn.commit()
        startup.ensure_page_layouts_v12(conn)
        private = conn.execute(
            "SELECT layout_json FROM dashboards WHERE id=?", (private_id,)
        ).fetchone()
        check("私有布局不被改写", json.loads(private["layout_json"]) == {"widgets": []},
              private["layout_json"][:80])
    finally:
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            path = tmp_path + suffix
            if os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    if FAILS:
        print("\n失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
