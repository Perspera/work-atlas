# -*- coding: utf-8 -*-
"""dm_sync M1 流程测试：令牌、机器接口、台账状态机、机器人端到端（假 MCP/假云）。"""
import json
import logging
import os
import shutil
import sys
import tempfile
import contextlib
import io

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.dm_sync_mixin import DmSyncMixin  # noqa: E402
from api.routes import ROUTES  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from backend.core import db  # noqa: E402
from backend.dm_sync import ledger, token as dm_token  # noqa: E402
from tools.dm_sync import cli, normalize, registry, runner  # noqa: E402
from tools.dm_sync.resilience import FatalRemoteError, RetryPolicy, TransientRemoteError  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


class FakeMcpClient:
    def __init__(self, raw_rows=None, error=None):
        self.raw_rows = raw_rows or []
        self.error = error
        self.initialized = False
        self.sql = None

    def initialize(self):
        self.initialized = True
        return {"name": "fake"}

    def query_direct(self, sql, ds_id, max_rows, timeout=None):
        self.sql = sql
        if self.error:
            raise self.error
        return [dict(row) for row in self.raw_rows]


class FakeLedgerCloud:
    """用本地台账函数代替 HTTP 云端，跑通机器人端到端。"""

    def __init__(self, conn):
        self.conn = conn
        self.created = []
        self.chunks = []
        self.finalized = []
        self.failures = []

    def create_batch(self, payload):
        self.created.append(payload)
        try:
            return ledger.create_batch(self.conn, payload)
        except ledger.LedgerError as exc:
            raise FatalRemoteError(str(exc)) from None

    def add_chunk(self, run_id, payload):
        self.chunks.append((run_id, payload))
        try:
            return ledger.add_chunk(self.conn, run_id, payload)
        except ledger.LedgerError as exc:
            if exc.status == 409:
                raise FatalRemoteError(str(exc)) from None
            raise

    def finalize(self, run_id, payload):
        self.finalized.append((run_id, payload))
        try:
            return ledger.finalize_batch(self.conn, run_id, payload)
        except ledger.LedgerError as exc:
            if exc.status == 409:
                raise FatalRemoteError(str(exc)) from None
            raise

    def report_failure(self, payload):
        self.failures.append(payload)
        return ledger.record_failure(self.conn, payload)


class FinalizeTimeoutCloud(FakeLedgerCloud):
    """finalize 在服务端已提交但响应超时；用于验证探测性 apply 恢复。"""

    def __init__(self, conn, apply_mode="ok"):
        super().__init__(conn)
        self.apply_mode = apply_mode
        self.apply_calls = []

    def finalize(self, run_id, payload):
        super().finalize(run_id, payload)
        raise TransientRemoteError("timed out（已重试 1 次）")

    def apply_batch(self, run_id):
        self.apply_calls.append(run_id)
        if self.apply_mode == "error":
            raise FatalRemoteError("HTTP 409 批次尚未提交")
        if self.apply_mode == "not_applied":
            return {"status": "failed"}
        return {"status": "applied", "duplicate": False,
                "applied_at": "2026-12-30 09:40:00", "applied_by": "dm_sync",
                "counts": {"inserted": 5, "updated": 0}}


def ship_raw_rows(manifest, n=5):
    cmap = registry.raw_columns_for(manifest)
    rows = []
    for i in range(n):
        raw = {cmap[col]: "x" for col in manifest["columns"]}
        raw[cmap["订单日期"]] = "2026-12-01"
        raw[cmap["订单数量"]] = str(i + 1)
        raw[cmap["拣货数量"]] = "1"
        raw[cmap["出库数量"]] = "1"
        raw[cmap["金额"]] = "10.50"
        for field in manifest["key_fields"]:
            if field == "外部单号":
                raw[cmap[field]] = "E%04d" % i
            elif field == "外部行号":
                raw[cmap[field]] = "1"
            elif field == "状态":
                raw[cmap[field]] = "已全部发运"
            else:
                raw[cmap[field]] = "K%d" % i
        rows.append(raw)
    return rows


def make_create_payload(query, wh, rows, ws, we, salt=""):
    m = query["manifest"]
    digest = runner.rows_sha256(rows)
    run_id = runner.compute_run_id(m["code"], wh["code"], wh["schema"], ws, we, digest, salt)
    return {
        "run_id": run_id, "query_code": m["code"], "warehouse_code": wh["code"],
        "schema_name": wh["schema"], "ds_id": m["ds_id"], "mode": m["mode"],
        "target_table": m.get("target_table") or None,
        "window_start": ws, "window_end": we,
        "expected_rows": len(rows), "total_chunks": (len(rows) + 1) // 2 if rows else 0,
        "rows_sha256": digest, "columns": m["columns"], "key_fields": m["key_fields"],
        "catalog": m,
    }


class FakeMachine(DmSyncMixin):
    def __init__(self, conn, body=None, headers=None, path=""):
        self.conn = conn
        self.body = body
        self.headers = headers or {}
        self.path = path
        self.user = None
        self.result = None
        self.http_status = None

    def client_ip(self):
        return "127.0.0.1"

    def read_json(self):
        if isinstance(self.body, (bytes, bytearray)):
            return json.loads(self.body.decode("utf-8"))
        return self.body

    def json_out(self, obj, status=200, headers=None):
        self.result = obj
        self.http_status = status


def call_machine(conn, path, payload, token=None, method="POST"):
    headers = {}
    if token is not None:
        headers["X-DM-Token"] = token
    handler = FakeMachine(conn, payload, headers, path)
    try:
        handled = handler.handle_dm_sync_machine(method, path)
        return handled, handler, None
    except ApiError as exc:
        return False, handler, exc


def main():
    tmp = tempfile.mkdtemp(prefix="dm_sync_flow_")
    old_db = (db.DB_PATH, db.DATA_DIR)
    old_conn = getattr(db._local, "conn", None)
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()
        logger = logging.getLogger("dm_sync_test")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.propagate = False

        queries = registry.discover_queries()
        by_code = {q["manifest"]["code"]: q for q in queries}
        ship = by_code["ship_tracking"]
        whs = registry.load_warehouses()
        wh1, wh2, wh3, wh4 = whs[0], whs[1], whs[2], whs[3]
        ws, we = "2026-12-01 00:00:00", "2026-12-11 00:00:00"
        row_objs = normalize.normalize_rows(ship_raw_rows(ship["manifest"], 5), ship["manifest"])

        print("== 路由已接入 ==")
        routes = {name for _verb, _pat, name in ROUTES}
        for name in ("api_dm_sync_token_get", "api_dm_sync_token_rotate", "api_dm_sync_catalog",
                     "api_dm_sync_state", "api_dm_sync_batches", "api_dm_sync_batch_detail"):
            check("路由 " + name, name in routes)

        print("== 令牌 ==")
        check("初始未配置", dm_token.verify(conn, "x" * 40) is None)
        rotated = dm_token.rotate(conn)
        tok = rotated["token"]
        check("轮换返回明文且足够长", isinstance(tok, str) and len(tok) >= 20)
        st = dm_token.status(conn)
        check("状态不回传明文/摘要", st["configured"] is True and tok not in json.dumps(st) and "hash" not in json.dumps(st), st)
        check("正确令牌通过", dm_token.verify(conn, tok) is True)
        check("错误/过短令牌失败", dm_token.verify(conn, "z" * 40) is False and dm_token.verify(conn, "short") is False)

        print("== 机器接口鉴权 ==")
        handled, _h, err = call_machine(conn, "/api/dm-sync/batches", {}, token=None)
        check("缺令牌 401", err is not None and err.status == 401, err.message if err else "")
        handled, _h, err = call_machine(conn, "/api/dm-sync/batches", {}, token="z" * 40)
        check("错令牌 401", err is not None and err.status == 401)
        handled, _h, err = call_machine(conn, "/api/dm-sync/batches", {}, token=tok, method="GET")
        check("GET 不走机器入口", handled is False and err is None)
        check("机器入口不影响令牌", dm_token.verify(conn, tok) is True)
        read_h = FakeMachine(conn, None, {"X-DM-Token": tok}, "/api/dm-sync/state")
        read_h.api_dm_sync_state(None, {})
        check("机器人令牌可只读查询 state", isinstance(read_h.result, dict) and "states" in read_h.result)
        bad_read = FakeMachine(conn, None, {"X-DM-Token": "z" * 40}, "/api/dm-sync/state")
        try:
            bad_read.api_dm_sync_state(None, {})
            check("机器人令牌读接口错令牌 401", False)
        except ApiError as exc:
            check("机器人令牌读接口错令牌 401", exc.status == 401)

        print("== 机器人 dry-run（不写台账） ==")
        raw5 = ship_raw_rows(ship["manifest"], 5)
        dry = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh1["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=True,
            dm_client_factory=lambda timeout: FakeMcpClient(raw5), logger=logger,
        )
        dtask = dry["tasks"][0]
        check("dry-run 任务成功", dry["summary"] == {"tasks": 1, "ok": 1, "failed": 0}, dry["summary"])
        check("dry-run 输出统计", dtask["status"] == "dry-run-ok" and dtask["expected_rows"] == 5
              and dtask["total_chunks"] == 3 and dtask["duplicate"]["duplicate_key_groups"] == 0, dtask)
        check("dry-run 不写批次", conn.execute("SELECT COUNT(*) AS n FROM dm_sync_batches").fetchone()["n"] == 0)

        print("== 机器人端到端：5行分3片提交 ==")
        cloud = FakeLedgerCloud(conn)
        real = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh1["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=False,
            cloud=cloud, dm_client_factory=lambda timeout: FakeMcpClient(raw5), logger=logger,
            schedule_utc_offset="+08:00",
        )
        rtask = real["tasks"][0]
        check("端到端提交成功", real["summary"] == {"tasks": 1, "ok": 1, "failed": 0}
              and rtask["status"] == "committed" and rtask["stored_rows"] == 5 and rtask["total_chunks"] == 3, rtask)
        check("3 个分片和 1 次 finalize", len(cloud.chunks) == 3 and len(cloud.finalized) == 1)
        run_id = rtask["run_id"]
        batch = ledger.get_batch(conn, run_id)
        check("批次明细 39列/5行/已提交", batch["status"] == "committed" and batch["stored_rows"] == 5
              and len(batch["columns"]) == 39 and batch["committed_at"], batch["status"])
        check("机器人把窗口时区随创建批次上报并持久化",
              cloud.created[0].get("schedule_utc_offset") == "+08:00"
              and batch.get("schedule_utc_offset") == "+08:00", batch.get("schedule_utc_offset"))
        check("明细不泄露 manifest_json 字段拼写", batch["manifest"]["code"] == "ship_tracking" and len(batch["chunks"]) == 3)
        stage = db.staging_connect()
        rows_db = stage.execute("SELECT row_json FROM dm_sync_rows WHERE run_id=? ORDER BY row_index", (run_id,)).fetchall()
        parsed_db_rows = [json.loads(r["row_json"]) for r in rows_db]
        check("落地5行且字段齐全", len(rows_db) == 5
              and all(set(r.keys()) == set(ship["manifest"]["columns"]) for r in parsed_db_rows)
              and parsed_db_rows[0]["订单数量"] == "1" and parsed_db_rows[4]["订单数量"] == "5")
        check("chunks 正文已清空", stage.execute("SELECT COUNT(*) AS n FROM dm_sync_chunks WHERE run_id=? AND rows_json<>''", (run_id,)).fetchone()["n"] == 0)
        st_rows = conn.execute("SELECT * FROM dm_sync_state WHERE query_code='ship_tracking' AND warehouse_code=?", (wh1["code"],)).fetchall()
        check("state 记录成功且清零失败", len(st_rows) == 1 and st_rows[0]["last_success_at"] and st_rows[0]["consecutive_failures"] == 0 and st_rows[0]["last_error"] == "")
        check("catalog 已登记查询", any(x["query_code"] == "ship_tracking" for x in ledger.list_catalog(conn)))

        print("== 同数据重跑幂等 ==")
        real2 = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh1["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=False,
            cloud=cloud, dm_client_factory=lambda timeout: FakeMcpClient(raw5), logger=logger,
        )
        rt2 = real2["tasks"][0]
        check("重跑识别已提交批次", rt2["status"] == "committed" and rt2.get("duplicate_batch") is True and rt2["run_id"] == run_id, rt2)
        check("重跑不再上传分片", len(cloud.chunks) == 3 and len(cloud.finalized) == 1)
        check("重跑不新增批次", conn.execute("SELECT COUNT(*) AS n FROM dm_sync_batches").fetchone()["n"] == 1)

        print("== 机器人失败路径：DM 报错 ==")
        fail_run = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh1["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=False,
            cloud=cloud, dm_client_factory=lambda timeout: FakeMcpClient(error=FatalRemoteError("SQL 语法错误")),
            logger=logger,
        )
        ft = fail_run["tasks"][0]
        check("DM 失败被打包为 task failed", ft["status"] == "failed" and "DM 取数/规范化失败" in ft["error"], ft)
        check("DM 失败向台账报告", len(cloud.failures) == 1 and "SQL 语法错误" in cloud.failures[0]["error"])

        print("== 台账状态机：分片幂等/内容冲突/不完整提交 ==")
        normalized3 = normalize.normalize_rows(ship_raw_rows(ship["manifest"], 3), ship["manifest"])
        payload = make_create_payload(ship, wh2, normalized3, ws, we, salt="ledger")
        # make_create_payload 用2行/片，这里改为2片：2+1
        created = ledger.create_batch(conn, payload)
        rid = payload["run_id"]
        check("create staging", created["status"] == "staging" and created["duplicate"] is False and created["total_chunks"] == 2)
        again = ledger.create_batch(conn, payload)
        check("create 同参数幂等", again["duplicate"] is True and again["status"] == "staging")
        chunk0 = {"chunk_index": 0, "row_start": 0, "rows": normalized3[:2]}
        c0 = ledger.add_chunk(conn, rid, chunk0)
        c0b = ledger.add_chunk(conn, rid, chunk0)
        check("chunk 同内容幂等", c0["duplicate"] is False and c0b["duplicate"] is True and c0b["received_chunks"] == 1)
        bad_chunk = {"chunk_index": 0, "row_start": 0, "rows": normalized3[1:3]}
        try:
            ledger.add_chunk(conn, rid, bad_chunk)
            check("chunk 内容不同 409", False)
        except ledger.LedgerError as exc:
            check("chunk 内容不同 409", exc.status == 409)
        try:
            ledger.finalize_batch(conn, rid, {"row_count": 3, "total_chunks": 2, "rows_sha256": runner.rows_sha256(normalized3)})
            check("缺少分片 finalize 拒绝", False)
        except ledger.LedgerError as exc:
            check("缺少分片 finalize 拒绝且 422", exc.status == 422 and "分片数不完整" in exc.message, exc.message)
        failed_batch = conn.execute("SELECT * FROM dm_sync_batches WHERE run_id=?", (rid,)).fetchone()
        check("校验失败整批标记 failed", failed_batch["status"] == "failed" and "分片数不完整" in failed_batch["error"])
        check("failed 批次不写正式行", stage.execute("SELECT COUNT(*) AS n FROM dm_sync_rows WHERE run_id=?", (rid,)).fetchone()["n"] == 0)
        st2 = conn.execute("SELECT * FROM dm_sync_state WHERE query_code='ship_tracking' AND warehouse_code=?", (wh2["code"],)).fetchone()
        check("state 记失败次数=1", st2["consecutive_failures"] == 1 and "分片数不完整" in st2["last_error"], dict(st2))
        try:
            ledger.finalize_batch(conn, rid, {"row_count": 3})
            check("failed 批次不能提交", False)
        except ledger.LedgerError as exc:
            check("failed 批次不能提交", exc.status == 409)
        failure_again = ledger.record_failure(conn, {"query_code": "ship_tracking", "warehouse_code": wh2["code"],
                                                     "run_id": rid, "error": "重复回报"})
        st3 = conn.execute("SELECT * FROM dm_sync_state WHERE query_code='ship_tracking' AND warehouse_code=?", (wh2["code"],)).fetchone()
        check("失败已记录不重复累加", failure_again.get("duplicate") is True and st3["consecutive_failures"] == 1, failure_again)

        print("== 正确分片可提交 + 提交幂等 ==")
        payload2 = make_create_payload(ship, wh3, normalized3, ws, we, salt="ledger-ok")
        rid2 = payload2["run_id"]
        ledger.create_batch(conn, payload2)
        ledger.add_chunk(conn, rid2, {"chunk_index": 0, "row_start": 0, "rows": normalized3[:2]})
        ledger.add_chunk(conn, rid2, {"chunk_index": 1, "row_start": 2, "rows": normalized3[2:]})
        fin = ledger.finalize_batch(conn, rid2, {"row_count": 3, "total_chunks": 2, "rows_sha256": payload2["rows_sha256"]})
        check("分片齐全提交成功", fin["status"] == "committed" and fin["stored_rows"] == 3 and fin["duplicate"] is False, fin)
        fin2 = ledger.finalize_batch(conn, rid2, {"row_count": 3, "total_chunks": 2, "rows_sha256": payload2["rows_sha256"]})
        check("重复 finalize 幂等", fin2["duplicate"] is True and fin2["stored_rows"] == 3)
        try:
            ledger.finalize_batch(conn, rid2, {"row_count": 99})
            check("已提交后不同声明 409", False)
        except ledger.LedgerError as exc:
            check("已提交后不同声明 409", exc.status == 409)
        late = ledger.record_failure(conn, {"query_code": "ship_tracking", "warehouse_code": wh3["code"], "run_id": rid2, "error": "迟到失败"})
        check("迟到失败不回退已提交批次", late.get("ignored") is True and ledger.get_batch(conn, rid2)["status"] == "committed")

        print("== 机器接口：真实 ledger 调用 ==")
        # 此时令牌已配置；先测未配置场景在另一个临时库中做不便，已有 verify None；此处测 503 需要未配置 DB 分支，略。
        payload3 = make_create_payload(ship, wh4, normalized3, ws, we, salt="mixin")
        rid3 = payload3["run_id"]
        handled, h, err = call_machine(conn, "/api/dm-sync/batches", payload3, token=tok)
        check("mixin create staging", handled is True and err is None and h.result["run_id"] == rid3 and h.result["status"] == "staging", (err.message if err else h.result))
        check("令牌最近使用由机器接口记录", dm_token.status(conn)["last_used_at"] != "")
        handled, h, err = call_machine(conn, "/api/dm-sync/batches/%s/chunks" % rid3,
                                      {"chunk_index": 0, "row_start": 0, "rows": normalized3[:2]}, token=tok)
        check("mixin chunk 0", handled is True and err is None and h.result["ok"] is True)
        handled, h, err = call_machine(conn, "/api/dm-sync/batches/%s/finalize" % rid3,
                                      {"row_count": 3, "total_chunks": 2, "rows_sha256": payload3["rows_sha256"]}, token=tok)
        check("mixin finalize 失败也落到 failed", err is not None and err.status == 422, err.message if err else h.result)
        # 新批次：完整提交
        rows2 = normalized3[:2]
        payload4 = make_create_payload(ship, wh4, rows2, ws, we, salt="mixin-ok")
        rid4 = payload4["run_id"]
        handled, h, err = call_machine(conn, "/api/dm-sync/batches", payload4, token=tok)
        handled, h, err = call_machine(conn, "/api/dm-sync/batches/%s/chunks" % rid4,
                                      {"chunk_index": 0, "row_start": 0, "rows": rows2}, token=tok)
        handled, h, err = call_machine(conn, "/api/dm-sync/batches/%s/finalize" % rid4,
                                      {"row_count": 2, "total_chunks": 1, "rows_sha256": payload4["rows_sha256"]}, token=tok)
        check("mixin 完整提交成功", handled is True and err is None and h.result["status"] == "committed" and h.result["stored_rows"] == 2, (err.message if err else h.result))
        handled, h, err = call_machine(conn, "/api/dm-sync/failures",
                                      {"query_code": "ship_tracking", "warehouse_code": wh4["code"], "error": "测试无run失败"},
                                      token=tok)
        check("mixin failures 可记录", handled is True and err is None and h.result["ok"] is True)
        handled, h, err = call_machine(conn, "/api/dm-sync/unknown", {}, token=tok)
        check("未知 DM 路径不接管", handled is False and err is None)

        print("== 机器人失败：云端创建连续失败也要上报 ==")

        class FailingCloud(FakeLedgerCloud):
            def __init__(self, conn):
                super().__init__(conn)
                self.create_attempts = 0
                self.report_attempts = 0

            def create_batch(self, payload):
                self.create_attempts += 1
                raise TransientRemoteError("HTTP 503 busy")

            def report_failure(self, payload):
                self.report_attempts += 1
                self.failures.append(payload)
                return {"ok": True}

        fc = FailingCloud(conn)
        fail_cloud = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh3["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=False,
            cloud=fc, cloud_policy=RetryPolicy(attempts=1, base_delay=0),
            dm_client_factory=lambda timeout: FakeMcpClient(raw5), logger=logger,
        )
        fct = fail_cloud["tasks"][0]
        check("云端创建失败 task failed", fct["status"] == "failed" and "云端创建批次失败" in fct["error"], fct)
        check("云端失败也尝试上报", fc.create_attempts >= 1 and fc.report_attempts >= 1 and any("云端创建批次失败" in x["error"] for x in fc.failures))

        print("== finalize 响应超时：探测性 apply 恢复 ==")
        rec_cloud = FinalizeTimeoutCloud(conn)
        rec = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh2["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=False, apply=True,
            cloud=rec_cloud, cloud_policy=RetryPolicy(attempts=1, base_delay=0),
            dm_client_factory=lambda timeout: FakeMcpClient(ship_raw_rows(ship["manifest"], 5)),
            logger=logger, run_id_salt="finalize-timeout-recover",
        )
        rec_task = rec["tasks"][0]
        rec_run = rec_task.get("run_id")
        check("finalize 超时但批次已提交：探测 apply 成功记为 applied",
              rec["summary"] == {"tasks": 1, "ok": 1, "failed": 0}
              and rec_task["status"] == "applied" and rec_task.get("finalize_recovered") is True
              and not rec_task.get("error"), rec_task)
        check("恢复只探测一次且针对同一 run_id",
              rec_cloud.apply_calls == [rec_run] and rec_run in [rid for rid, _p in rec_cloud.finalized],
              (rec_cloud.apply_calls, rec_run))
        check("恢复后批次仍为 committed 且未误报失败",
              ledger.get_batch(conn, rec_run)["status"] == "committed"
              and not any(x.get("run_id") == rec_run for x in rec_cloud.failures),
              rec_cloud.failures)

        neg_cloud = FinalizeTimeoutCloud(conn, apply_mode="error")
        neg = runner.run_sync(
            query_codes=["ship_tracking"], warehouse_codes=[wh3["code"]],
            window_start=ws, window_end=we, chunk_size=2, dry_run=False, apply=True,
            cloud=neg_cloud, cloud_policy=RetryPolicy(attempts=1, base_delay=0),
            dm_client_factory=lambda timeout: FakeMcpClient(ship_raw_rows(ship["manifest"], 5)),
            logger=logger, run_id_salt="finalize-timeout-fallback",
        )
        neg_task = neg["tasks"][0]
        check("探测未确认提交时保留 finalize 失败",
              neg["summary"] == {"tasks": 1, "ok": 0, "failed": 1}
              and neg_task["status"] == "failed"
              and "云端分片写入/提交失败" in (neg_task.get("error") or "")
              and not neg_task.get("finalize_recovered"), neg_task)
        check("探测失败后仍上报失败且只探测一次",
              neg_cloud.apply_calls == [neg_task.get("run_id")]
              and any(x.get("run_id") == neg_task.get("run_id") for x in neg_cloud.failures),
              neg_cloud.failures)

        print("== CLI validate 离线结构校验 ==")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["validate"])
        payload = json.loads(out.getvalue())
        check("validate 全部查询成功", rc == 0 and payload.get("ok") is True, out.getvalue())
        check("validate 全部查询均对全部仓库模板渲染",
              {x["code"] for x in payload.get("queries", [])}
              == {"ship_tracking", "receipt_putaway", "unreceived_balance", "box_status", "box_unshipped"}
              and all(x["rendered_warehouses"] == payload["warehouses"] and x["rendered_warehouses"] > 0
                      for x in payload["queries"]))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc_bad = cli.main(["validate", "no_such_query"])
        check("validate 未知 code 返回 2", rc_bad == 2 and "未知查询" in err.getvalue(), err.getvalue())

    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        db.DB_PATH, db.DATA_DIR = old_db
        db._local.conn = old_conn
        db.close_staging()
        shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
