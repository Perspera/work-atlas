# -*- coding: utf-8 -*-
"""经销商查找表（dealer_lookup）物化测试。

覆盖点：
- 老库里的 dealer_lookup 视图在 ensure_views 时迁移为带主键的表；
- 全称优先、简称兜底、简称重名按全称字典序取一条；
- 三个写入入口（单个保存 / CSV 批量导入 / Excel 导入助手）都会即时刷新查找表；
- 线路整体替换按原线路精确匹配，只动 route 字段并刷新查找表。

用法：
    python tools/tests/test_dealer_lookup.py
"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.core import db  # noqa: E402
from backend.collect import ingest  # noqa: E402
import api.data_mixin as data_mixin  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def keys(conn):
    return {row["key"] for row in conn.execute("SELECT key FROM dealer_lookup")}


def _new_db():
    tmp = tempfile.mkdtemp(prefix="dealer_lookup_test_")
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    now = db.now_str()
    conn.execute(
        "INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority, created_at, updated_at) "
        "VALUES('WMWHSE1', '默认仓', 'wmwhse1', 1, 1, ?, ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO user_permissions(user_id, perm_code, effect) "
        "VALUES(1, 'scope.all_warehouses', 'allow')"
    )
    return conn


class FakeHandler(data_mixin.DataMixin):
    """只实现经销商接口依赖的最小上下文。"""

    def __init__(self, conn):
        self.conn = conn
        self.user = {"id": 1, "username": "tester"}
        self.out = None
        self.body = {}
        self.raw = b""

    def require(self, *args):
        return True

    def read_json(self):
        return self.body

    def read_body(self):
        return self.raw

    def client_ip(self):
        return "127.0.0.1"

    def json_out(self, obj):
        self.out = obj

    def with_amount(self):
        return True


def main():
    original_hub = data_mixin.HUB
    data_mixin.HUB = type("NoopHub", (), {"broadcast": lambda self, version: None})()
    conn = _new_db()
    try:
        # 1) 老库视图 -> 物化表
        conn.executescript("""
            DROP TABLE IF EXISTS dealer_lookup;
            CREATE VIEW dealer_lookup AS
            SELECT full_name AS key, short_name, region, route FROM dealer_map;
        """)
        db.ensure_views(conn)
        kind = conn.execute(
            "SELECT type FROM sqlite_master WHERE name='dealer_lookup'"
        ).fetchone()["type"]
        check("老库视图迁移为表", kind == "table", kind)

        # 2) 口径：全称优先 / 简称兜底 / 简称重名取字典序最小全称
        now = db.now_str()
        for full, short, route in (("A经销商", "共同简称", "线路A"), ("B经销商", "共同简称", "线路B")):
            conn.execute(
                "INSERT INTO dealer_map(full_name, short_name, region, route, updated_at) VALUES(?,?,?,?,?)",
                (full, short, "华东", route, now),
            )
        db.refresh_dealer_lookup(conn)
        found = keys(conn)
        check("全称与简称都可命中", {"A经销商", "B经销商", "共同简称"} <= found, sorted(found))
        row = conn.execute("SELECT route FROM dealer_lookup WHERE key='共同简称'").fetchone()
        check("简称重名时取字典序最小全称", bool(row) and row["route"] == "线路A",
              row["route"] if row else None)

        # 3) Excel 导入助手刷新
        ingest._import_dealer_rows(
            conn,
            [["全称", "简称", "区域", "线路"], ["C经销商", "C简称", "华南", "线路C"]],
            0,
            {"full_name": 0, "short_name": 1, "region": 2, "route": 3},
        )
        check("Excel 导入后查找表即时更新", {"C经销商", "C简称"} <= keys(conn), sorted(keys(conn)))

        # 4) 单个保存接口刷新
        handler = FakeHandler(conn)
        handler.body = {"full_name": "D经销商", "short_name": "D简称", "region": "华北", "route": "线路D"}
        handler.api_dealer_save(None, {})
        check("单个保存后查找表即时更新", {"D经销商", "D简称"} <= keys(conn), sorted(keys(conn)))

        # 5) CSV 批量导入刷新
        handler.raw = "全称,简称,区域,线路\nE经销商,E简称,西南,线路E\n".encode("utf-8")
        handler.api_dealers_import(None, {})
        check("CSV 导入后查找表即时更新", {"E经销商", "E简称"} <= keys(conn), sorted(keys(conn)))
        check("CSV 导入返回成功", bool(handler.out) and handler.out.get("ok") is True, handler.out)

        # 6) 修改已有映射：查找表换新值、旧简称消失
        handler.body = {
            "full_name": "D经销商", "short_name": "D新简称",
            "region": "华北二区", "route": "线路D2",
        }
        handler.api_dealer_save(None, {})
        check("修改已有映射后查找表更新", {"D经销商", "D新简称"} <= keys(conn)
              and "D简称" not in keys(conn), sorted(keys(conn)))

        # 7) 全部映射列表：搜索命中并返回更新后的值
        handler.api_dealers(None, {"q": ["D新"], "page": ["1"], "size": ["50"]})
        out = handler.out or {}
        rows = out.get("rows") or []
        check("全部映射搜索返回更新后的值",
              bool(rows) and rows[0]["short_name"] == "D新简称" and rows[0]["route"] == "线路D2",
              out)
        check("全部映射分页字段", out.get("total") == 1 and out.get("page") == 1, out)

        # 8) Excel 只带两列导入已有经销商：空区域/线路保持原值
        ingest._import_dealer_rows(
            conn,
            [["全称", "简称"], ["E经销商", "E新简称"]],
            0,
            {"full_name": 0, "short_name": 1},
        )
        row = conn.execute(
            "SELECT short_name, region, route FROM dealer_map WHERE full_name='E经销商'"
        ).fetchone()
        check("Excel 导入空列不清空区域/线路",
              bool(row) and row["short_name"] == "E新简称"
              and row["region"] == "西南" and row["route"] == "线路E",
              dict(row) if row else None)

        # 9) 线路整体替换：只动 route，按原线路精确匹配
        handler.body = {"from": "线路D2", "to": "线路D3"}
        handler.api_dealer_routes_replace(None, {})
        out = handler.out or {}
        row = conn.execute(
            "SELECT short_name, region, route FROM dealer_map WHERE full_name='D经销商'"
        ).fetchone()
        check("线路整体替换生效",
              out.get("updated") == 1 and bool(row) and row["route"] == "线路D3"
              and row["short_name"] == "D新简称" and row["region"] == "华北二区",
              (out, dict(row) if row else None))
        lookup = conn.execute("SELECT route FROM dealer_lookup WHERE key='D经销商'").fetchone()
        check("线路替换后查找表更新", bool(lookup) and lookup["route"] == "线路D3",
              dict(lookup) if lookup else None)
        other = conn.execute("SELECT route FROM dealer_map WHERE full_name='E经销商'").fetchone()
        check("线路替换不影响其它线路", bool(other) and other["route"] == "线路E",
              dict(other) if other else None)
        handler.body = {"from": "线路D2", "to": "线路D9"}
        handler.api_dealer_routes_replace(None, {})
        check("原线路已不存在时 updated=0", (handler.out or {}).get("updated") == 0, handler.out)
        handler.body = {"from": "", "to": "线路X"}
        try:
            handler.api_dealer_routes_replace(None, {})
            check("原线路为空时报错", False)
        except Exception as exc:  # noqa: BLE001
            check("原线路为空时报错", "原线路" in str(exc), str(exc))
    finally:
        conn.close()
        data_mixin.HUB = original_hub

    print("")
    if FAILS:
        print("失败：%s" % ", ".join(FAILS))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
