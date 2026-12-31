# -*- coding: utf-8 -*-
"""入库总览接入看板总台：页面模板、布局 API、组件目录与权限（临时库，不联网）。"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.dashboard_mixin import DashboardMixin  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from backend.core import auth, db, templates  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class FakeHandler(DashboardMixin):
    def __init__(self, conn, user, body=None):
        self.conn = conn
        self.user = user
        self.perms = auth.effective_permissions(conn, user["id"])
        self.body = body if body is not None else {}
        self.result = None
        self.status = 200

    def require(self, *codes):
        if not auth.require(self.perms, *codes):
            raise ApiError(403, "没有权限执行该操作")

    def read_json(self):
        return self.body

    def json_out(self, obj, status=200, headers=None):
        self.result = obj
        self.status = status

    def client_ip(self):
        return "127.0.0.1"

    def with_amount(self):
        return True


def main():
    inbound_keys = {item["block"] for item in templates.INBOUND_BLOCKS}
    page_inbound = next((item for item in templates.PAGE_TEMPLATES if item.get("key") == "inbound"), None)
    check("PAGE_TEMPLATES 注册 inbound", page_inbound is not None and page_inbound["name"] == "入库总览")
    widgets = (page_inbound or {}).get("widgets") or []
    check("PAGE_INBOUND 组件数/类型/block 完整",
          len(widgets) >= 20
          and all(w.get("type") == "inbound" for w in widgets)
          and {str(w.get("spec", {}).get("block")) for w in widgets} == inbound_keys,
          len(widgets))
    kpi_ids = {item["block"] for item in templates.INBOUND_BLOCKS if item.get("kpi")}
    check("8 张 KPI 组件", len(kpi_ids) == 8, kpi_ids)

    tmp = tempfile.mkdtemp(prefix="inbound_board_page_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        admin_id = auth.create_user(conn, "boardadmin", "管理员", "Adm1n@pass99", role="admin")
        admin = auth.get_user(conn, admin_id)
        viewer_id = auth.create_user(conn, "boardviewer", "普通用户", "View1@pass99", role="viewer")
        viewer = auth.get_user(conn, viewer_id)

        h = FakeHandler(conn, admin)
        h.api_pages(None, None)
        keys = {row["key"] for row in h.result["rows"]}
        check("页面列表包含 inbound", "inbound" in keys, keys)

        h = FakeHandler(conn, admin)
        h.api_page_get(None, None) if False else h.api_page_get(type("M", (), {"group": lambda self, i: "inbound"})(), None)
        check("GET /api/pages/inbound 返回默认布局",
              h.result["key"] == "inbound" and len(h.result["layout"]["widgets"]) >= 20
              and all(w["type"] == "inbound" for w in h.result["layout"]["widgets"]),
              h.result.get("key"))

        layout = h.result["layout"]
        layout["widgets"][0]["title"] = "在途车次（我的）"
        h2 = FakeHandler(conn, admin, {"target": "personal", "layout": layout})
        h2.api_page_save(type("M", (), {"group": lambda self, i: "inbound"})(), None)
        check("保存入库页面个人布局成功", h2.result.get("ok") is True, h2.result)

        h3 = FakeHandler(conn, admin)
        h3.api_boards(None, None)
        board_keys = {row["key"] for row in h3.result["pages"]}
        check("看板总台列表包含 inbound", "inbound" in board_keys, board_keys)

        h4 = FakeHandler(conn, admin)
        h4.api_widget_catalog(None, None)
        inbound_presets = [p for p in h4.result["presets"] if p.get("group") == "入库总览"]
        check("组件目录返回入库 presets",
              len(inbound_presets) == len(templates.INBOUND_BLOCKS)
              and all(p["type"] == "inbound" for p in inbound_presets),
              len(inbound_presets))

        h5 = FakeHandler(conn, admin)
        calc = h5._widget_calc({"widget_type": "inbound", "spec": {"block": "kpi_transit"}})
        check("入库组件取数校验返回轻量结构",
              calc == {"kind": "inbound", "block": "kpi_transit"}, calc)
        bad = None
        try:
            FakeHandler(conn, admin)._widget_calc({"widget_type": "inbound", "spec": {"block": "nope"}})
        except ApiError as exc:
            bad = exc
        check("未知入库板块 400", bad is not None and bad.status == 400, bad and bad.message)

        # 无 page.inbound 权限的用户看不到/读不到入库页面
        conn.execute(
            "DELETE FROM user_permissions WHERE user_id=? AND perm_code=?",
            (viewer["id"], "page.inbound"),
        )
        conn.commit()
        denied = None
        try:
            FakeHandler(conn, viewer).api_page_get(type("M", (), {"group": lambda self, i: "inbound"})(), None)
        except ApiError as exc:
            denied = exc
        check("无 page.inbound 权限用户读取 403", denied is not None and denied.status == 403, denied and denied.message)

        print("")
        if FAILS:
            print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
            return 1
        print("全部通过")
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        db.DB_PATH, db.DATA_DIR = old[0], old[1]
        db._local.conn = old[2]
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
