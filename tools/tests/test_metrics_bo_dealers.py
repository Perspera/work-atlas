# -*- coding: utf-8 -*-
"""BO 订单七天满足率折线图 + 负责人映射缓存/即时保存的回归测试。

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
from backend.domain import metrics, widgets  # noqa: E402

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
    tmp_path = os.path.join(scratch, "test_bo_dealers_%s.db" % os.getpid())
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

    from api import metrics_mixin, startup  # noqa: E402

    try:
        # ---- BO 聚合口径 ----
        data = metrics.escape_analysis(conn)
        check("escape_analysis 返回 target_bo",
              abs(float(data.get("target_bo") or 0) - metrics.TARGET_BO) < 1e-9,
              data.get("target_bo"))
        daily = data.get("daily") or []
        check("daily 带 bo_rate 字段", bool(daily) and all("bo_rate" in r for r in daily))
        check("存在非空 bo_rate",
              any(r.get("bo_rate") is not None for r in daily),
              [(r.get("date"), r.get("bo_rate")) for r in daily])
        for r in daily:
            if r.get("bo_rate") is not None:
                check("bo_rate 在 0~1 之间 %s" % r.get("date"), 0 <= float(r["bo_rate"]) <= 1)
        # 折线口径：全部提交日（含未满 7 天的未成熟订单），不只是成熟窗口
        raw_daily = metrics.daily(
            conn, data["start"], data["end"],
            metrics.shift_day(data["date"], -metrics.MATURE_DAYS),
        )
        expected = {
            r["submit_date"]: (None if not r["bo_i_all"] else r["bo_j_all"] / r["bo_i_all"])
            for r in raw_daily
        }
        mismatch = [
            r.get("date") for r in daily
            if (r.get("bo_rate") is None) != (expected.get(r.get("date")) is None)
            or (
                r.get("bo_rate") is not None
                and abs(float(r["bo_rate"]) - float(expected[r["date"]])) > 1e-9
            )
        ]
        check("bo_rate 按全部订单口径（不按成熟窗口过滤）", not mismatch, mismatch)
        immature = [
            r for r in raw_daily
            if r["submit_date"] > metrics.shift_day(data["date"], -metrics.MATURE_DAYS)
            and r["bo_i_all"]
        ]
        check("未成熟日也有满足率",
              all(expected[r["submit_date"]] is not None for r in immature)
              and all(
                  next((x for x in daily if x["date"] == r["submit_date"]), {}).get("bo_rate")
                  is not None
                  for r in immature
              ),
              [(r["submit_date"], r["bo_i_all"], r["bo_j_all"]) for r in immature])

        # ---- 满足方式分布：占比口径 ----
        modes_data = data.get("modes") or []
        check("满足方式分布非空", bool(modes_data))
        share_sum = sum(float(m.get("share") or 0) for m in modes_data)
        amount_share_sum = sum(float(m.get("amount_share") or 0) for m in modes_data)
        miss_share_sum = sum(float(m.get("miss_share") or 0) for m in modes_data)
        check("满足方式行数占比合计 100%", abs(share_sum - 1) < 1e-9, share_sum)
        check("满足方式金额占比合计 100%", abs(amount_share_sum - 1) < 1e-9, amount_share_sum)
        check("满足方式未拦截占比合计 100%", abs(miss_share_sum - 1) < 1e-9, miss_share_sum)
        check("行数占比不超过 100%", all(0 <= float(m.get("share") or 0) <= 1 for m in modes_data))
        raw_modes = metrics.modes(conn, data["start"], data["end"])
        raw_lines = {r["mode"]: r["lines"] for r in raw_modes}
        raw_total = sum(m["lines"] for m in raw_modes)
        bad_share = [
            m["mode"] for m in modes_data
            if raw_total and abs(float(m["share"]) - raw_lines.get(m["mode"], 0) / raw_total) > 1e-9
        ]
        check("行数占比分母为全部提交行", not bad_share, bad_share)
        miss_rows_total = sum(int(m.get("miss_rows") or 0) for m in modes_data)
        check("未拦截行合计等于 KPI escape",
              miss_rows_total == data["kpi"]["escape"],
              (miss_rows_total, data["kpi"]["escape"]))

        # ---- 组件数据源 ----
        biz_date = metrics.data_date(conn)
        spec = {
            "dataset": "metrics_bo_daily", "dimension": "date", "metrics": ["bo_rate"],
            "limit": 60, "sort": {"dir": "asc"}, "target": 70,
            "y_min": 0, "y_max": 101, "show_values": True,
        }
        out = widgets.run(conn, biz_date, 1, spec)
        check("widget 数据源为 metrics_bo_daily", out.get("dataset") == "metrics_bo_daily", out.get("dataset"))
        check("widget 是折线序列", out.get("kind") == "series" and out.get("dimension") == "date")
        series = (out.get("series") or [{}])[0]
        check("系列名与指标", series.get("name") == "BO 订单七天满足率"
              and series.get("metric") == "bo_rate", series)
        check("类别数等于按天数据", len(out.get("categories") or []) == len(daily),
              (len(out.get("categories") or []), len(daily)))
        check("数值换算为百分数",
              series.get("values", [None])[0] is not None
              and abs(float(series["values"][0]) - round(float(daily[0]["bo_rate"]) * 100, 1)) < 1e-9,
              (series.get("values"), daily[0].get("bo_rate")))
        check("显式 target 不被覆盖", abs(float(out["spec"].get("target") or 0) - 70) < 1e-9,
              out["spec"].get("target"))
        preset = next((p for p in widgets.PRESETS if p.get("key") == "metrics-bo-trend"), None)
        check("PRESETS 含 BO 模板且为折线", preset is not None and preset.get("type") == "line", preset)
        check("BO 数据集注册", "metrics_bo_daily" in widgets.DATASETS
              and "bo_rate" in widgets.METRIC_META
              and widgets.DATASET_METRICS.get("metrics_bo_daily") == ["bo_rate"]
              and "line" in (widgets.DATASET_UI.get("metrics_bo_daily") or {}).get("supports", []))
        check("模板页包含 pm-bo", find_widget({"widgets": templates.PAGE_METRICS}, "pm-bo") is not None)
        check("BO 模板紧跟新品下方",
              find_widget({"widgets": templates.PAGE_METRICS}, "pm-bo").get("y")
              == find_widget({"widgets": templates.PAGE_METRICS}, "pm-new").get("y")
              + find_widget({"widgets": templates.PAGE_METRICS}, "pm-new").get("h"))

        # ---- v13 迁移：公共 + 私有布局都补上 ----
        conn.execute("UPDATE meta SET value='12' WHERE key='page_layout_version'")
        conn.execute("DELETE FROM dashboards WHERE page_key='metrics'")
        # 构造旧公共布局：缺 pm-bo，且后面还有一个组件
        widgets_old = [
            dict(w) for w in templates.PAGE_METRICS if w.get("id") != "pm-bo"
        ]
        widgets_old.append({"id": "pm-extra", "type": "text", "title": "附加", "spec": {}, "x": 0, "y": 15, "w": 12, "h": 2})
        conn.execute(
            "INSERT INTO dashboards(name, page_key, owner_user_id, layout_json, version, updated_at)"
            " VALUES('指标监控','metrics',NULL,?,1,'2026-12-01 00:00:00')",
            (json.dumps({"widgets": widgets_old}, ensure_ascii=False),),
        )
        conn.execute(
            "INSERT INTO dashboards(name, page_key, owner_user_id, layout_json, version, updated_at)"
            " VALUES('我的指标','metrics',999,?,1,'2026-12-01 00:00:00')",
            (json.dumps({"widgets": [
                {"id": "pm-new", "type": "line", "title": "新品拦截率趋势", "spec": {}, "x": 0, "y": 6, "w": 12, "h": 4},
                {"id": "pm-other", "type": "line", "title": "其他", "spec": {}, "x": 0, "y": 10, "w": 12, "h": 3},
            ]}, ensure_ascii=False),),
        )
        conn.commit()
        added = startup.ensure_page_layouts_v13(conn)
        check("v13 公共+私有各补一次", added == 2, added)
        rows = {
            r["owner_user_id"]: json.loads(r["layout_json"])
            for r in conn.execute("SELECT owner_user_id, layout_json FROM dashboards WHERE page_key='metrics'").fetchall()
        }
        pub = rows.get(None) or {}
        private = rows.get(999) or {}
        pub_bo = find_widget(pub, "pm-bo")
        pub_new = find_widget(pub, "pm-new")
        pub_extra = find_widget(pub, "pm-extra")
        check("公共布局补上 pm-bo", pub_bo is not None)
        check("pm-bo 紧贴 pm-new 下方", pub_bo and pub_new
              and pub_bo.get("y") == pub_new.get("y") + pub_new.get("h"),
              (pub_bo or {}).get("y"))
        check("后续组件整体下移", pub_extra and pub_extra.get("y") == 20, (pub_extra or {}).get("y"))
        check("pm-bo 规格为 BO 折线", pub_bo and pub_bo.get("spec", {}).get("dataset") == "metrics_bo_daily"
              and pub_bo["spec"].get("metrics") == ["bo_rate"])
        pri_bo = find_widget(private, "pm-bo")
        check("私有布局补上 pm-bo", pri_bo is not None)
        check("私有布局紧贴其 pm-new 下方", pri_bo and pri_bo.get("y") == 10, (pri_bo or {}).get("y"))
        check("私有布局其他组件下移", (find_widget(private, "pm-other") or {}).get("y") == 15)
        check("版本标记为 13", db.get_meta(conn, "page_layout_version") == "13",
              db.get_meta(conn, "page_layout_version"))
        check("重复迁移为空操作", startup.ensure_page_layouts_v13(conn) == 0)

        # ---- 负责人映射：缓存 + 保存后即时可见 ----
        class Dummy(metrics_mixin.MetricsMixin):
            """模拟请求处理器：只提供 MetricsMixin 需要的字段/方法。"""

        dummy = Dummy()
        dummy.conn = conn
        dummy.user = {"id": 1, "username": "tester", "role": "admin"}
        dummy.require = lambda *_a, **_k: None
        dummy.json_out = lambda payload, *_a, **_k: payload
        dummy.client_ip = lambda: "127.0.0.1"
        dummy._body = {}
        dummy.read_json = lambda: dummy._body
        def call(name, *args):
            return getattr(dummy, name)(None, *args)

        first = call("api_metrics_dealers", {"q": [""]})
        second = call("api_metrics_dealers", {"q": [""]})
        check("列表结果稳定", first["rows"] == second["rows"] and first["total"] == second["total"])
        check("总数=区域组求和",
              first["total"] == sum(r["total"] for r in first["regions"])
              and first["unmapped"] == sum(r["unmapped"] for r in first["regions"]))

        target = first["rows"][0]
        code = target["dealer_code"]
        old_owner = target["owner"]
        new_owner = "回归测试负责人"
        dummy._body = {
            "dealer_code": code, "dealer_name": target["dealer_name"],
            "region_group": target["region_group"] or "", "owner": new_owner,
        }
        saved = call("api_metrics_dealer_save", {})
        check("保存返回 ok", saved.get("ok") is True, saved)
        after = call("api_metrics_dealers", {"q": [""]})
        row_after = next((r for r in after["rows"] if r["dealer_code"] == code), None)
        check("保存后无需等数据刷新，列表立即返回新负责人",
              row_after is not None and row_after["owner"] == new_owner, row_after)

        unmapped_rows = call("api_metrics_dealers", {"unmapped": ["1"]})
        check("未映射筛选生效", all(not (r["owner"] or "").strip() for r in unmapped_rows["rows"]))
        check("未映射计数一致",
              unmapped_rows["filtered_total"] == after["unmapped"],
              (unmapped_rows["filtered_total"], after["unmapped"]))

        picked_codes = [r["dealer_code"] for r in after["rows"][:2]]
        dummy._body = {"codes": picked_codes, "owner": "批量测试负责人"}
        bulk = call("api_metrics_dealer_bulk", {})
        check("按勾选批量更新数量", bulk.get("updated") == len(picked_codes), bulk)
        after_bulk = call("api_metrics_dealers", {"q": [""]})
        owners = {r["dealer_code"]: r["owner"] for r in after_bulk["rows"]}
        check("勾选行全部改为新负责人",
              all(owners.get(c) == "批量测试负责人" for c in picked_codes), owners)

        region = after_bulk["regions"][0]["region_group"]
        region_before = call("api_metrics_dealers", {"region": [region]})
        dummy._body = {"region": region, "owner": "整组测试负责人"}
        bulk2 = call("api_metrics_dealer_bulk", {})
        region_after = call("api_metrics_dealers", {"region": [region]})
        check("按区域组批量更新全部行",
              bulk2.get("updated") == region_before["filtered_total"]
              and all(r["owner"] == "整组测试负责人" for r in region_after["rows"]),
              (bulk2.get("updated"), region_before["filtered_total"]))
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
