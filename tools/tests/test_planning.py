# -*- coding: utf-8 -*-
"""分仓调拨计划：解析口径、派生清单、计算引擎与状态机。

不依赖 Z: 盘和线上模板，全部用临时 xlsx 夹具；真实 12-05 模板对账在
`tools/tests/plan_reconcile.py`（需要 Z: 可用时手工跑）。
"""
import io
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from openpyxl import Workbook, load_workbook

from backend.core import db
from backend.planning import engine, export, forecast, parsers, repo, schema, sources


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

    def test_orders_include_green_channel(self):
        path = os.path.join(self.tmp.name, "green.xlsx")
        _xlsx(
            path, "null1",
            ["一级仓库", "状态", "单据类型", "业务类型", "订单创建时间", "零件编码",
             "零件名称", "数量", "订单号"],
            [
                ["华南分仓", "完成", "绿色通道订单", "备件", datetime(2026, 11, 10), "P1", "件1", 7, "G1"],
                ["华南分仓", "完成", "绿通订单", "备件", datetime(2026, 11, 11), "P1", "件1", 3, "G2"],
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 12), "P1", "件1", 4, "G3"],
            ],
        )
        data = parsers.parse_orders(path)
        self.assertEqual(data["kept"], 3)
        self.assertEqual(data["by_warehouse"][("华南分仓", "P1")], 14)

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

    def test_sales_panel_version_bump_reparses_green_history(self):
        root = os.path.join(self.tmp.name, "history")
        os.makedirs(root)
        _xlsx(
            os.path.join(root, "订单池明细01.xlsx"), "null1",
            ["一级仓库", "状态", "单据类型", "业务类型", "订单创建时间", "零件编码",
             "零件名称", "数量", "订单号"],
            [
                ["华南分仓", "完成", "普通订单", "备件", datetime(2026, 11, 3), "P1", "件1", 10, "H1"],
                ["华南分仓", "完成", "绿色通道订单", "备件", datetime(2026, 11, 4), "P1", "件1", 5, "H2"],
            ],
        )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        db.set_meta(self.conn, "plan_panel_version", "2")
        months = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
        result = engine.ensure_sales_panel(
            self.conn, {"plan_history_root": root}, months, "华南分仓", None
        )
        self.assertEqual(result["parsed"], 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT qty FROM plan_sales_month WHERE warehouse='华南分仓' AND month='2026-11' AND part_code='P1'"
            ).fetchone()[0],
            15,
        )
        self.assertEqual(db.get_meta(self.conn, "plan_panel_version"), str(engine.PANEL_VERSION))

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
        self.assertEqual(line["l_count"], 7)  # 6 个完整月 + 12 月订单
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
        # 「有建议」按算法口径 aa_suggest>0：建议量不受人工调整影响
        self.assertEqual(counts["suggest_qty"], 12)
        # 最终有量按 ab_final>0：人工把 12 改成 8
        self.assertEqual(counts["final_parts"], 1)
        self.assertEqual(counts["final_qty"], 8)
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
        # P2 原本建议就是 0，改成 0 不影响「有建议」的行数
        self.assertEqual(counts["suggest_parts"], 1)
        self.assertEqual(counts["suggest_qty"], 12)
        self.assertEqual(counts["final_qty"], 7)

        # 全流程一人完成：计算完成即可改量，改完归档锁定。
        archived = repo.archive(self.conn, run["id"], self.user)
        self.assertEqual(archived["status"], "archived")
        with self.assertRaises(ValueError):
            repo.set_line_override(self.conn, line["id"], 9, "归档后不应可改", self.user)
        with self.assertRaises(ValueError):
            repo.archive(self.conn, run["id"], self.user)

        content, ctype, filename = export.run_export(self.conn, run["id"], "xlsx")
        self.assertGreater(len(content), 1000)
        self.assertIn("分仓调拨计划", filename)
        wb = load_workbook(io.BytesIO(content))
        self.assertEqual(wb.sheetnames, ["说明", "调拨建议"])
        self.assertEqual(wb["说明"].max_row, 8)
        self.assertEqual(wb["调拨建议"]["A1"].value, "零件编码")
        self.assertEqual(wb["调拨建议"]["B1"].value, "零件名称")
        self.assertEqual(wb["调拨建议"].column_dimensions["B"].width, 21)
        wb.close()
        csv_bytes, _, _ = export.run_export(self.conn, run["id"], "csv")
        self.assertIn(b"P1", csv_bytes)

    def test_export_scope_and_audit_trail(self):
        self._make_inputs()
        engine.refresh_master(self.conn, self.paths["master"])
        engine.refresh_price(self.conn, self.paths["price"])
        engine.refresh_substitution(self.conn, self.paths["sub"])
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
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
        engine.compute_run(self.conn, repo.get_run(self.conn, run["id"]),
                           {"plan_history_root": self.tmp.name}, lambda p, m: None)
        run_id = run["id"]
        line = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code='P1'", (run_id,)
        ).fetchone())
        repo.set_line_override(self.conn, line["id"], 8, "缺货优先", self.user)

        # ① 改量留痕列：调整量/原因/人/时间都在导出全列里。
        full_headers = export.column_spec("2026-12")["headers"]
        for col in ("人工调整量", "调整原因", "调整人", "调整时间"):
            self.assertIn(col, full_headers)

        # ② 范围口径：全部/仅建议/仅已调整；旧 only_suggest 参数仍生效。
        self.assertEqual(export.scope_count(self.conn, run_id, scope="all"), 2)
        self.assertEqual(export.scope_count(self.conn, run_id, scope="suggest"), 1)
        self.assertEqual(export.scope_count(self.conn, run_id, scope="adjusted"), 1)
        self.assertEqual(export.scope_count(self.conn, run_id, only_suggest=True), 1)

        # ③ 屏幕行数=导出行数：CSV 数据行数与 scope_count 一致，改量列有值。
        for scope, expect in (("all", 2), ("suggest", 1), ("adjusted", 1)):
            content, _, _ = export.run_export(self.conn, run_id, "csv", scope=scope)
            self.assertEqual(content.count(b"\r\n") - 1, expect, scope)
            self.assertEqual(content.count(b"\r\n") - 1,
                             export.scope_count(self.conn, run_id, scope=scope))
        csv_all, _, _ = export.run_export(self.conn, run_id, "csv", scope="all")
        self.assertIn("缺货优先".encode("utf-8"), csv_all)  # 调整原因
        self.assertIn(b"tester", csv_all)                   # 调整人
        _, _, fname_suggest = export.run_export(self.conn, run_id, "xlsx", scope="suggest")
        self.assertIn("_建议明细", fname_suggest)
        _, _, fname_adj = export.run_export(self.conn, run_id, "xlsx", scope="adjusted")
        self.assertIn("_已调整", fname_adj)
        with self.assertRaises(ValueError):
            export.run_export(self.conn, run_id, "xlsx", scope="bogus")

        # ④ 导出留痕：写一条后可从 exports 读回（倒序）。
        logged = repo.record_export(self.conn, run_id, self.user, "all", 2,
                                    "分仓调拨计划_华南分仓_2026-12.xlsx")
        self.assertEqual(logged["scope"], "all")
        self.assertEqual(logged["line_count"], 2)
        self.assertEqual(logged["exported_by_name"], "tester")
        self.assertEqual(logged["filename"], "分仓调拨计划_华南分仓_2026-12.xlsx")
        repo.record_export(self.conn, run_id, self.user, "suggest", 1, "a.csv", fmt="csv")
        history = repo.exports(self.conn, run_id)
        self.assertEqual([e["scope"] for e in history], ["suggest", "all"])

    def test_export_content_trim_and_split(self):
        self._make_inputs()
        engine.refresh_master(self.conn, self.paths["master"])
        engine.refresh_price(self.conn, self.paths["price"])
        engine.refresh_substitution(self.conn, self.paths["sub"])
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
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
        engine.compute_run(self.conn, repo.get_run(self.conn, run["id"]),
                           {"plan_history_root": self.tmp.name}, lambda p, m: None)
        run_id = run["id"]

        # ① 内容组裁剪：三组全关时只剩身份列（零件编码/名称/分仓），顺序不变。
        content, _, _ = export.run_export(
            self.conn, run_id, "csv",
            content={"values": False, "adjust": False, "calc": False},
        )
        header_line = content.decode("utf-8-sig").splitlines()[0]
        self.assertEqual(header_line, "零件编码,零件名称,分仓")

        # ② 只关 calc：身份/建议值/调整列仍在，计算中间列被裁掉。
        content, _, _ = export.run_export(self.conn, run_id, "csv", content={"calc": False})
        header_line = content.decode("utf-8-sig").splitlines()[0]
        kept = header_line.split(",")
        for col in ("零件编码", "零件名称", "分仓", "建议调拨", "最终调拨", "计划差额",
                    "人工调整量", "调整原因", "调整人", "调整时间"):
            self.assertIn(col, kept)
        for col in ("销量1", "金额(万元)", "库存月数"):
            self.assertNotIn(col, kept)

        # ③ 缺省全开：不传 content 与 content=None 结果一致，列数与全列定义一致。
        full, _, _ = export.run_export(self.conn, run_id, "csv")
        full_header = full.decode("utf-8-sig").splitlines()[0].split(",")
        spec_headers = export.column_spec("2026-12")["headers"]
        self.assertEqual(len(full_header), len(spec_headers))

        # ④ 未知内容组 / 未知拆分方式报错。
        with self.assertRaises(ValueError):
            export.run_export(self.conn, run_id, "csv", content={"bogus": True})
        with self.assertRaises(ValueError):
            export.run_export(self.conn, run_id, "xlsx", split="bogus")

        # ⑤ 按仓库拆 sheet：P2 挪到华东分仓 → 两个 sheet，行数仍 = scope_count。
        self.conn.execute(
            "UPDATE plan_line SET warehouse='华东分仓' WHERE run_id=? AND part_code='P2'", (run_id,)
        )
        self.conn.commit()
        data, _, _ = export.run_export(self.conn, run_id, "xlsx", split="warehouse")
        wb = load_workbook(io.BytesIO(data))
        self.assertEqual(wb.sheetnames, ["说明", "华东分仓", "华南分仓"])
        # 说明 sheet 独立保存前 8 行；数据 sheet 第 1 行是表头，其余为数据行。
        self.assertEqual(wb["说明"].max_row, 8)
        self.assertEqual(wb["华东分仓"].column_dimensions["B"].width, 21)
        data_rows = sum(wb[name].max_row - 1 for name in ("华东分仓", "华南分仓"))
        self.assertEqual(data_rows, export.scope_count(self.conn, run_id, scope="all"))
        wb.close()

        # ⑥ CSV 不支持多 sheet。
        with self.assertRaises(ValueError):
            export.run_export(self.conn, run_id, "csv", split="warehouse")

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
        self.assertEqual(line["l_count"], 7)  # 6 个完整月 + 12 月订单
        # 标准库存按 J+M；无替代时 J=10 -> ROUNDUP(10*1.8)=18，不再用混合 L=11。
        self.assertEqual(line["y_std"], 18)
        self.assertEqual(line["aa_suggest"], 12)
        self.assertEqual(summary["suggest_qty"], 12)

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
        # P1 自身有 6 个月销量 + 12 月订单；旧码 P0 有 12 月订单 + 3 个月销量。
        self.assertEqual(line["l_count"], 11)
        # M 取旧码 P0 的六月加权 J：5*(1+3+5)/21 = 15/7。
        self.assertAlmostEqual(line["k_sub"], 15.0 / 7.0, places=6)
        self.assertEqual(line["y_std"], 22)

    def test_v1_adds_history_demand_and_replacement_new_codes(self):
        self._make_inputs()
        _xlsx(
            self.paths["sub"], "替代编码",
            ["零件编码", "替换零件编码(新)", "状态", "替代前编码月均销量", "替代前编码次数"],
            [["P0", "P8", "生效", 0, 0]],
        )
        engine.refresh_master(self.conn, self.paths["master"])
        engine.refresh_price(self.conn, self.paths["price"])
        engine.refresh_substitution(self.conn, self.paths["sub"])
        engine.refresh_no_transfer(self.conn, self.paths["supply"], self.paths["price"])
        for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            for code, qty in (("P9", 10), ("P0", 5)):
                self.conn.execute(
                    "INSERT INTO plan_sales_month(warehouse,month,part_code,qty,order_count,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    ("华南分仓", month, code, qty, 1, db.now_str()),
                )
        db.set_meta(self.conn, "plan_sales_panel_through:华南分仓", "2026-11")
        db.set_meta(self.conn, "plan_panel_version", str(engine.PANEL_VERSION))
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
        rows = {
            row["part_code"]: dict(row)
            for row in self.conn.execute(
                "SELECT * FROM plan_line WHERE run_id=?", (run["id"],)
            )
        }
        # P9 只在历史销量里有需求；P8 是替代关系的新编码；两者都要进入计算。
        self.assertIn("P9", rows)
        self.assertIn("P8", rows)
        self.assertEqual(rows["P9"]["j6_avg"], 10)
        self.assertEqual(rows["P9"]["l_count"], 6)
        # P0 是被替代的旧码，但仍有历史需求，必须保留自己的计划行；
        # 同时新码 P8 的 M 仍按旧码 P0 的六月加权计算。
        self.assertIn("P0", rows)
        self.assertEqual(rows["P0"]["j6_avg"], 5)
        self.assertEqual(rows["P0"]["l_count"], 6)
        self.assertAlmostEqual(rows["P8"]["k_sub"], 5, places=6)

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

    def test_overrides_summary(self):
        self._make_inputs()
        run = repo.create_run(self.conn, "2026-12", "华南分仓", self.user)
        self.conn.execute("UPDATE plan_run SET status='ready' WHERE id=?", (run["id"],))
        cur = self.conn.execute(
            "INSERT INTO plan_line(run_id, warehouse, part_code, part_name, aa_suggest, ab_final, "
            "an_amount, af_volume_total, ac_pack, ae_volume, ak_price) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (run["id"], "华南分仓", "P1", "件1", 100, 100, 1.0, 2.0, 3, 0.5, 100),
        )
        line_id = cur.lastrowid
        self.conn.commit()

        # 改量留痕：old_qty=100 -> new_qty=80。
        repo.set_line_override(self.conn, line_id, 80, "缺货优先", self.user)
        rows = repo.overrides(self.conn, run["id"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["part_code"], "P1")
        self.assertEqual(rows[0]["part_name"], "件1")
        self.assertEqual(rows[0]["old_qty"], 100)
        self.assertEqual(rows[0]["new_qty"], 80)
        self.assertEqual(rows[0]["delta"], -20)
        self.assertEqual(rows[0]["reason"], "缺货优先")
        self.assertEqual(rows[0]["username"], "tester")
        self.assertTrue(rows[0]["created_at"])
        self.assertAlmostEqual(rows[0]["impact"]["part"], -20)

        summary = repo.override_summary(self.conn, run["id"])
        self.assertEqual(summary["count"], 1)
        self.assertAlmostEqual(summary["delta_part"], -20)

    def test_line_filters_and_sort(self):
        self._make_inputs()
        run = repo.create_run(self.conn, "2026-12", "华南分仓", self.user)
        # (零件号, 建议量, 最终量, 未建议原因, 金额, 库存月数)
        rows = [
            ("P1", 0, 0, "LOW_FREQ", 1.5, 0.5),
            ("P2", 0, 0, "LOW_FREQ", 2.5, 1.5),
            ("P3", 0, 0, "NO_PRICE", 0.0, 3.0),
            ("P4", 0, 0, "", 3.0, 6.0),
            ("P5", 0, 0, None, 4.0, 12.0),
            ("P6", 10, 10, "", 9.0, 2.0),
        ]
        for part, aa, ab, reason, amount, months in rows:
            self.conn.execute(
                "INSERT INTO plan_line(run_id, warehouse, part_code, part_name, aa_suggest, ab_final, "
                "reason_code, an_amount, x_months, ac_pack) VALUES(?,?,?,?,?,?,?,?,?,1)",
                (run["id"], "华南分仓", part, part, aa, ab, reason, amount, months),
            )
        self.conn.commit()

        def codes(**kwargs):
            return {r["part_code"] for r in repo.get_lines(self.conn, run["id"], **kwargs)["rows"]}

        # 文本等值
        self.assertEqual(codes(filters=[{"field": "reason_code", "op": "eq", "value": "LOW_FREQ"}]),
                         {"P1", "P2"})
        # 文本包含
        self.assertEqual(codes(filters=[{"field": "part_code", "op": "contains", "value": "P1"}]),
                         {"P1"})
        # 文本多值
        self.assertEqual(codes(filters=[{"field": "reason_code", "op": "in", "value": "LOW_FREQ,NO_PRICE"}]),
                         {"P1", "P2", "P3"})
        # 空值：空串与 NULL 都算空
        self.assertEqual(codes(filters=[{"field": "reason_code", "op": "empty"}]), {"P4", "P5", "P6"})
        self.assertEqual(codes(filters=[{"field": "reason_code", "op": "not_empty"}]),
                         {"P1", "P2", "P3"})
        # 数值比较
        self.assertEqual(codes(filters=[{"field": "x_months", "op": "gte", "value": 3}]),
                         {"P3", "P4", "P5"})
        # 数值区间（两种传法都认）
        self.assertEqual(codes(filters=[{"field": "x_months", "op": "between", "value": [1, 3]}]),
                         {"P2", "P3", "P6"})
        self.assertEqual(codes(filters=[{"field": "x_months", "op": "between", "value": "1,3"}]),
                         {"P2", "P3", "P6"})
        # 多条件是 AND
        self.assertEqual(codes(filters=[
            {"field": "reason_code", "op": "eq", "value": "LOW_FREQ"},
            {"field": "an_amount", "op": "gt", "value": 2},
        ]), {"P2"})

        # 排序：任意字段 + 方向
        desc = repo.get_lines(self.conn, run["id"], sort="x_months", sort_dir="desc")
        self.assertEqual([r["part_code"] for r in desc["rows"]],
                         ["P5", "P4", "P3", "P6", "P2", "P1"])
        asc = repo.get_lines(self.conn, run["id"], sort="x_months", sort_dir="asc")
        self.assertEqual([r["part_code"] for r in asc["rows"]],
                         ["P1", "P2", "P6", "P3", "P4", "P5"])
        # 非法排序字段回落到默认排序，不报错
        self.assertEqual(repo.get_lines(self.conn, run["id"], sort="; DROP TABLE plan_line")["total"], 6)

        # 白名单：字段、运算符、值类型都要拦
        for bad in (
            {"field": "1=1", "op": "eq", "value": 1},
            {"field": "an_amount", "op": "like", "value": "%"},
            {"field": "reason_code", "op": "gt", "value": 1},
            {"field": "an_amount", "op": "gt", "value": "abc"},
            {"field": "an_amount", "op": "between", "value": "1"},
        ):
            with self.assertRaises(ValueError):
                repo.get_lines(self.conn, run["id"], filters=[bad])

        # 枚举字段的候选值
        facets = repo.line_facets(self.conn, run["id"])
        self.assertEqual(facets["reason_code"], ["LOW_FREQ", "NO_PRICE"])
        self.assertEqual(facets["warehouse"], ["华南分仓"])

    def test_param_sources_and_delete(self):
        # 建库即播种全局行：所有键初始来源为 global。
        self.assertEqual(repo.param_sources(self.conn, "华南分仓")["service_level"], "global")
        # 单仓覆盖 → warehouse；其他仓不受影响。
        repo.save_params(self.conn, {"lead_time_days": "45"}, self.user, warehouse="华东分仓")
        self.assertEqual(repo.param_sources(self.conn, "华东分仓")["lead_time_days"], "warehouse")
        self.assertEqual(repo.param_sources(self.conn, "华南分仓")["lead_time_days"], "global")
        self.assertEqual(repo.params(self.conn, "华东分仓")["lead_time_days"], "45")
        # 删除单仓覆盖后回全局。
        after = repo.delete_param(self.conn, "lead_time_days", self.user, warehouse="华东分仓")
        self.assertEqual(after["lead_time_days"], repo.params(self.conn)["lead_time_days"])
        self.assertEqual(repo.param_sources(self.conn, "华东分仓")["lead_time_days"], "global")
        # 删除不存在的覆盖 / 未指定 warehouse → ValueError。
        with self.assertRaises(ValueError):
            repo.delete_param(self.conn, "lead_time_days", self.user, warehouse="华东分仓")
        with self.assertRaises(ValueError):
            repo.delete_param(self.conn, "lead_time_days", self.user)
        # 无全局行时回落到 default（删全局行后验证）。
        self.conn.execute("DELETE FROM plan_param WHERE scope_warehouse='' AND key='forecast_method'")
        self.conn.commit()
        self.assertEqual(repo.param_sources(self.conn, "华南分仓")["forecast_method"], "default")
        self.assertEqual(repo.params(self.conn, "华南分仓")["forecast_method"], "auto")

    def test_source_precheck_columns_and_preview(self):
        self._make_inputs()
        check = parsers.precheck(self.paths["orders"], "orders")
        self.assertTrue(check["ok"])
        self.assertEqual(check["rows"], 7)
        self.assertGreaterEqual(len(check["preview"]), 1)
        self.assertEqual(check["date_min"], "2026-11-10")
        self.assertEqual(check["date_max"], "2026-12-01")
        # 缺列文件 → ok=False，errors 明确到列名。
        bad = os.path.join(self.tmp.name, "bad_orders.xlsx")
        _xlsx(bad, "null1", ["一级仓库", "状态", "数量"], [["华南分仓", "完成", 5]])
        bad_check = parsers.precheck(bad, "orders")
        self.assertFalse(bad_check["ok"])
        self.assertTrue(any("缺少列" in err for err in bad_check["errors"]))

    def test_no_transfer_soft_delete_and_restore(self):
        # 清掉建库播种的 5 条 A4 历史编码，避免干扰软删断言。
        self.conn.execute("DELETE FROM plan_no_transfer_manual")
        self.conn.commit()
        repo.no_transfer_add(self.conn, "P9", "件9", "手工加入", self.user)
        result = repo.no_transfer_delete(self.conn, "P9", self.user, "127.0.0.1")
        self.assertEqual(result["mode"], "manual")
        self.assertEqual(repo.no_transfer_list(self.conn, source="manual")["total"], 0)
        # 软删：行仍在，active=0 + 删除标记，未物理移除。
        row = self.conn.execute(
            "SELECT active, deleted_at, deleted_by FROM plan_no_transfer_manual WHERE part_code='P9'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["active"], 0)
        self.assertEqual(row["deleted_by"], "tester")
        self.assertIsNotNone(row["deleted_at"])
        # 恢复：active=1，删除标记清空。
        restored = repo.no_transfer_restore(self.conn, "P9", self.user, "127.0.0.1")
        self.assertTrue(restored["restored"])
        self.assertEqual(repo.no_transfer_list(self.conn, source="manual")["total"], 1)
        row2 = self.conn.execute(
            "SELECT active, deleted_at, deleted_by FROM plan_no_transfer_manual WHERE part_code='P9'"
        ).fetchone()
        self.assertEqual(row2["active"], 1)
        self.assertIsNone(row2["deleted_at"])
        self.assertIsNone(row2["deleted_by"])

    def test_duplicate_run(self):
        """UN-04：改过量也能重算 —— 复制出干净副本，原批次保留调整。"""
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
        db.set_meta(self.conn, "plan_panel_version", str(engine.PANEL_VERSION))
        self.conn.commit()
        run = repo.create_run(self.conn, "2026-12", "华南分仓", self.user)
        self.conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run["id"],))
        self.conn.commit()
        engine.compute_run(
            self.conn, repo.get_run(self.conn, run["id"]),
            {"plan_history_root": self.tmp.name}, lambda p, m: None,
        )
        line = self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND aa_suggest>0 LIMIT 1", (run["id"],)
        ).fetchone()
        self.assertIsNotNone(line)
        suggest = float(line["aa_suggest"])
        repo.set_line_override(self.conn, line["id"], 1, "缺货优先", self.user)
        self.assertEqual(repo.get_run(self.conn, run["id"])["counts"]["overrides"], 1)

        copy = repo.duplicate_run(self.conn, run["id"], self.user, "127.0.0.1")
        cid = copy["id"]
        self.assertNotEqual(cid, run["id"])
        self.assertEqual(copy["status"], "draft")
        self.assertEqual(copy["period"], run["period"])
        self.assertEqual(copy["warehouse"], run["warehouse"])

        # 明细、源文件绑定、质量问题都跟过来
        for table in ("plan_line", "plan_run_source", "plan_quality_issue"):
            src_n = self.conn.execute(
                "SELECT COUNT(*) FROM %s WHERE run_id=?" % table, (run["id"],)
            ).fetchone()[0]
            new_n = self.conn.execute(
                "SELECT COUNT(*) FROM %s WHERE run_id=?" % table, (cid,)
            ).fetchone()[0]
            self.assertEqual(src_n, new_n, table)

        # 副本不带人工调整，ab_final 回退到建议值，派生列按 _derived 重算
        self.assertEqual(repo.get_run(self.conn, cid)["counts"]["overrides"], 0)
        copied = dict(self.conn.execute(
            "SELECT * FROM plan_line WHERE run_id=? AND part_code=?", (cid, line["part_code"])
        ).fetchone())
        self.assertEqual(copied["ab_final"], copied["aa_suggest"])
        self.assertIsNone(copied["override_qty"])
        self.assertIsNone(copied["override_reason"])
        ad, af, an = repo._derived(copied, float(copied["aa_suggest"] or 0))
        self.assertAlmostEqual(copied["ad_cartons"], ad)
        self.assertAlmostEqual(copied["af_volume_total"], af)
        self.assertAlmostEqual(copied["an_amount"], an)

        # 原批次的调整原样保留
        self.assertEqual(repo.get_run(self.conn, run["id"])["counts"]["overrides"], 1)
        self.assertEqual(repo.get_run(self.conn, run["id"])["status"], "ready")

        # 副本可重算：draft 且无 override，jobs 的门槛放行
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM plan_line WHERE run_id=? AND override_qty IS NOT NULL", (cid,)
            ).fetchone()[0],
            0,
        )
        with self.assertRaises(ValueError):
            repo.duplicate_run(self.conn, 999999, self.user)
