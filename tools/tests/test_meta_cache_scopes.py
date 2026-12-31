# -*- coding: utf-8 -*-
"""meta 多 scope 缓存（api/core_mixin.py）的离线回归测试。

覆盖：不同 scope 命中不互清、外层权限隔离/内层共享、LRU 容量淘汰、
TTL 过期（假时钟，无 sleep）、user/branch/选仓/权限范围隔离、并发不串缓存。
运行：.venv\\Scripts\\python.exe tools\\tests\\test_meta_cache_scopes.py -q
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import threading

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import core_mixin  # noqa: E402
from backend.core import auth, db, warehouses  # noqa: E402
from backend.domain import rules  # noqa: E402

FAILS = []

P_VIEW = {"page.overview"}
P_LABOR = {"page.overview", "page.labor"}
P_HQ_A = {"action.users.manage", "page.overview"}
P_HQ_B = {"action.users.manage", "page.labor"}


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class FakeMeta(core_mixin.CoreMixin):
    def __init__(self, conn, user, perms):
        self.conn = conn
        self.user = user
        self.perms = set(perms)
        self.result = None

    def require(self, *codes):
        if not (self.perms & set(codes)):
            raise AssertionError("no permission: %r" % (codes,))

    def json_out(self, obj, status=200, headers=None):
        self.result = obj


def call_meta(conn, user, perms):
    handle = FakeMeta(conn, user, perms)
    handle.api_meta(None, None)
    return handle.result


def clear_caches():
    core_mixin._META_CACHE.clear()
    core_mixin._META_DATA_CACHE.clear()


def main():
    tmp = tempfile.mkdtemp(prefix="meta_cache_scopes_test_")
    old_db_path, old_data_dir = db.DB_PATH, db.DATA_DIR
    old_local_conn = getattr(db._local, "conn", None)
    real_biz_dates = rules.biz_dates
    real_today = db.today_str
    real_time = core_mixin.time
    old_outer_max = core_mixin._META_CACHE_MAX
    old_data_max = core_mixin._META_DATA_CACHE_MAX
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        admin_id = auth.create_user(conn, "mc_admin", "管理员", "Adm1n@pass99", role="admin")
        admin2_id = auth.create_user(conn, "mc_admin2", "管理员2", "Adm1n@pass99", role="admin")
        for uid in (admin_id, admin2_id):
            conn.execute(
                "INSERT OR IGNORE INTO user_permissions(user_id,perm_code,effect) VALUES(?,?,?)",
                (uid, "action.users.manage", "allow"),
            )
        gz_uid = auth.create_user(conn, "mc_gz", "广州用户", "Gz1@pass99", role="viewer")
        hd_uid = auth.create_user(conn, "mc_hd", "华东用户", "Hd1@pass99", role="viewer")
        admin = auth.get_user(conn, admin_id)
        admin2 = auth.get_user(conn, admin2_id)
        gz_user = auth.get_user(conn, gz_uid)
        hd_user = auth.get_user(conn, hd_uid)

        now = db.now_str()
        conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES('广州分公司','GZ',?,?)", (now, now)
        )
        gz_bid = conn.execute("SELECT id FROM wh_branch WHERE code='GZ'").fetchone()["id"]
        conn.execute(
            "INSERT INTO wh_branch(name, code, created_at, updated_at) VALUES('华东分公司','HD',?,?)", (now, now)
        )
        hd_bid = conn.execute("SELECT id FROM wh_branch WHERE code='HD'").fetchone()["id"]
        conn.execute("UPDATE wh_warehouse SET enabled=0")
        conn.execute(
            "UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code IN ('WMWHSE1','WMWHSE2')", (gz_bid,)
        )
        conn.execute("UPDATE wh_warehouse SET branch_id=?, enabled=1 WHERE code='WMWHSE3'", (hd_bid,))
        conn.execute("UPDATE users SET branch_id=? WHERE id=?", (gz_bid, gz_uid))
        conn.execute("UPDATE users SET branch_id=? WHERE id=?", (hd_bid, hd_uid))

        def add_ship(wh, day, updated_at, no):
            conn.execute(
                "INSERT INTO ship_lines(order_date,wms_no,line_no,warehouse,warehouse_code,fact_key,"
                "part_code,part_name,qty,amount,status,external_no,external_line_no,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    day, no, "1", "仓库", wh, "fk-" + no, "SKU", "备件", 1, 10.0,
                    "已全部发运", "E-" + no, "1", updated_at,
                ),
            )

        add_ship("WMWHSE1", "2026-12-24", "2026-12-29 10:00:00", "S1")
        add_ship("WMWHSE2", "2026-12-25", "2026-12-29 11:00:00", "S2")
        add_ship("WMWHSE3", "2026-12-26", "2026-12-29 12:00:00", "S3")
        conn.commit()

        def meta_for(user, perms, c=None):
            c = c or conn
            warehouses.install_session_scope(c, user, tables=warehouses.READ_SCOPE_TABLES)
            return call_meta(c, user, perms)

        calls = {"n": 0}

        def counting_biz_dates(c):
            calls["n"] += 1
            return real_biz_dates(c)

        rules.biz_dates = counting_biz_dates

        print("== 1. 不同 scope 命中不互清 ==")
        clear_caches()
        calls["n"] = 0
        gz_meta = meta_for(gz_user, P_VIEW)
        check("广州账号首次请求计算元信息数据", calls["n"] == 1, calls["n"])
        hd_meta = meta_for(hd_user, P_VIEW)
        check("不同 scope 未命中时各自计算一次", calls["n"] == 2, calls["n"])
        gz_again = meta_for(gz_user, P_VIEW)
        check("广州账号再次请求命中缓存，不被其他 scope 清空", calls["n"] == 2 and gz_again == gz_meta, calls["n"])
        today = db.today_str()
        gz_scope = ("branch", ("WMWHSE1", "WMWHSE2"))
        hd_scope = ("branch", ("WMWHSE3",))
        data_keys = set(core_mixin._META_DATA_CACHE.keys())
        check(
            "内层缓存同时保留两个 scope",
            len(core_mixin._META_DATA_CACHE) == 2
            and (today, gz_scope) in data_keys
            and (today, hd_scope) in data_keys,
            data_keys,
        )

        gz_labor = meta_for(gz_user, P_LABOR)
        check(
            "同 scope 不同权限外层各自缓存、内层共享重查询结果",
            calls["n"] == 2
            and len(core_mixin._META_DATA_CACHE) == 2
            and gz_labor.get("permissions") == sorted(P_LABOR),
            (calls["n"], len(core_mixin._META_DATA_CACHE), gz_labor.get("permissions")),
        )
        gz_view_again = meta_for(gz_user, P_VIEW)
        check(
            "切回原权限命中自己的外层缓存，权限列表不串",
            calls["n"] == 2
            and gz_view_again == gz_meta
            and gz_view_again.get("permissions") == sorted(P_VIEW),
            (calls["n"], gz_view_again.get("permissions")),
        )

        print("== 2. user / branch / 选仓 / 权限范围隔离 ==")
        gz_selected = dict(gz_user, selected_warehouse="WMWHSE2")
        sel_meta = meta_for(gz_selected, P_VIEW)
        check(
            "选仓后 data_range 只反映所选仓",
            (sel_meta["data_range"]["min"], sel_meta["data_range"]["max"]) == ("2026-12-25", "2026-12-25"),
            sel_meta.get("data_range"),
        )
        check(
            "选仓后 warehouses 选项仍给账号全部可见仓",
            sorted(w["code"] for w in sel_meta.get("warehouses", [])) == ["WMWHSE1", "WMWHSE2"],
            sel_meta.get("warehouses"),
        )
        check(
            "选仓后 outbound_updated_at 只取所选仓",
            sel_meta.get("outbound_updated_at") == "2026-12-29 11:00:00",
            sel_meta.get("outbound_updated_at"),
        )
        check(
            "广州账号未选仓 data_range 覆盖本分公司两仓",
            (gz_meta["data_range"]["min"], gz_meta["data_range"]["max"]) == ("2026-12-24", "2026-12-25"),
            gz_meta.get("data_range"),
        )
        check(
            "广州账号 outbound_updated_at 取本分公司各仓最大",
            gz_meta.get("outbound_updated_at") == "2026-12-29 11:00:00",
            gz_meta.get("outbound_updated_at"),
        )
        check(
            "广州账号 warehouses/versions 不含别家仓",
            sorted(w["code"] for w in gz_meta.get("warehouses", [])) == ["WMWHSE1", "WMWHSE2"]
            and set(gz_meta.get("versions", {}).keys()) == {"WMWHSE1", "WMWHSE2"},
            (gz_meta.get("warehouses"), gz_meta.get("versions")),
        )
        check(
            "华东账号只看到自己的仓与数据",
            sorted(w["code"] for w in hd_meta.get("warehouses", [])) == ["WMWHSE3"]
            and set(hd_meta.get("versions", {}).keys()) == {"WMWHSE3"}
            and (hd_meta["data_range"]["min"], hd_meta["data_range"]["max"]) == ("2026-12-26", "2026-12-26")
            and hd_meta.get("outbound_updated_at") == "2026-12-29 12:00:00",
            (hd_meta.get("warehouses"), hd_meta.get("versions"), hd_meta.get("data_range")),
        )
        hq_meta = meta_for(admin, P_HQ_A)
        all_codes = sorted(r["code"] for r in conn.execute("SELECT code FROM wh_warehouse"))
        hq_wh = {w["code"]: w for w in hq_meta.get("warehouses", [])}
        check(
            "总部看到全部仓库选项（仅 3 个启用）与全局数据",
            sorted(hq_wh.keys()) == all_codes
            and sorted(c for c, w in hq_wh.items() if w.get("enabled")) == ["WMWHSE1", "WMWHSE2", "WMWHSE3"]
            and set(hq_meta.get("versions", {}).keys()) == set(all_codes)
            and (hq_meta["data_range"]["min"], hq_meta["data_range"]["max"]) == ("2026-12-24", "2026-12-26")
            and hq_meta.get("outbound_updated_at") == "2026-12-29 12:00:00",
            (sorted(hq_wh.keys()), hq_meta.get("data_range"), hq_meta.get("outbound_updated_at")),
        )
        hq_b = meta_for(admin2, P_HQ_B)
        check(
            "总部同仓库范围不同权限响应各自权限且不串",
            hq_b.get("permissions") == sorted(P_HQ_B)
            and hq_meta.get("permissions") == sorted(P_HQ_A)
            and hq_b.get("warehouses") == hq_meta.get("warehouses"),
            (hq_b.get("permissions"), hq_meta.get("permissions")),
        )
        hq_inner = [k for k in core_mixin._META_DATA_CACHE.keys() if k[1] == ("hq",) and k[0] == today]
        check("总部不同账号同 scope 共享一份内层数据", len(hq_inner) == 1, hq_inner)

        before = {c: db.get_version(conn, db.warehouse_scope(c)) for c in ("WMWHSE1", "WMWHSE2", "WMWHSE3")}
        g0 = db.get_version(conn)
        db.bump_version(conn, [db.warehouse_scope("WMWHSE1")])
        conn.commit()
        clear_caches()
        gz_after = meta_for(gz_user, P_VIEW)
        hq_after = meta_for(admin, P_HQ_A)
        hd_after = meta_for(hd_user, P_VIEW)
        check(
            "meta.version 为现取全局版本",
            gz_after.get("version") == g0 + 1 and hq_after.get("version") == g0 + 1 and hd_after.get("version") == g0 + 1,
            (g0, gz_after.get("version"), hq_after.get("version")),
        )
        check(
            "meta.versions 只推进对应仓，不串其他仓",
            gz_after.get("versions", {}).get("WMWHSE1") == before["WMWHSE1"] + 1
            and gz_after.get("versions", {}).get("WMWHSE2") == before["WMWHSE2"]
            and hd_after.get("versions", {}).get("WMWHSE3") == before["WMWHSE3"]
            and hq_after.get("versions", {}).get("WMWHSE1") == before["WMWHSE1"] + 1,
            (before, gz_after.get("versions"), hd_after.get("versions"), hq_after.get("versions")),
        )

        print("== 3. 容量有界 + LRU 淘汰 ==")
        check(
            "缓存容量上限为明确的有界常量",
            isinstance(core_mixin._META_CACHE_MAX, int)
            and 0 < core_mixin._META_CACHE_MAX <= 1024
            and isinstance(core_mixin._META_DATA_CACHE_MAX, int)
            and 0 < core_mixin._META_DATA_CACHE_MAX <= 1024,
            (core_mixin._META_CACHE_MAX, core_mixin._META_DATA_CACHE_MAX),
        )
        core_mixin._META_CACHE_MAX = 2
        core_mixin._META_DATA_CACHE_MAX = 2
        try:
            day = {"v": "2030-01-01"}
            db.today_str = lambda: day["v"]
            clear_caches()
            calls["n"] = 0
            meta_for(gz_user, P_VIEW)  # D1 miss
            day["v"] = "2030-01-02"
            meta_for(gz_user, P_VIEW)  # D2 miss
            day["v"] = "2030-01-01"
            meta_for(gz_user, P_VIEW)  # D1 外层命中，刷新 LRU
            day["v"] = "2030-01-03"
            meta_for(gz_user, P_VIEW)  # D3 miss，淘汰 D2
            outer_today = [k[0] for k in core_mixin._META_CACHE.keys()]
            check(
                "外层缓存超出容量淘汰最久未使用条目",
                len(core_mixin._META_CACHE) == 2 and set(outer_today) == {"2030-01-01", "2030-01-03"},
                outer_today,
            )
            day["v"] = "2030-01-04"
            meta_for(gz_user, P_VIEW)  # D4 miss，淘汰 D1
            outer_today = [k[0] for k in core_mixin._META_CACHE.keys()]
            check(
                "继续写入不无界增长，按 LRU 继续淘汰",
                len(core_mixin._META_CACHE) == 2 and set(outer_today) == {"2030-01-03", "2030-01-04"},
                outer_today,
            )
            check("内层缓存同样有界", len(core_mixin._META_DATA_CACHE) <= 2, len(core_mixin._META_DATA_CACHE))

            clear_caches()
            calls["n"] = 0
            warehouses.install_session_scope(conn, gz_user, tables=warehouses.READ_SCOPE_TABLES)
            v = db.get_version(conn)
            core_mixin._meta_data(conn, v, "E1", gz_scope)
            core_mixin._meta_data(conn, v, "E2", gz_scope)
            core_mixin._meta_data(conn, v, "E1", gz_scope)  # 命中 -> E1 最近使用
            core_mixin._meta_data(conn, v, "E3", gz_scope)  # 超容量 -> 淘汰 E2
            inner_today = sorted(k[0] for k in core_mixin._META_DATA_CACHE.keys())
            check(
                "内层缓存命中刷新 LRU，超容量淘汰最久未使用条目",
                inner_today == ["E1", "E3"] and len(core_mixin._META_DATA_CACHE) == 2,
                inner_today,
            )
        finally:
            core_mixin._META_CACHE_MAX = old_outer_max
            core_mixin._META_DATA_CACHE_MAX = old_data_max
            db.today_str = real_today

        print("== 4. TTL 过期（假时钟） ==")

        class FakeClock(object):
            def __init__(self):
                self.t = 1000.0

            def monotonic(self):
                return self.t

        clock = FakeClock()
        core_mixin.time = clock
        try:
            clear_caches()
            calls["n"] = 0
            first = meta_for(gz_user, P_VIEW)
            check("TTL 起点首次请求计算一次", calls["n"] == 1, calls["n"])
            clock.t = 1029.9
            second = meta_for(gz_user, P_VIEW)
            check("外层 TTL 内命中不重算", calls["n"] == 1 and second == first, calls["n"])
            clock.t = 1030.0
            third = meta_for(gz_user, P_VIEW)
            check("外层 TTL 到期后重新计算", calls["n"] == 2 and third == first, calls["n"])
            timestamps = [v[0] for v in core_mixin._META_CACHE.values()]
            check("到期重算后外层缓存时间戳更新", bool(timestamps) and all(ts == 1030.0 for ts in timestamps), timestamps)

            clear_caches()
            calls["n"] = 0
            warehouses.install_session_scope(conn, gz_user, tables=warehouses.READ_SCOPE_TABLES)
            v = db.get_version(conn)
            clock.t = 2000.0
            core_mixin._meta_data(conn, v, "T1", gz_scope)
            clock.t = 2029.9
            core_mixin._meta_data(conn, v, "T1", gz_scope)
            check("内层 TTL 内命中", calls["n"] == 1, calls["n"])
            clock.t = 2030.0
            core_mixin._meta_data(conn, v, "T1", gz_scope)
            check("内层 TTL 到期后重算", calls["n"] == 2, calls["n"])

            clear_caches()
            calls["n"] = 0
            clock.t = 3000.0
            first = meta_for(gz_user, P_VIEW)
            clock.t = 3010.0
            core_mixin._META_DATA_CACHE.clear()
            core_mixin._meta_data(conn, db.get_version(conn), db.today_str(), gz_scope)
            check("内层单独刷新后计数为2", calls["n"] == 2, calls["n"])
            clock.t = 3031.0
            second = meta_for(gz_user, P_VIEW)
            check(
                "外层到期时复用仍新鲜的内层缓存，不重复重查询",
                calls["n"] == 2 and second == first,
                calls["n"],
            )
        finally:
            core_mixin.time = real_time

        print("== 5. 并发下不串缓存 ==")
        rules.biz_dates = real_biz_dates
        clear_caches()
        jobs = [
            (gz_user, P_VIEW, "2026-12-29 11:00:00", "2026-12-24", "2026-12-25", ["WMWHSE1", "WMWHSE2"]),
            (gz_user, P_VIEW, "2026-12-29 11:00:00", "2026-12-24", "2026-12-25", ["WMWHSE1", "WMWHSE2"]),
            (hd_user, P_VIEW, "2026-12-29 12:00:00", "2026-12-26", "2026-12-26", ["WMWHSE3"]),
            (hd_user, P_VIEW, "2026-12-29 12:00:00", "2026-12-26", "2026-12-26", ["WMWHSE3"]),
            (gz_selected, P_VIEW, "2026-12-29 11:00:00", "2026-12-25", "2026-12-25", ["WMWHSE1", "WMWHSE2"]),
            (gz_selected, P_VIEW, "2026-12-29 11:00:00", "2026-12-25", "2026-12-25", ["WMWHSE1", "WMWHSE2"]),
        ]
        errors = []
        err_lock = threading.Lock()

        def worker(user, perms, expect_out, expect_min, expect_max, expect_codes, start):
            tconn = None
            try:
                tconn = sqlite3.connect(db.DB_PATH, timeout=20, isolation_level=None)
                tconn.row_factory = sqlite3.Row
                warehouses.install_session_scope(tconn, user, tables=warehouses.READ_SCOPE_TABLES)
                start.wait(10)
                for _ in range(30):
                    handle = FakeMeta(tconn, user, perms)
                    handle.api_meta(None, None)
                    res = handle.result or {}
                    got_codes = sorted(w["code"] for w in res.get("warehouses", []))
                    got_range = (res.get("data_range", {}).get("min"), res.get("data_range", {}).get("max"))
                    if (
                        res.get("outbound_updated_at") != expect_out
                        or got_range != (expect_min, expect_max)
                        or got_codes != expect_codes
                    ):
                        raise AssertionError(
                            "scope result mismatch: out=%r range=%r codes=%r"
                            % (res.get("outbound_updated_at"), got_range, got_codes)
                        )
            except Exception as exc:  # noqa: BLE001 - 测试收集线程内异常
                with err_lock:
                    errors.append(repr(exc))
            finally:
                if tconn is not None:
                    tconn.close()

        start = threading.Barrier(len(jobs))
        threads = [threading.Thread(target=worker, args=job + (start,)) for job in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        check(
            "多线程并发请求各自 scope 结果不串仓、不抛异常",
            not errors and all(not t.is_alive() for t in threads),
            errors[:3],
        )
        check(
            "并发下缓存条目不超过容量上限",
            len(core_mixin._META_CACHE) <= old_outer_max and len(core_mixin._META_DATA_CACHE) <= old_data_max,
            (len(core_mixin._META_CACHE), len(core_mixin._META_DATA_CACHE)),
        )
    finally:
        rules.biz_dates = real_biz_dates
        db.today_str = real_today
        core_mixin.time = real_time
        core_mixin._META_CACHE_MAX = old_outer_max
        core_mixin._META_DATA_CACHE_MAX = old_data_max
        clear_caches()
        try:
            if conn is not None:
                warehouses.clear_session_scope(conn)
                conn.close()
        except Exception:
            pass
        db.DB_PATH = old_db_path
        db.DATA_DIR = old_data_dir
        db._local.conn = old_local_conn
        shutil.rmtree(tmp, ignore_errors=True)

    if FAILS:
        print("失败：%d 项" % len(FAILS))
        sys.exit(1)
    print("全部通过。")


if __name__ == "__main__":
    main()
