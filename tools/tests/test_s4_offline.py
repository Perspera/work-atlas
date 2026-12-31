# -*- coding: utf-8 -*-
"""S4 离线修订验证：reader 角色防御、L2 版本校验、排产单并发排队与分片写回。"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from api import runtime  # noqa: E402
from backend import server  # noqa: E402
from backend.core import db, l2cache  # noqa: E402
from backend.domain import widgets  # noqa: E402
from backend.planning import jobs, schema as plan_schema  # noqa: E402


def _request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=payload, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read()
    out = (resp.status, dict(resp.getheaders()), raw)
    conn.close()
    return out


def test_reader_role():
    work = tempfile.mkdtemp(prefix="wa_s4_role_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None),
           server.SERVER_ROLE, getattr(db, "SERVER_ROLE", "primary"))
    old_log = runtime.LOG_PATH
    srv = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        db.init_db()
        runtime.LOG_PATH = os.path.join(work, "server.log")
        server.SERVER_ROLE = "reader"
        db.SERVER_ROLE = "reader"
        srv = server.DashboardHTTPServer(("127.0.0.1", 0), server.Handler)
        srv.daemon_threads = True
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        status, _h, _r = _request(port, "GET", "/api/health")
        assert status == 200
        status, _h, raw = _request(port, "GET", "/api/bootstrap")
        assert status == 200 and json.loads(raw)["me"]["setup"] is True
        # 写请求在只读节点防御性拒绝 503
        status, _h, _r = _request(port, "POST", "/api/login", {"username": "a", "password": "b"})
        assert status == 503, status
        status, _h, _r = _request(port, "PUT", "/api/order-groups/G1", {"note": "x"})
        assert status == 503, status
        # SSE 不落只读节点
        status, _h, _r = _request(port, "GET", "/api/events")
        assert status == 503, status
        # 只读 POST 允许放行（通过角色检查后按未登录/未初始化返回 401）
        status, _h, _r = _request(port, "POST", "/api/widgets/batch", {"items": []})
        assert status != 503, status
        assert server._parse_arg(["--role=reader"], "role") == "reader"
        assert server._parse_arg(["--role", "primary"], "role") == "primary"
    finally:
        runtime.LOG_PATH = old_log
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(db._local, "conn", None) is not None:
                db._local.conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old[:3]
        server.SERVER_ROLE = old[3]
        db.SERVER_ROLE = old[4]


def test_l2_version_and_reader_l1():
    work = tempfile.mkdtemp(prefix="wa_s4_l2_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None), getattr(db, "SERVER_ROLE", "primary"))
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        db.init_db()
        l2cache.put("ver-key", {"v": 1}, 60, version="42")
        hit = l2cache.get("ver-key")
        assert hit and hit[1] == {"v": 1} and hit[2] == "42", hit
        l2cache.put("plain-key", {"a": 1}, 60)
        assert l2cache.get("plain-key")[2] == ""

        # 只读节点 L1 命中前校验 data_version：版本变化后必须重算
        widgets._CACHE.clear()
        widgets._CACHE_VERSIONS.clear()
        db.SERVER_ROLE = "reader"
        calls = []
        key = "s4-reader-key"
        widgets._cache_compute(key, lambda: calls.append(1) or {"v": len(calls)}, version="1")
        widgets._cache_compute(key, lambda: calls.append(1) or {"v": len(calls)}, version="1")
        assert len(calls) == 1, calls
        widgets._cache_compute(key, lambda: calls.append(1) or {"v": len(calls)}, version="2")
        assert len(calls) == 2, calls
        widgets._CACHE.clear()
        widgets._CACHE_VERSIONS.clear()
    finally:
        db.DB_PATH, db.DATA_DIR, db._local.conn = old[:3]
        db.SERVER_ROLE = old[3]
        shutil.rmtree(work, ignore_errors=True)


def test_planning_queue_and_chunked_write():
    work = tempfile.mkdtemp(prefix="wa_s4_plan_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    old_compute = jobs.engine.compute_run
    conn = None
    try:
        db.DATA_DIR = work
        db.DB_PATH = os.path.join(work, "dashboard.db")
        db._local.conn = None
        conn = db.init_db()
        plan_schema.ensure_schema(conn)
        run_ids = []
        for idx in range(2):
            cur = conn.execute(
                "INSERT INTO plan_run(period, warehouse, status, plan_version, created_by, "
                "created_by_name, created_at) VALUES('2026-12','华南分仓','draft','v1.0',1,'tester',?)",
                (db.now_str(),),
            )
            run_ids.append(cur.lastrowid)
        conn.commit()
        jobs._QUEUE.clear()
        jobs._ACTIVE["run_id"] = None
        jobs._ACTIVE["thread"] = None
        gates = {rid: threading.Event() for rid in run_ids}
        started = []

        def fake_compute(c, run, config, progress=None):
            rid = run["id"]
            started.append(rid)
            gates[rid].wait(5)
            return {"parts": rid}

        jobs.engine.compute_run = fake_compute
        jobs.start(run_ids[0], {}, conn=conn)
        assert conn.execute("SELECT status FROM plan_run WHERE id=?", (run_ids[0],)).fetchone()[0] == "computing"
        jobs.start(run_ids[1], {}, conn=conn)
        row = conn.execute("SELECT status, progress_message FROM plan_run WHERE id=?", (run_ids[1],)).fetchone()
        assert row[0] == "queued" and "排队中" in (row[1] or ""), dict(row)
        # 同一排队中的 run 不允许重复提交
        try:
            jobs.start(run_ids[1], {}, conn=conn)
            raise AssertionError("expected ValueError")
        except ValueError:
            pass
        # 放行第一个：第二个自动出队执行并完成（FIFO）
        gates[run_ids[0]].set()
        deadline = time.time() + 8
        while time.time() < deadline:
            statuses = [conn.execute("SELECT status FROM plan_run WHERE id=?", (rid,)).fetchone()[0]
                        for rid in run_ids]
            if statuses == ["ready", "ready"]:
                break
            time.sleep(0.05)
        assert started == run_ids, started
        assert statuses == ["ready", "ready"], statuses

        # 分片短事务写回
        lines = [(run_ids[0], "P%d" % i) for i in range(5)]
        jobs.engine.write_plan_lines_chunked(
            conn, run_ids[0], "INSERT INTO plan_line(run_id, part_code) VALUES(?,?)", lines,
            chunk_size=2, pause=0,
        )
        count = conn.execute("SELECT COUNT(*) FROM plan_line WHERE run_id=?", (run_ids[0],)).fetchone()[0]
        assert count == 5, count

        # 重启恢复：queued 与 computing 都标记 failed
        conn.execute("UPDATE plan_run SET status='queued' WHERE id=?", (run_ids[0],))
        conn.execute("UPDATE plan_run SET status='computing' WHERE id=?", (run_ids[1],))
        conn.commit()
        assert plan_schema.recover(conn) == 2
        statuses = [conn.execute("SELECT status FROM plan_run WHERE id=?", (rid,)).fetchone()[0]
                    for rid in run_ids]
        assert statuses == ["failed", "failed"], statuses
    finally:
        jobs.engine.compute_run = old_compute
        jobs._QUEUE.clear()
        jobs._ACTIVE["run_id"] = None
        jobs._ACTIVE["thread"] = None
        try:
            db.close_staging()
        except Exception:  # noqa: BLE001
            pass
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
        db.DB_PATH, db.DATA_DIR, db._local.conn = old
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    test_reader_role()
    test_l2_version_and_reader_l1()
    test_planning_queue_and_chunked_write()
    print("test_s4_offline: passed")
