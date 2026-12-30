# -*- coding: utf-8 -*-
"""M3 收尾：归档表仓库维度、范围视图、旧 WMS 任务阻断的离线测试。"""
import os
import sqlite3
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.runtime import ApiError  # noqa: E402
from api.wms_mixin import WmsMixin  # noqa: E402
from backend.collect import ingest  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name
          + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class GuardFake(WmsMixin):
    def __init__(self, conn):
        self.conn = conn

    def require(self, *codes):
        return None

    def read_json(self):
        return {"action": "install"}


ARCHIVE_TABLES = warehouses.ARCHIVE_TABLES


def _migration_case():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(
            "CREATE TABLE daily_archive(biz_date TEXT, group_no TEXT, PRIMARY KEY(biz_date, group_no));"
            "CREATE TABLE labor_archive(biz_date TEXT, person TEXT, role TEXT, PRIMARY KEY(biz_date, person, role));"
            "CREATE TABLE battery_daily_archive(biz_date TEXT, order_date TEXT, group_no TEXT, part_code TEXT, "
            "PRIMARY KEY(biz_date, order_date, group_no, part_code));"
            "CREATE TABLE outbound_archive_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT, biz_date TEXT, sha256 TEXT);"
            "INSERT INTO daily_archive VALUES('2026-12-20','G1');"
            "INSERT INTO labor_archive VALUES('2026-12-20','张三','pick');"
            "INSERT INTO battery_daily_archive VALUES('2026-12-20','2026-12-20','G1','P1');"
            "INSERT INTO outbound_archive_snapshots(biz_date, sha256) VALUES('2026-12-20','abc');"
        )
        db._migrate_archive_scope(conn)
        db._migrate_archive_scope(conn)  # 幂等
        for table in ARCHIVE_TABLES:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
            check("旧库归档表补齐 warehouse_code：%s" % table, "warehouse_code" in cols)
            values = [r["warehouse_code"] for r in conn.execute("SELECT warehouse_code FROM %s" % table)]
            check("旧行回填 WMWHSE1：%s" % table, values == ["WMWHSE1"], values)
            idx = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", ("ix_%s_wh_date" % table,)
            ).fetchone()
            check("旧库归档表创建仓库日期索引：%s" % table, idx is not None)
    finally:
        conn.close()


def main():
    _migration_case()
    tmp = tempfile.mkdtemp(prefix="m3_archive_test_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        for table in ARCHIVE_TABLES:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}
            check("新库归档表自带 warehouse_code：%s" % table, "warehouse_code" in cols)

        admin_id = auth.create_user(conn, "m3a_admin", "管理员", "Adm1n@pass99", role="admin")
        conn.execute("INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                     (admin_id, "action.users.manage", "allow"))
        admin = auth.get_user(conn, admin_id)
        gz_uid = auth.create_user(conn, "m3a_gz", "广州用户", "Gz1@pass99", role="viewer")
        other_uid = auth.create_user(conn, "m3a_other", "其他仓用户", "Ot1@pass99", role="viewer")
        now = "2026-12-25 09:00:00"
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("广州分公司", "GZ", "", now, now))
        conn.execute("INSERT INTO wh_branch(name,code,note,created_at,updated_at) VALUES(?,?,?,?,?)",
                     ("沈阳分公司", "SY", "", now, now))
        gz_bid = conn.execute("SELECT id FROM wh_branch WHERE code='GZ'").fetchone()["id"]
        sy_bid = conn.execute("SELECT id FROM wh_branch WHERE code='SY'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE1'", (gz_bid,))
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE2'", (sy_bid,))
        warehouses.set_user_branch(conn, gz_uid, gz_bid)
        warehouses.set_user_branch(conn, other_uid, sy_bid)
        gz_user = auth.get_user(conn, gz_uid)
        other_user = auth.get_user(conn, other_uid)

        # 组件缓存范围指纹：同仓范围账号共享；总部全量、已选单仓、其他分公司隔离。
        check("缓存范围：总部未选仓为 all",
              warehouses.cache_scope_key(conn, admin) == "all",
              warehouses.cache_scope_key(conn, admin))
        gz_scope = warehouses.cache_scope_key(conn, gz_user)
        check("缓存范围：广州账号为本仓 codes",
              gz_scope == "codes:WMWHSE1", gz_scope)
        check("缓存范围：另一分公司账号与广州隔离",
              warehouses.cache_scope_key(conn, other_user) == "codes:WMWHSE2",
              warehouses.cache_scope_key(conn, other_user))
        admin_selected = dict(admin, selected_warehouse="WMWHSE1")
        check("缓存范围：总部选仓后与同仓分公司共享且不同于 all",
              warehouses.cache_scope_key(conn, admin_selected) == gz_scope != "all",
              warehouses.cache_scope_key(conn, admin_selected))
        check("缓存范围：未登录不共享",
              warehouses.cache_scope_key(conn, None) is None)

        conn.execute("INSERT INTO daily_archive(biz_date,seq,group_no,warehouse_code) VALUES(?,?,?,?)",
                     ("2026-12-24", 1, "G1", "WMWHSE1"))
        conn.execute("INSERT INTO daily_archive(biz_date,seq,group_no,warehouse_code) VALUES(?,?,?,?)",
                     ("2026-12-24", 2, "G2", "WMWHSE2"))
        conn.execute("INSERT INTO labor_archive(biz_date,person,role,warehouse_code) VALUES(?,?,?,?)",
                     ("2026-12-24", "张三", "pick", "WMWHSE1"))
        conn.execute("INSERT INTO labor_archive(biz_date,person,role,warehouse_code) VALUES(?,?,?,?)",
                     ("2026-12-24", "李四", "pick", "WMWHSE2"))
        conn.execute("INSERT INTO battery_daily_archive(biz_date,seq,order_date,group_no,part_code,warehouse_code) "
                     "VALUES(?,?,?,?,?,?)", ("2026-12-24", 1, "2026-12-24", "G1", "P1", "WMWHSE1"))
        conn.execute("INSERT INTO battery_daily_archive(biz_date,seq,order_date,group_no,part_code,warehouse_code) "
                     "VALUES(?,?,?,?,?,?)", ("2026-12-24", 2, "2026-12-24", "G2", "P2", "WMWHSE2"))
        conn.execute("INSERT INTO outbound_archive_snapshots(biz_date,sha256,warehouse_code) VALUES(?,?,?)",
                     ("2026-12-24", "sha-gz", "WMWHSE1"))
        conn.execute("INSERT INTO outbound_archive_snapshots(biz_date,sha256,warehouse_code) VALUES(?,?,?)",
                     ("2026-12-24", "sha-sy", "WMWHSE2"))

        # 只读请求：四张归档表都套用 TEMP VIEW 范围。
        warehouses.install_session_scope(conn, gz_user, tables=warehouses.READ_SCOPE_TABLES)
        for table in ARCHIVE_TABLES:
            n = conn.execute("SELECT COUNT(*) AS c FROM %s" % table).fetchone()["c"]
            check("普通用户只读到本仓归档：%s" % table, n == 1, n)
        other_wh = conn.execute("SELECT DISTINCT warehouse_code FROM daily_archive").fetchall()
        check("广州用户仅见 WMWHSE1", [r["warehouse_code"] for r in other_wh] == ["WMWHSE1"], other_wh)
        warehouses.install_session_scope(conn, other_user, tables=warehouses.READ_SCOPE_TABLES)
        for table in ARCHIVE_TABLES:
            n = conn.execute("SELECT COUNT(*) AS c FROM %s" % table).fetchone()["c"]
            check("其他仓用户只读到本仓归档：%s" % table, n == 1, n)
        warehouses.install_session_scope(conn, admin, tables=warehouses.READ_SCOPE_TABLES)
        for table in ARCHIVE_TABLES:
            n = conn.execute("SELECT COUNT(*) AS c FROM %s" % table).fetchone()["c"]
            check("管理员跨仓看到全部归档：%s" % table, n == 2, n)

        # 写请求不挂归档视图：授权用户可以正常写入归档表。
        warehouses.install_session_scope(conn, gz_user)  # 只挂 ship_lines / inbound_lines
        inserted = False
        try:
            conn.execute("INSERT INTO daily_archive(biz_date,seq,group_no,warehouse_code) VALUES(?,?,?,?)",
                         ("2026-12-23", 1, "G9", "WMWHSE1"))
            inserted = True
        except sqlite3.Error:
            inserted = False
        check("写请求下归档表仍是 main 表可写", inserted)
        conn.rollback()

        # legacy_wms_blocked 读 main 表，不受当前用户范围视图影响。
        check("无 DM 权威行时旧 WMS 未阻断", ingest.legacy_wms_blocked(conn) is False)
        conn.execute("INSERT INTO main.inbound_lines(line_key,warehouse_code,source,authority,fact_key) VALUES(?,?,?,?,?)",
                     ("m3a-dm-1", "WMWHSE1", "dm", "dm", "m3a-dm-fact-1"))
        conn.commit()
        warehouses.install_session_scope(conn, other_user, tables=warehouses.READ_SCOPE_TABLES)
        check("旧 WMS 阻断状态读取 main，不受沈阳范围影响", ingest.legacy_wms_blocked(conn) is True)

        fake = GuardFake(conn)
        try:
            WmsMixin.api_wms_download_run(fake, None, None)
            run_blocked = False
        except ApiError as exc:
            run_blocked = exc.status == 409
        check("旧 WMS 立即运行在切换态返回 409", run_blocked)
        try:
            WmsMixin.api_wms_download_schedule(fake, None, None)
            sched_blocked = False
        except ApiError as exc:
            sched_blocked = exc.status == 409
        check("旧 WMS 定时任务安装（install）在切换态返回 409", sched_blocked)

        # 归档写入带 warehouse_code 默认值。
        conn.execute("INSERT INTO main.outbound_archive_snapshots(biz_date,sha256) VALUES(?,?)",
                     ("2026-12-23", "sha-default"))
        check("outbound 快照写入默认 WMWHSE1",
              conn.execute("SELECT warehouse_code FROM main.outbound_archive_snapshots "
                           "WHERE sha256='sha-default'").fetchone()[0]
              == "WMWHSE1")
    finally:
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
