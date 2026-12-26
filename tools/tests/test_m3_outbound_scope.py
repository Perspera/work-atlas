# -*- coding: utf-8 -*-
"""M3 出库直查/归档回退/仓库范围/导出 的离线测试。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.archive_mixin import ArchiveMixin, _outbound_dates, _outbound_resolve  # noqa: E402
from api.export_mixin import ExportMixin, _outbound_source  # noqa: E402
from backend.archives import outbound_archive, outbound_ship  # noqa: E402
from backend.collect import ingest  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class ArchiveFake(ArchiveMixin):
    def __init__(self, conn, user, amount=True):
        self.conn = conn
        self.user = user
        self.amount = amount
        self.result = None
        self.status = 200

    def require(self, *codes):
        return None

    def with_amount(self):
        return self.amount

    def json_out(self, obj, status=200, headers=None):
        self.result = obj
        self.status = status


class ExportFake(ExportMixin, ArchiveMixin):
    def __init__(self, conn, user):
        self.conn = conn
        self.user = user
        self.captured = None

    def require(self, *codes):
        return None

    def with_amount(self):
        return True

    def client_ip(self):
        return "127.0.0.1"

    def _table_export(self, name, sheet, header, rows):
        self.captured = {"name": name, "sheet": sheet, "header": header, "rows": rows}


def main():
    tmp = tempfile.mkdtemp(prefix="m3_outbound_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    originals = (outbound_archive.list_dates, outbound_archive.get_meta,
                 outbound_archive.query, outbound_archive.export_table)
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        admin_id = auth.create_user(conn, "m3o_admin", "管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (admin_id, "action.users.manage", "allow"))
        admin = auth.get_user(conn, admin_id)
        uid = auth.create_user(conn, "m3o_user", "广州用户", "Gz1@pass99", role="viewer")
        user = auth.get_user(conn, uid)

        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("广州分公司", "GZ", "", "2026-12-25 09:00:00", "2026-12-25 09:00:00"))
        bid = conn.execute("SELECT id FROM wh_branch WHERE code='GZ'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (bid,))
        warehouses.set_user_branch(conn, uid, bid)
        user = auth.get_user(conn, uid)

        ship_rows = [
            ("2026-12-24 09:00:00", "SO-001", "1", "广州仓", "WMWHSE1", "f1", "EXT-A", "10", "C1", 3, 12.5,
             "已全部发运", "回传ERP成功", "是", "P1", "备件A"),
            ("2026-12-24 11:00:00", "SO-002", "2", "广州仓", "WMWHSE1", "f2", "EXT-B", "20", "C2", 5, 20.0,
             "外部创建", "未回传ERP", "是", "P2", "备件B"),
            ("2026-12-23 09:00:00", "SO-003", "1", "广州仓", "WMWHSE1", "f3", "EXT-C", "30", "C3", 7, 70.0,
             "已全部发运", "回传ERP成功", "是", "P3", "备件C"),
            ("2026-12-25 09:00:00", "SO-W2", "1", "辽宁仓", "WMWHSE2", "f4", "EXT-LN", "1", "C4", 9, 90.0,
             "已全部发运", "回传ERP成功", "是", "P4", "备件D"),
        ]
        for (od, wms, line, wh, code, fk, ext, eline, cust, qty, amount, status, erp, req, part, pname) in ship_rows:
            conn.execute(
                "INSERT INTO ship_lines(order_date,wms_no,line_no,warehouse,warehouse_code,fact_key,external_no,"
                "external_line_no,customer_code,qty,amount,status,erp_status,erp_required,part_code,part_name,"
                "external_no2,customer_type,order_created_date,is_bo,out_warehouse_code,custody_exempt,is_adjust) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (od, wms, line, wh, code, fk, ext, eline, cust, qty, amount, status, erp, req, part, pname,
                 "EXT2-" + ext, "普通客户", od[:10], "否", "WH-CODE", "否", "否"),
            )

        # ---------------- 出库直查：只看到广州范围 ----------------
        warehouses.install_session_scope(conn, user)
        dates = outbound_ship.list_dates(conn)
        check("普通用户出库直查仅见广州业务日", [d["biz_date"] for d in dates] == ["2026-12-24", "2026-12-23"], dates)
        check("同一天行数正确", dates and dates[0]["rows"] == 2, dates)
        meta = outbound_ship.get_meta(conn, "2026-12-24")
        check("直查 meta 39 列并标记 source=ship", meta and len(meta["headers"]) == 39 and meta["source"] == "ship"
              and len(meta["headers"]) == 39, meta and meta.get("source"))
        check("订单日期是日期列", meta and "订单日期" in meta["date_columns"] and "回传erp时间" in meta["date_columns"])
        check("无数据日期返回 None", outbound_ship.get_meta(conn, "2026-12-20") is None)

        data = outbound_ship.query(conn, page=1, page_size=50, biz_date="2026-12-24")
        check("查询分页总数/来源", data and data["total"] == 2 and data["source"] == "ship", data and data["total"])
        check("按 wms_no 倒序", [r[7] for r in data["rows"]] == ["SO-002", "SO-001"], [r[7] for r in data["rows"]])
        row2 = data["rows"][0]
        check("39 列值映射：外部单号/客户编码/出库仓库名称", row2[1] == "EXT-B" and row2[4] == "C2" and row2[31] == "广州仓", row2[:8])
        check("数量和金额转为数字", row2[17] == 5 and row2[29] == 20, (row2[17], row2[29]))
        check("ERP 字段映射", row2[36] == "未回传ERP" and row2[32] == "是", (row2[36], row2[32]))

        flt = outbound_ship.query(conn, filters=[{"col": "wms单号", "op": "contains", "value": "002"}],
                                  page=1, page_size=50, biz_date="2026-12-24")
        check("内容筛选生效", flt and flt["total"] == 1 and flt["rows"][0][7] == "SO-002", flt and flt["total"])
        flt2 = outbound_ship.query(conn, filters=[{"col": "状态", "op": "eq", "value": "已全部发运"}],
                                   page=1, page_size=50, biz_date="2026-12-24")
        check("精确筛选生效", flt2 and flt2["total"] == 1 and flt2["rows"][0][7] == "SO-001", flt2 and flt2["total"])
        flt3 = outbound_ship.query(conn, date_col="订单日期", date_from="2026-12-24",
                                   date_to="2026-12-24", biz_date="2026-12-24")
        check("日期列区间筛选生效", flt3 and flt3["total"] == 2, flt3 and flt3["total"])
        page9 = outbound_ship.query(conn, page=99, page_size=1, biz_date="2026-12-24")
        check("页码越界收敛到末页", page9 and page9["page"] == 2 and len(page9["rows"]) == 1, page9 and page9.get("page"))

        # ---------------- 归档 API：直查优先、旧快照回退 ----------------
        h = ArchiveFake(conn, user, amount=True)
        ArchiveMixin.api_outbound_archive_dates(h, None, {})
        check("API 日期列表只含本人仓库发运日", [x["biz_date"] for x in h.result["rows"]] == ["2026-12-24", "2026-12-23"], h.result)
        h = ArchiveFake(conn, user, amount=True)
        ArchiveMixin.api_outbound_archive(h, None, {"date": ["2026-12-24"]})
        check("API 元数据 source=ship", h.result["source"] == "ship" and h.result["archive"]["rows"] == 2, h.result["source"])
        h = ArchiveFake(conn, user, amount=True)
        ArchiveMixin.api_outbound_archive_query(h, None, {"date": ["2026-12-24"], "page_size": ["10"],
                                                         "col": ["wms单号"], "val": ["001"], "op": ["contains"]})
        check("API 筛选查询直查", h.result["source"] == "ship" and h.result["total"] == 1
              and h.result["rows"][0][7] == "SO-001", h.result.get("total"))
        amount_idx = outbound_ship.HEADERS.index("金额")
        h = ArchiveFake(conn, user, amount=False)
        ArchiveMixin.api_outbound_archive_query(h, None, {"date": ["2026-12-24"]})
        check("无金额权限时金额脱敏", h.result["rows"] and all(r[amount_idx] is None for r in h.result["rows"]), h.result)

        # 旧快照回退（使用桩数据，避免依赖本机历史归档）
        old_headers = list(outbound_ship.HEADERS)
        old_meta = {"biz_date": "2026-12-26", "name": "旧出库快照", "rows": 1, "updated_at": "2026-12-26 08:00:00",
                    "headers": old_headers, "date_columns": ["订单日期"], "sheet": "出库归档", "sheets": []}
        outbound_archive.list_dates = lambda c: [{"biz_date": "2026-12-26", "rows": 1,
                                                  "archived_at": "2026-12-26 08:00:00", "name": "旧出库快照"}]
        outbound_archive.get_meta = lambda c, day=None: dict(old_meta) if (day or "2026-12-26") == "2026-12-26" else None
        outbound_archive.query = lambda c, **kw: {
            "meta": {k: old_meta[k] for k in ("biz_date", "name", "rows", "updated_at", "headers", "date_columns", "sheet", "sheets")},
            "total": 1, "page": 1, "page_size": 50, "pages": 1, "rows": [[None] * 39],
        }
        outbound_archive.export_table = lambda c, **kw: (old_headers, [["旧"] * 39])

        merged = _outbound_dates(conn)
        check("日期列表合并旧快照", merged and merged[0]["biz_date"] == "2026-12-26" and merged[0]["source"] == "archive"
              and merged[-1]["source"] == "ship", merged[:2])
        check("未指定日期时旧快照更新则回退 archive", _outbound_resolve(conn, "") == ("archive", "2026-12-26"))
        h = ArchiveFake(conn, user, amount=True)
        ArchiveMixin.api_outbound_archive_query(h, None, {"date": ["2026-12-26"]})
        check("旧快照 API 回退并标记 source=archive", h.result["source"] == "archive" and h.result["total"] == 1, h.result.get("source"))

        # ---------------- 导出：同一来源选择 ----------------
        check("导出源解析：无日期=旧快照优先", _outbound_source(conn, "") == ("archive", "2026-12-26"))
        ex = ExportFake(conn, user)
        ExportMixin.api_export_outbound_archive(ex, None, {"date": ["2026-12-26"]})
        check("旧快照导出走 archive", ex.captured and ex.captured["rows"] == [["旧"] * 39]
              and "旧出库快照" in ex.captured["name"], ex.captured and ex.captured["name"])
        outbound_archive.list_dates = lambda c: []
        outbound_archive.get_meta = lambda c, day=None: None
        outbound_archive.export_table = originals[3]
        ex = ExportFake(conn, user)
        ExportMixin.api_export_outbound_archive(ex, None, {"date": ["2026-12-24"], "col": ["wms单号"],
                                                           "val": ["002"], "op": ["contains"]})
        check("发运表导出 39 列表头且按筛选导出", ex.captured and len(ex.captured["header"]) == 39
              and len(ex.captured["rows"]) == 1 and ex.captured["rows"][0][7] == "SO-002", ex.captured and len(ex.captured["rows"]))
        check("发运表导出名称带日期", ex.captured and "2026-12-24" in ex.captured["name"], ex.captured and ex.captured["name"])

        # ---------------- 管理员跨分公司 + 其他仓库不可见 ----------------
        warehouses.install_session_scope(conn, admin)
        admin_dates = outbound_ship.list_dates(conn)
        check("总部管理员可见 WMWHSE1+WMWHSE2 日期", [d["biz_date"] for d in admin_dates]
              == ["2026-12-25", "2026-12-24", "2026-12-23"], admin_dates)

        # ---------------- 旧 WMS 写入阻断（M3 的切换态保护） ----------------
        check("尚无 DM 权威行时旧 WMS 导入不阻断", ingest.legacy_wms_blocked(conn) is False)
        conn.execute("INSERT INTO inbound_lines(line_key, warehouse_code, source, authority, fact_key) VALUES(?,?,?,?,?)",
                     ("m3-legacy-block", "WMWHSE1", "dm", "dm", "m3-legacy-block-fact"))
        check("WMWHSE1 出现 DM 权威行后旧 WMS 导入阻断", ingest.legacy_wms_blocked(conn) is True)

    finally:
        (outbound_archive.list_dates, outbound_archive.get_meta,
         outbound_archive.query, outbound_archive.export_table) = originals
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        db._local.conn = old[2]

    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "；".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
