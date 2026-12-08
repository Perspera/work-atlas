# -*- coding: utf-8 -*-
"""分仓调拨计划：解析口径、派生清单、计算引擎与状态机。

不依赖 Z: 盘和线上模板，全部用临时 xlsx 夹具；真实 12-05 模板对账在
`tools/tests/plan_reconcile.py`（需要 Z: 可用时手工跑）。
"""
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from openpyxl import Workbook

from backend.core import db
from backend.planning import engine, export, forecast, network, parsers, repo, schema, sources, v15


def _xlsx(path, sheet, headers, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(headers)
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    wb.close()


def _orders(path):
    _xlsx(
        path,
        "null1",
        ["一级仓库", "状态", "单据类型", "业务类型", "订单创建时间", "零件编码",
         "零件名称", "数量", "订单号"],
        [
            ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 10, 10), "P1", "件1", 10, "O1"],
            ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 12, 1, 10), "P1", "件1", 4, "O2"],
            ["华东分仓", "完成", "普通订单", "备件", datetime(2026, 11, 10, 10), "P1", "件1", 7, "O3"],
            ["华南分仓", "取消", "普通订单", "备件", datetime(2026, 11, 10, 10), "P1", "件1", 99, "O4"],
            ["华南分仓", "完成", "精品订单", "备件", datetime(2026, 11, 10, 10), "P1", "件1", 5, "O5"],
            ["华南分仓", "完成", "普通订单", "附件", datetime(2026, 11, 10, 10), "P2", "件2", 2, "O6"],
            ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 10, 10), "P1", "件1", -4, "O7"],
        ],
    )


class PlanningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="plan_test_")
        db.DB_PATH = os.path.join(self.tmp.name, "dashboard.db")
        db.DATA_DIR = self.tmp.name
        db._local = threading.local()
        db.init_db()
        self.conn = db.connect()
        schema.ensure_schema(self.conn)
        self.user = {"id": 1, "username": "tester", "name": "tester"}
        self.paths = {}

    def tearDown(self):
        try:
            self.conn.close()
        finally:
            db._local = threading.local()
            self.tmp.cleanup()

    def _make_inputs(self):
        root = self.tmp.name
        self.paths = {
            "master": os.path.join(root, "master.xlsx"),
            "price": os.path.join(root, "price.xlsx"),
            "supply": os.path.join(root, "supply.xlsx"),
            "stock": os.path.join(root, "stock.xlsx"),
            "asn": os.path.join(root, "asn.xlsx"),
            "orders": os.path.join(root, "orders.xlsx"),
            "sub": os.path.join(root, "sub.xlsx"),
        }
        _xlsx(
            self.paths["master"], "备件主数据",
            ["零件编码", "零件名称", "翻包SNP", "调拨SNP", "体积", "体积"],
            [["P1", "件1", 2, 3, 0.5, 0.5], ["P2", "件2", 1, 0, 0.2, 0.2]],
        )
        _xlsx(
            self.paths["price"], "价格表",
            ["零件编码", "零件名称", "销售状态", "批售价"],
            [["P1", "件1", "是", 100], ["P2", "件2", "是", 50]],
        )
        _xlsx(
            self.paths["supply"], "null1",
            ["零件编码", "零件名称", "状态", "是否分仓备货", "分库备货"],
            [["P1", "件1", "停用", "否", "否"], ["P2", "件2", "生效", "否", "否"]],
        )
        _xlsx(
            self.paths["stock"], "供应链库存1",
            ["仓库", "零件代码", "零件名称", "可用数"],
            [["华南分仓", "P1", "件1", 5], ["华北分仓", "P1", "件1", 1],
             ["生态总仓", "P1", "件1", 2], ["华南分仓", "P2", "件2", 0]],
        )
        _xlsx(
            self.paths["asn"], "ASN明细管理1",
            ["单据类型", "零件编码", "零件名称", "记账数", "已上架数"],
            [["代理商采购入库调拨单", "P1", "件1", 5, 3],
             ["采购入库单", "P2", "件2", 99, 0]],
        )
        _orders(self.paths["orders"])
        _xlsx(
            self.paths["sub"], "替代编码",
            ["零件编码", "替换零件编码(新)", "状态", "替代前编码月均销量", "替代前编码次数"],
            [],
        )
        for kind in ("asn", "stock", "orders", "supply", "price", "master", "substitution"):
            path = self.paths["sub"] if kind == "substitution" else self.paths[kind]
            self.conn.execute(
                "INSERT INTO plan_source(kind,name,path,sha256,size,rows,status,uploaded_at,uploaded_by) "
                "VALUES(?,?,?,?,?,?,'ok',?,?)",
                (kind, os.path.basename(path), path, "x", os.path.getsize(path), 0, db.now_str(), "tester"),
            )
        self.conn.commit()

    def test_orders_filter_and_month(self):
        path = os.path.join(self.tmp.name, "o.xlsx")
        _orders(path)
        data = parsers.parse_orders(path)
        self.assertEqual(data["rows"], 7)
        self.assertEqual(data["kept"], 4)
        self.assertEqual(data["by_warehouse"][("华南分仓", "P1")], 14)
        self.assertEqual(data["by_warehouse"][("华东分仓", "P1")], 7)
        self.assertEqual(data["month_warehouse"][("2026-11", "华南分仓", "P1")], 10)
        self.assertEqual(data["month_warehouse"][("2026-12", "华南分仓", "P1")], 4)
        self.assertEqual(data["month_all"][("2026-11", "P1")], 17)
        self.assertEqual(data["month_days"][("2026-12", "华南分仓")], 1)
        self.assertEqual(data["date_min"], "2026-11-10")
        self.assertEqual(data["date_max"], "2026-12-01")
        self.assertEqual(data["by_warehouse"][("华南分仓", "P1")], 14)
        self.assertEqual(data["month_all_orders"][("2026-11", "P1")], 2)

    def test_asn_intransit(self):
        path = os.path.join(self.tmp.name, "a.xlsx")
        _xlsx(
            path, "ASN明细管理1",
            ["单据类型", "零件编码", "零件名称", "记账数", "已上架数"],
            [["代理商采购入库调拨单", "P1", "件1", 5, 3],
             ["采购入库单", "P2", "件2", 99, 0],
             ["代理商采购入库调拨单", "P3", "件3", 2, 6]],
        )
        data, parts, rows = parsers.parse_asn(path)
        self.assertEqual(rows, 2)
        self.assertEqual(data["P1"], 2)
        self.assertNotIn("P2", data)
        self.assertEqual(data["P3"], -4)

    def test_no_transfer_union_and_stop_status(self):
        self._make_inputs()
        result = engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        self.assertEqual(result["supply_rows"], 2)
        self.assertEqual(result["price_hit"], 0)
        codes = {row["part_code"] for row in self.conn.execute("SELECT part_code FROM plan_no_transfer")}
        self.assertEqual(codes, {"P2"})  # P1 停用 -> 不视为不调拨；P2 生效/否 -> 不调拨

    def test_no_transfer_merge_filters_and_delete(self):
        self.conn.execute("DELETE FROM plan_no_transfer_manual")
        self._make_inputs()
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        repo.no_transfer_add(self.conn, "P3", "件3", "手工加入", self.user)

        all_rows = repo.no_transfer_list(self.conn)
        self.assertEqual(all_rows["total"], 2)
        self.assertEqual(all_rows["manual_count"], 1)
        self.assertEqual(all_rows["derived_count"], 1)
        manual = repo.no_transfer_list(self.conn, source="manual")
        self.assertEqual([row["part_code"] for row in manual["rows"]], ["P3"])
        derived = repo.no_transfer_list(self.conn, source="derived")
        self.assertEqual([row["part_code"] for row in derived["rows"]], ["P2"])

        result = repo.no_transfer_delete(self.conn, "P2", self.user, "127.0.0.1")
        self.assertEqual(result["mode"], "suppressed")
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        hidden = repo.no_transfer_list(self.conn, source="hidden")
        self.assertEqual([row["part_code"] for row in hidden["rows"]], ["P2"])
        self.assertEqual(hidden["derived_count"], 0)

        repo.no_transfer_restore(self.conn, "P2", self.user, "127.0.0.1")
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        self.assertEqual(repo.no_transfer_list(self.conn, source="derived")["total"], 1)
        repo.no_transfer_delete(self.conn, "P3", self.user, "127.0.0.1")
        self.assertEqual(repo.no_transfer_list(self.conn, source="manual")["total"], 0)

    def test_quality_codes_and_column_spec(self):
        self.conn.execute(
            "INSERT INTO plan_quality_issue(run_id,code,level,title,message,count,detail_json) "
            "VALUES(1,'missing_price','warn','缺少价格','2 个零件缺价格',2,?)",
            ('["ET001","ET002"]',),
        )
        self.conn.execute(
            "INSERT INTO plan_quality_issue(run_id,code,level,title,message,count,detail_json) "
            "VALUES(1,'old','warn','旧格式','兼容逗号串',2,'ET003, ET004')",
        )
        self.conn.commit()
        rows = {row["code"]: row for row in repo.quality(self.conn, 1)}
        self.assertEqual(rows["missing_price"]["codes"], ["ET001", "ET002"])
        self.assertEqual(rows["old"]["codes"], ["ET003", "ET004"])
        self.assertFalse(rows["missing_price"]["codes_truncated"])

        spec = export.column_spec("2026-12")
        self.assertEqual(spec["headers"][2], "2026-06 销量")
        self.assertEqual(spec["fields"][0], "part_code")
        self.assertEqual(len(spec["headers"]), len(spec["fields"]))
        self.assertTrue(spec["headers"][-1])

    def test_sales_panel_from_history_folder(self):
        root = os.path.join(self.tmp.name, "history")
        os.makedirs(root)
        _xlsx(
            os.path.join(root, "订单池明细01.xlsx"), "null1",
            ["一级仓库", "状态", "单据类型", "业务类型", "订单创建时间", "零件编码",
             "零件名称", "数量", "订单号"],
            [
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 6, 3), "P1", "件1", 10, "H1"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 7, 3), "P1", "件1", 11, "H2"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 8, 3), "P1", "件1", 12, "H3"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 9, 3), "P1", "件1", 13, "H4"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 10, 3), "P1", "件1", 14, "H5"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 3), "P1", "件1", 15, "H6"],
                ["华东分仓", "完成", "普通订单", "备件", datetime(2026, 11, 3), "P1", "件1", 7, "H7"],
            ],
        )
        months = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
        result = engine.ensure_sales_panel(
            self.conn, {"plan_history_root": root}, months, "华南分仓", None
        )
        self.assertEqual(result["parsed"], 1)
        rows = list(self.conn.execute(
            "SELECT month,qty,order_count FROM plan_sales_month "
            "WHERE part_code='P1' AND warehouse='华南分仓' ORDER BY month"
        ))
        self.assertEqual([row["qty"] for row in rows], [10, 11, 12, 13, 14, 15])
        self.assertEqual([row["order_count"] for row in rows], [1] * 6)
        nat = dict(self.conn.execute(
            "SELECT month,qty FROM plan_national_month WHERE part_code='P1'"
        ).fetchall())
        self.assertEqual(nat["2026-11"], 22)  # 15 华南 + 7 华东

    def test_history_upload_folder_is_scanned(self):
        upload = os.path.join(self.tmp.name, "plan_upload")
        history_root = os.path.join(self.tmp.name, "no_such_history")
        config = {"plan_upload_dir": upload, "plan_history_root": history_root}
        src = os.path.join(self.tmp.name, "订单池明细99.xlsx")
        _xlsx(
            src, "null1",
            ["一级仓库", "状态", "单据类型", "业务类型", "订单创建时间", "零件编码",
             "零件名称", "数量", "订单号"],
            [
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 3), "P1", "件1", 9, "U1"],
                ["华东分仓", "完成", "普通订单", "备件", datetime(2026, 11, 4), "P1", "件1", 4, "U2"],
            ],
        )
        with open(src, "rb") as fh:
            raw = fh.read()
        saved = sources.save_history(config, raw, "订单池明细99.xlsx")
        self.assertTrue(os.path.exists(saved["path"]))
        files = sources.all_history_files(config)
        self.assertEqual(len(files), 1)
        months = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
        result = engine.ensure_sales_panel(self.conn, config, months, "华南分仓", None)
        self.assertEqual(result["parsed"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT qty FROM plan_sales_month WHERE warehouse='华南分仓' AND month='2026-11' AND part_code='P1'"
            ).fetchone()[0],
            9,
        )

    def test_engine_formula_and_review_state(self):
        self._make_inputs()
        engine.refresh_master(self.conn, self.paths["master"])
        engine.refresh_price(self.conn, self.paths["price"])
        engine.refresh_substitution(self.conn, self.paths["sub"])
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        # 模拟只保留了手工清单、派生清单尚未生成的情况：计算时必须自动派生，
        # 不能因为手工清单非空就跳过。
        self.conn.execute("DELETE FROM plan_no_transfer")
        self.conn.commit()
        for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            self.conn.execute(
                "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("华南分仓", month, "P1", 10, 1, db.now_str()),
            )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        self.conn.execute(
            "INSERT INTO plan_param(key,scope_warehouse,value,updated_at) VALUES('demand_mode','','complete_months',?) "
            "ON CONFLICT(scope_warehouse,key) DO UPDATE SET value='complete_months'",
            (db.now_str(),),
        )
        self.conn.commit()

        run = repo.create_run(self.conn, "2026-12", "华南分仓", self.user)
        self.conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run["id"],))
        self.conn.commit()
        summary = engine.compute_run(
            self.conn, repo.get_run(self.conn, run["id"]),
            {"plan_history_root": self.tmp.name}, lambda p, m: None,
        )
        self.assertEqual(summary["parts"], 2)
        self.assertEqual(summary["suggest_parts"], 1)
        self.assertEqual(summary["suggest_qty"], 12)

        line = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P1'", (run["id"],)
        ).fetchone())
        self.assertEqual(line["j_avg"], 10)
        self.assertEqual(line["y_std"], 18)
        self.assertEqual(line["q_hn"], 5)
        self.assertEqual(line["u_intransit"], 2)
        self.assertEqual(line["ac_pack"], 3)  # 新口径优先调拨SNP
        self.assertEqual(line["aa_suggest"], 12)  # ROUNDUP(11/3)*3
        self.assertEqual(line["ab_final"], 12)
        self.assertEqual(line["i_order"], 14)
        self.assertEqual(line["ag_no_transfer"], 0)
        p2 = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P2'", (run["id"],)
        ).fetchone())
        self.assertEqual(p2["aa_suggest"], 0)
        self.assertEqual(p2["ag_no_transfer"], 1)

        updated = repo.set_line_override(self.conn, line["id"], 8, "缺货优先", self.user)
        self.assertEqual(updated["ab_final"], 8)
        self.assertAlmostEqual(updated["an_amount"], updated["ak_price"] * 8 / 10000.0)
        self.assertAlmostEqual(updated["ad_cartons"], 8 / updated["ac_pack"])
        counts = repo.get_run(self.conn, run["id"])["counts"]
        self.assertEqual(counts["suggest_parts"], 1)
        self.assertEqual(counts["suggest_qty"], 8)
        self.assertAlmostEqual(counts["suggest_volume"], updated["af_volume_total"])
        self.assertEqual(repo.get_run(self.conn, run["id"])["status"], "ready")

        # B 阶段：批量调整同时覆盖多行，派生金额/体积按新数量重算。
        p2_line = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P2'", (run["id"],)
        ).fetchone())
        changed = repo.bulk_override(
            self.conn, run["id"],
            [{"line_id": line["id"], "qty": 7}, {"line_id": p2_line["id"], "qty": 0}],
            "批量调整", self.user,
        )
        self.assertEqual(changed, 2)
        line = dict(self.conn.execute("SELECT * FROM plan_line WHERE id=?", (line["id"],)).fetchone())
        self.assertEqual(line["ab_final"], 7)
        counts = repo.get_run(self.conn, run["id"])["counts"]
        self.assertEqual(counts["suggest_parts"], 1)
        self.assertEqual(counts["suggest_qty"], 7)

        repo.submit_review(self.conn, run["id"], self.user)
        self.assertEqual(repo.get_run(self.conn, run["id"])["status"], "reviewing")
        self.assertTrue(repo.get_run(self.conn, run["id"])["submitted_hash"])
        with self.assertRaises(ValueError):
            repo.set_line_override(self.conn, line["id"], 9, "送审后不应可改", self.user)
        self.conn.execute("UPDATE plan_line SET ab_final=ab_final+1 WHERE run_id=?", (run["id"],))
        self.conn.commit()
        with self.assertRaises(ValueError):
            repo.approve(self.conn, run["id"], self.user)
        self.conn.execute("UPDATE plan_line SET ab_final=ab_final-1 WHERE run_id=?", (run["id"],))
        self.conn.commit()
        rejected = repo.reject(self.conn, run["id"], self.user, "价格待确认", "PRICE")
        self.assertEqual(rejected["status"], "ready")
        self.assertEqual(rejected["reject_reason"], "价格待确认")
        self.assertEqual(rejected["reject_code"], "PRICE")
        self.assertNotIn("驳回", rejected["note"] or "")
        repo.submit_review(self.conn, run["id"], self.user)
        repo.approve(self.conn, run["id"], self.user)
        self.assertEqual(repo.get_run(self.conn, run["id"])["status"], "approved")
        repo.publish(self.conn, run["id"], self.user)
        self.assertEqual(repo.get_run(self.conn, run["id"])["status"], "published")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM plan_run_snapshot WHERE run_id=?",
                              (run["id"],)).fetchone()[0],
            1,
        )
        repo.archive(self.conn, run["id"], self.user)
        self.assertEqual(repo.get_run(self.conn, run["id"])["status"], "archived")

        content, ctype, filename = export.run_export(self.conn, run["id"], "xlsx")
        self.assertGreater(len(content), 1000)
        self.assertIn("分仓调拨计划", filename)
        csv_bytes, _, _ = export.run_export(self.conn, run["id"], "csv")
        self.assertIn(b"P1", csv_bytes)

    def test_demand_mode_blend_current(self):
        self._make_inputs()
        engine.refresh_master(self.conn, self.paths["master"])
        engine.refresh_price(self.conn, self.paths["price"])
        engine.refresh_substitution(self.conn, self.paths["sub"])
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            self.conn.execute(
                "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("华南分仓", month, "P1", 10, 1, db.now_str()),
            )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        self.conn.execute(
            "INSERT INTO plan_param(key,scope_warehouse,value,updated_at) VALUES('demand_mode','','blend_current',?) "
            "ON CONFLICT(scope_warehouse,key) DO UPDATE SET value='blend_current'",
            (db.now_str(),),
        )
        self.conn.commit()
        run = repo.create_run(self.conn, "2026-12", "华南分仓", self.user)
        self.conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run["id"],))
        self.conn.commit()
        summary = engine.compute_run(
            self.conn, repo.get_run(self.conn, run["id"]),
            {"plan_history_root": self.tmp.name}, lambda p, m: None,
        )
        self.assertEqual(summary["demand_mode"], "blend_current")
        self.assertEqual(summary["observed_days"], 1)
        self.assertEqual(summary["days_in_month"], 31)
        line = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P1'", (run["id"],)
        ).fetchone())
        self.assertEqual(line["j6_avg"], 10)
        self.assertEqual(line["current_est"], 15)  # 14*31/1=434，封顶 1.5*10=15
        self.assertEqual(line["j_avg"], 11)  # 0.8*10 + 0.2*15
        self.assertEqual(line["y_std"], 20)
        self.assertEqual(line["aa_suggest"], 15)
        self.assertEqual(summary["suggest_qty"], 15)

    def test_aj_counts_old_code_sales(self):
        self._make_inputs()
        # 替代关系 P0 -> P1；P0 有 3 个月销量 + 当月 1 张订单，AJ 应为 4。
        _xlsx(
            self.paths["sub"], "替代编码",
            ["零件编码", "替换零件编码(新)", "状态", "替代前编码月均销量", "替代前编码次数"],
            [["P0", "P1", "生效", 0, 0]],
        )
        _xlsx(
            self.paths["orders"], "null1",
            ["一级仓库", "状态", "单据类型", "业务类型", "订单创建时间", "零件编码",
             "零件名称", "数量", "订单号"],
            [
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 10, 10), "P1", "件1", 10, "O1"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 12, 1, 10), "P1", "件1", 4, "O2"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 12, 1, 10), "P0", "旧件", 6, "O3"],
            ],
        )
        self.conn.execute(
            "UPDATE plan_source SET path=?, size=? WHERE kind='orders'",
            (self.paths["orders"], os.path.getsize(self.paths["orders"])),
        )
        engine.refresh_master(self.conn, self.paths["master"])
        engine.refresh_price(self.conn, self.paths["price"])
        engine.refresh_substitution(self.conn, self.paths["sub"])
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        for month in ("2026-06", "2026-08", "2026-10"):
            self.conn.execute(
                "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("华南分仓", month, "P0", 5, 1, db.now_str()),
            )
        for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            self.conn.execute(
                "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("华南分仓", month, "P1", 10, 1, db.now_str()),
            )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        self.conn.execute(
            "INSERT INTO plan_param(key,scope_warehouse,value,updated_at) VALUES('demand_mode','','complete_months',?) "
            "ON CONFLICT(scope_warehouse,key) DO UPDATE SET value='complete_months'",
            (db.now_str(),),
        )
        self.conn.commit()
        run = repo.create_run(self.conn, "2026-12", "华南分仓", self.user)
        self.conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run["id"],))
        self.conn.commit()
        engine.compute_run(
            self.conn, repo.get_run(self.conn, run["id"]),
            {"plan_history_root": self.tmp.name}, lambda p, m: None,
        )
        line = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P1'", (run["id"],)
        ).fetchone())
        self.assertEqual(line["aj_prev_count"], 4)
        self.assertEqual(line["l_count"], 10)

    def test_v15_forecast_run(self):
        self._make_inputs()
        for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            self.conn.execute(
                "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("华南分仓", month, "P1", 10, 1, db.now_str()),
            )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        self.conn.execute(
            "INSERT INTO plan_param(key,scope_warehouse,value,updated_at) VALUES('demand_mode','','complete_months',?) "
            "ON CONFLICT(scope_warehouse,key) DO UPDATE SET value='complete_months'",
            (db.now_str(),),
        )
        self.conn.commit()
        run = repo.create_run(
            self.conn, "2026-12", "华南分仓", self.user, plan_version="v1.5", strategy="forecast"
        )
        self.conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run["id"],))
        self.conn.commit()
        summary = engine.compute_run(
            self.conn, repo.get_run(self.conn, run["id"]),
            {"plan_history_root": self.tmp.name}, lambda p, m: None,
        )
        self.assertEqual(summary["plan_version"], "v1.5")
        line = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P1' AND warehouse='华南分仓'",
            (run["id"],),
        ).fetchone())
        self.assertGreater(line["forecast_demand"], 0)
        self.assertGreaterEqual(line["safety_stock"], 0)
        self.assertGreaterEqual(line["target_stock"], line["safety_stock"])
        self.assertGreater(line["target_stock"], 0)
        self.assertEqual(line["ab_final"] % line["ac_pack"], 0)
        fc = self.conn.execute(
            "SELECT COUNT(*) AS c FROM plan_forecast WHERE warehouse='华南分仓' AND period='2026-12'"
        ).fetchone()
        self.assertGreater(fc["c"], 0)

    def test_v2_network_all_branches(self):
        self._make_inputs()
        for warehouse in ("华南分仓", "华东分仓"):
            for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
                self.conn.execute(
                    "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (warehouse, month, "P1", 10, 1, db.now_str()),
                )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        self.conn.execute(
            "INSERT INTO plan_param(key,scope_warehouse,value,updated_at) VALUES('demand_mode','','complete_months',?) "
            "ON CONFLICT(scope_warehouse,key) DO UPDATE SET value='complete_months'",
            (db.now_str(),),
        )
        self.conn.commit()
        run = repo.create_run(
            self.conn, "2026-12", "ALL", self.user, plan_version="v2.0", strategy="coverage"
        )
        self.assertEqual(run["warehouse"], "ALL")
        self.conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run["id"],))
        self.conn.commit()
        summary = engine.compute_run(
            self.conn, repo.get_run(self.conn, run["id"]),
            {"plan_history_root": self.tmp.name}, lambda p, m: None,
        )
        self.assertEqual(summary["plan_version"], "v2.0")
        rows = list(self.conn.execute(
            "SELECT warehouse,ab_final FROM plan_line WHERE run_id=? AND part_code='P1'", (run["id"],)
        ))
        self.assertGreaterEqual(len(rows), 1)
        self.assertTrue(all(row["warehouse"] for row in rows))

    def test_param_validation_and_cleanup(self):
        values = repo.params(self.conn)
        self.assertNotIn("stockout_cost_per_unit", values)
        self.assertNotIn("holding_cost_rate", values)
        self.assertNotIn("transfer_cost_per_unit", values)
        self.assertEqual(values["demand_mode"], "blend_current")
        with self.assertRaises(ValueError):
            repo.save_params(self.conn, {"demand_mode": "bad"}, self.user)
        with self.assertRaises(ValueError):
            repo.save_params(self.conn, {"current_weight": "0.9"}, self.user)
        saved = repo.save_params(self.conn, {"current_weight": "0.25"}, self.user)
        self.assertEqual(saved["current_weight"], "0.25")
        repo.save_params(self.conn, {"lead_time_days": "45"}, self.user, warehouse="华东分仓")
        self.assertEqual(repo.params(self.conn, "华东分仓")["lead_time_days"], "45")
        self.assertNotEqual(repo.params(self.conn, "华南分仓")["lead_time_days"], "45")
        with self.assertRaises(ValueError):
            repo.save_params(self.conn, {"lead_time_days": "45"}, self.user, warehouse="不存在仓")
        with self.assertRaises(ValueError):
            repo.save_params(self.conn, {"lead_time_days": "45"}, self.user, warehouse="电商总仓")

    def test_pack_parity(self):
        item = {"transfer_snp": 3, "wrap_snp": 2}
        self.assertEqual(engine._pack(item, "parity"), 2)
        self.assertEqual(engine._pack(item, "new"), 3)
        self.assertEqual(engine._pack(None, "new"), 1)
        self.assertEqual(engine._pack({"transfer_snp": 0, "wrap_snp": 0}, "new"), 1)


if __name__ == "__main__":
    unittest.main()
