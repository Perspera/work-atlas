# -*- coding: utf-8 -*-
"""DM 定时同步：执行节点身份、云端租约主备、写入硬约束与调度器租约流程。

全部使用临时 SQLite 与本地假云端，不联网、不碰真实 data/dashboard.db。
"""
import os
import sys
import tempfile
import time
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from api.admin_mixin import AdminMixin  # noqa: E402
from api.dm_sync_mixin import DmSyncMixin  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from api.warehouse_mixin import WarehouseMixin  # noqa: E402
from backend.core import auth, db  # noqa: E402
from backend.dm_sync import nodes as sn  # noqa: E402
from backend.dm_sync import scheduler_config as sc  # noqa: E402
from backend.dm_sync import token as dm_token  # noqa: E402
from tools.dm_sync import node_identity, scheduler  # noqa: E402
from tools.dm_sync.cloud_client import CloudClientError  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))


class FakeHandler(WarehouseMixin, DmSyncMixin, AdminMixin):
    def __init__(self, conn, user, body=None, headers=None, path="/api/dm-sync/executor"):
        self.conn = conn
        self.user = user
        self.body = body if body is not None else {}
        self.headers = headers or {}
        self.path = path
        self.result = None
        self.status = 200

    def require(self, *codes):
        if not self.user:
            raise ApiError(401, "未登录")
        perms = auth.effective_permissions(self.conn, self.user["id"])
        if not auth.require(perms, *codes):
            raise ApiError(403, "没有权限执行该操作")

    def read_json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body

    def json_out(self, obj, status=200, headers=None):
        self.result = obj
        self.status = status

    def client_ip(self):
        return "127.0.0.1"


def call(conn, user, method, *args, body=None, headers=None, path=None):
    h = FakeHandler(conn, user, body, headers, path or "/api/dm-sync/executor")
    try:
        if method == "machine":
            h.handle_dm_sync_machine("POST", path)
        elif method == "runtime":
            h.handle_dm_sync_scheduler_runtime()
        else:
            getattr(h, method)(None, None)
        return h.result, None, h
    except ApiError as exc:
        return None, exc, h


def base_config(**overrides):
    cfg = {
        "version": 1, "enabled": True, "warehouse": "WMWHSE1",
        "active_start": "08:05", "active_end": "20:05",
        "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
        "workers": 2, "schedule_utc_offset": "+08:00",
    }
    cfg.update(overrides)
    return cfg


class FakeLeaseCloud:
    """只实现 execute_scheduled 用到的租约/上报协议。"""

    def __init__(self, grant=True, reason="standby", node_id="node-aaaa"):
        self.node_id = node_id
        self.grant = grant
        self.reason = reason
        self.lease_token = None
        self.timeout = 10.0
        self.claims = []
        self.renew_calls = []
        self.releases = []
        self.reports = []
        self.seen_applied_tokens = []

    def claim_lease(self, payload):
        self.claims.append(dict(payload))
        if not self.grant:
            return {
                "granted": False, "reason": self.reason,
                "owner_node_id": "node-bbbb", "config_revision": payload.get("config_revision"),
                "expires_at": "2026-12-28 13:00:00",
            }
        return {
            "granted": True, "renewed": False, "lease_token": "lease_test_token",
            "owner_node_id": self.node_id, "config_revision": payload.get("config_revision"),
            "expires_at_ts": time.time() + 330, "expires_at": "2026-12-28 13:05:30",
        }

    def renew_lease(self, lease_token, config_revision):
        self.renew_calls.append((lease_token, config_revision))
        return {"granted": True, "renewed": True, "lease_token": lease_token,
                "config_revision": config_revision, "expires_at_ts": time.time() + 330}

    def release_lease(self, lease_token):
        self.releases.append(lease_token)
        ok = lease_token == self.lease_token
        if ok:
            self.lease_token = None
        return {"released": ok}

    def report_node_result(self, status, error=None):
        self.reports.append((status, error))
        return {"ok": True}


def main():
    tmp = tempfile.mkdtemp(prefix="dm_scheduler_lease_")
    old = (db.DB_PATH, db.DATA_DIR, getattr(db._local, "conn", None))
    conn = None
    try:
        db.DB_PATH = os.path.join(tmp, "dashboard.db")
        db.DATA_DIR = tmp
        db._local.conn = None
        conn = db.init_db()

        admin_id = auth.create_user(conn, "leaseadmin", "租约管理员", "Adm1n@pass99", role="admin")
        admin = auth.get_user(conn, admin_id)
        viewer_id = auth.create_user(conn, "leaseviewer", "普通用户", "View1@pass99", role="viewer")
        viewer = auth.get_user(conn, viewer_id)
        conn.execute("UPDATE wh_warehouse SET enabled=1 WHERE code='WMWHSE1'")
        tok = dm_token.rotate(conn)["token"]

        print("== 节点注册、令牌只显示一次 ==")
        res, exc, _ = call(conn, None, "machine", body={"name": "仓库主节点"},
                           headers={"X-DM-Token": tok}, path="/api/dm-sync/nodes/enroll")
        a_id = res["node_id"] if res else None
        a_token = res.get("node_token") if res else None
        check("全局令牌可注册节点 A 并返回独立节点令牌",
              exc is None and a_id and str(a_id).startswith("node-") and str(a_token).startswith("dmn_"),
              exc and exc.message or res)
        row = conn.execute("SELECT * FROM dm_sync_nodes WHERE node_id=?", (a_id,)).fetchone()
        check("数据库不保存节点令牌明文", row is not None and row["token_hash"] != a_token and a_token not in dict(row).values())
        res_b, exc, _ = call(conn, None, "machine", body={"name": "备用节点"},
                             headers={"X-DM-Token": tok}, path="/api/dm-sync/nodes/enroll")
        b_id = res_b["node_id"] if res_b else None
        b_token = res_b.get("node_token") if res_b else None
        check("可注册第二台节点 B", exc is None and b_id and b_id != a_id, exc and exc.message)
        _, exc, _ = call(conn, None, "machine", body={"name": "错误令牌"},
                         headers={"X-DM-Token": "x" * 40}, path="/api/dm-sync/nodes/enroll")
        check("注册接口仍校验全局令牌", exc is not None and exc.status == 401, exc and exc.message)
        check("verify_node_token 校验节点凭据",
              sn.verify_node_token(conn, a_id, a_token)["node_id"] == a_id and
              sn.verify_node_token(conn, a_id, "wrong") is None)

        print("== 执行节点管理接口权限与字段 ==")
        data, exc, _ = call(conn, admin, "api_dm_sync_executor")
        check("管理员可读取执行节点状态",
              exc is None and len(data["nodes"]) == 2 and data["executor"] == {"mode": "auto", "node_id": None},
              exc and exc.message or data)
        _, exc, _ = call(conn, viewer, "api_dm_sync_executor")
        check("普通用户读取执行节点状态 403", exc is not None and exc.status == 403, exc and exc.message)
        check("执行节点状态不泄露令牌字段",
              "token_hash" not in str(data) and a_token not in str(data) and b_token not in str(data))

        print("== 配置保存、revision 与执行模式校验 ==")
        saved = sc.save_config(conn, {"revision": 0, "config": base_config()}, admin, "127.0.0.1")
        check("首次保存默认自动模式", saved["revision"] == 1 and saved["executor"] == {"mode": "auto", "node_id": None})
        print("== 存在注册节点后全局令牌不能再取数/读取运行配置 ==")
        runtime_ok, exc, _ = call(conn, None, "runtime", headers={"X-DM-Node-Id": a_id, "X-DM-Node-Token": a_token})
        check("节点凭据可读取运行配置", exc is None and runtime_ok["revision"] == 1, exc and exc.message or runtime_ok)
        _, exc, _ = call(conn, None, "runtime", headers={"X-DM-Token": tok})
        check("有注册节点时全局令牌读运行配置 403", exc is not None and exc.status == 403, exc and exc.message)
        _, exc, _ = call(conn, None, "runtime", headers={"X-DM-Node-Id": a_id, "X-DM-Node-Token": "bad"})
        check("错误节点凭据 401", exc is not None and exc.status == 401, exc and exc.message)
        conn.execute("UPDATE dm_sync_nodes SET enabled=0 WHERE node_id IN (?,?)", (a_id, b_id))
        _, exc, _ = call(conn, None, "runtime", headers={"X-DM-Token": tok})
        check("节点全部停用时全局令牌仍被拒绝（停用不能解锁旧旁路）",
              exc is not None and exc.status == 403, exc and exc.message)
        conn.execute("UPDATE dm_sync_nodes SET enabled=1 WHERE node_id IN (?,?)", (a_id, b_id))
        try:
            sc.save_config(conn, {"revision": 1, "config": base_config(),
                                  "executor": {"mode": "manual", "node_id": "node-00000000"}}, admin)
            bad_manual = None
        except sc.SchedulerConfigError as err:
            bad_manual = err
        check("手动指定不存在节点 400", bad_manual is not None and bad_manual.status == 400)
        conn.execute("UPDATE dm_sync_nodes SET enabled=0 WHERE node_id=?", (b_id,))
        try:
            sc.save_config(conn, {"revision": 1, "config": base_config(),
                                  "executor": {"mode": "manual", "node_id": b_id}}, admin)
            bad_disabled = None
        except sc.SchedulerConfigError as err:
            bad_disabled = err
        check("手动指定停用节点 400", bad_disabled is not None and bad_disabled.status == 400)
        conn.execute("UPDATE dm_sync_nodes SET enabled=1 WHERE node_id=?", (b_id,))

        print("== 租约主备、续期、过期接管 ==")
        now = 1000.0
        ra = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 1}, "10.0.0.1", now_ts=now)
        check("节点 A 抢占成功并拿到租约令牌",
              ra.get("granted") is True and ra.get("renewed") is False and ra.get("lease_token"),
              ra)
        a_lease = ra.get("lease_token")
        rb = sn.claim_lease(conn, b_id, {"active": True, "config_revision": 1}, "10.0.0.2", now_ts=now + 1)
        check("租约期内节点 B 待命不并发执行",
              rb.get("granted") is False and rb.get("reason") == "standby" and rb.get("owner_node_id") == a_id,
              rb)
        nodes_now = {n["node_id"]: n for n in sn.list_nodes(conn, now_ts=now + 1)}
        check("节点列表区分执行中/待命",
              nodes_now[a_id]["status"] == "executing" and nodes_now[a_id]["is_executor"] and
              nodes_now[b_id]["status"] == "standby" and not nodes_now[b_id]["is_executor"],
              nodes_now)
        held = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 1}, "10.0.0.1", now_ts=now + 2)
        check("同节点无令牌不能重入抢占", held.get("granted") is False and held.get("reason") == "lease_held", held)
        ren = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 1, "lease_token": a_lease},
                             "10.0.0.1", now_ts=now + 10)
        check("节点 A 持令牌续租成功", ren.get("granted") is True and ren.get("renewed") is True and
              ren.get("lease_token") == a_lease and abs(ren["expires_at_ts"] - (now + 340)) < 0.01, ren)
        check("租约摘要反映续期owner", sn.lease_summary(conn, now_ts=now + 11)["owner_node_id"] == a_id)
        check("租约到期后摘要为空", sn.lease_summary(conn, now_ts=now + 341) is None)
        rb2 = sn.claim_lease(conn, b_id, {"active": True, "config_revision": 1}, "10.0.0.2", now_ts=now + 342)
        check("租约过期后 B 接管", rb2.get("granted") is True and rb2.get("renewed") is False, rb2)
        check("B 接管后到期摘要 owner=B", sn.lease_summary(conn, now_ts=now + 343)["owner_node_id"] == b_id)

        print("== 写入硬约束：有效租约 + 配置版本 + 手动指定 ==")
        real_now = time.time()
        ra2 = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 1}, "10.0.0.1", now_ts=real_now + 5)
        a_lease2 = ra2.get("lease_token")
        check("真实时钟下可重新抢到 A 的租约", ra2.get("granted") is True, ra2)
        try:
            sn.assert_write_allowed(conn, b_id, rb2.get("lease_token"))
            deny_b = None
        except sn.NodeError as err:
            deny_b = err
        check("非租约持有者写入被 409 拒绝", deny_b is not None and deny_b.status == 409, deny_b and deny_b.message)
        check("租约持有者写入放行", sn.assert_write_allowed(conn, a_id, a_lease2) is True)
        check("旧全局调用无 worker_node_id 兼容放行", sn.assert_write_allowed(conn, None, None) is None)
        no_lease_handler = FakeHandler(conn, None, headers={
            "X-DM-Node-Id": a_id, "X-DM-Node-Token": a_token,
        })
        try:
            no_lease_handler._dm_data_auth()
            data_deny = None
        except ApiError as err:
            data_deny = err
        check("数据接口：节点无租约令牌返回 409（不是 500）",
              data_deny is not None and data_deny.status == 409, data_deny and data_deny.message)
        lease_handler = FakeHandler(conn, None, headers={
            "X-DM-Node-Id": a_id, "X-DM-Node-Token": a_token, "X-DM-Lease-Token": a_lease2,
        })
        try:
            lease_ctx = lease_handler._dm_data_auth()
            data_ok = None
        except (ApiError, sn.NodeError) as err:
            data_ok, lease_ctx = err, None
        check("数据接口：持有有效租约的节点通过鉴权",
              data_ok is None and lease_ctx and lease_ctx.get("kind") == "node" and
              lease_ctx.get("node_id") == a_id and lease_ctx.get("lease_token") == a_lease2,
              data_ok and data_ok.message)
        conn.execute("UPDATE dm_sync_lease SET expires_ts=? WHERE id=1", (time.time() - 1,))
        try:
            sn.assert_write_allowed(conn, a_id, a_lease2)
            deny_expired = None
        except sn.NodeError as err:
            deny_expired = err
        check("租约过期后写入被拒绝", deny_expired is not None and deny_expired.status == 409)

        print("== 定时配置修改：旧租约立即失效 ==")
        ra3 = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 1}, now_ts=time.time())
        a_lease3 = ra3["lease_token"]
        earlier_hash = conn.execute("SELECT lease_token_hash FROM dm_sync_lease WHERE id=1").fetchone()["lease_token_hash"]
        rev2 = sc.save_config(conn, {"revision": 1, "config": base_config(workers=1)}, admin, "127.0.0.1")
        check("保存配置后版本+1 且租约被清除",
              rev2["revision"] == 2 and conn.execute("SELECT COUNT(*) n FROM dm_sync_lease").fetchone()["n"] == 0)
        stale = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 1}, now_ts=time.time())
        check("旧 revision 申请租约返回 config_changed",
              stale.get("granted") is False and stale.get("reason") == "config_changed", stale)
        ra4 = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 2}, now_ts=time.time())
        check("新 revision 可重新申请租约", ra4.get("granted") is True and ra4.get("config_revision") == 2)
        try:
            sn.assert_write_allowed(conn, a_id, a_lease3)
            old_token_deny = None
        except sn.NodeError as err:
            old_token_deny = err
        check("配置变更前的旧 lease_token 写入被拒绝", old_token_deny is not None and old_token_deny.status == 409)
        check("新 lease_token 写入放行", sn.assert_write_allowed(conn, a_id, ra4["lease_token"]) is True)

        print("== 手动指定执行节点 ==")
        rev3 = sc.save_config(conn, {"revision": 2, "config": base_config(workers=1),
                                     "executor": {"mode": "manual", "node_id": b_id}}, admin, "127.0.0.1")
        check("手动模式保存成功并指向 B", rev3["executor"] == {"mode": "manual", "node_id": b_id}, rev3)
        ma = sn.claim_lease(conn, a_id, {"active": True, "config_revision": 3}, now_ts=time.time())
        check("手动模式下未指定节点 A 不获授权",
              ma.get("granted") is False and ma.get("reason") == "manual" and ma.get("owner_node_id") == b_id, ma)
        mb = sn.claim_lease(conn, b_id, {"active": True, "config_revision": 3}, now_ts=time.time())
        check("指定节点 B 获得租约", mb.get("granted") is True, mb)
        try:
            sn.assert_write_allowed(conn, a_id, ra4["lease_token"])
            wrong_manual = None
        except sn.NodeError as err:
            wrong_manual = err
        check("手动模式下 A 持有旧 token 写入被拒绝", wrong_manual is not None and wrong_manual.status == 409)
        check("指定节点 B 写入放行", sn.assert_write_allowed(conn, b_id, mb["lease_token"]) is True)
        try:
            sn.delete_node(conn, b_id)
            delete_designated = None
        except sn.NodeError as err:
            delete_designated = err
        check("不能删除当前手动指定的节点", delete_designated is not None and delete_designated.status == 409)
        sc.save_config(conn, {"revision": 3, "config": base_config(workers=1),
                              "executor": {"mode": "auto", "node_id": None}}, admin, "127.0.0.1")
        deleted = sn.delete_node(conn, b_id)
        check("恢复自动后删除 B 成功并清掉其租约",
              deleted.get("deleted") is True and
              not sn.verify_node_token(conn, b_id, b_token) and
              conn.execute("SELECT COUNT(*) n FROM dm_sync_lease").fetchone()["n"] == 0)
        # 删除全部节点后旧全局令牌兼容路径恢复
        sn.delete_node(conn, a_id)
        _, exc, _ = call(conn, None, "runtime", headers={"X-DM-Token": tok})
        check("全部节点删除后旧全局令牌可读运行配置", exc is None, exc and exc.message)

        print("== 调度器租约流程：获授权/待命/续租/释放 ==")
        cfg = dict(base_config(), cloud_base_url="http://127.0.0.1:8787")
        fake = FakeLeaseCloud(grant=True)
        seen = {}

        def runner_fn(**kwargs):
            seen.update(kwargs)
            seen["cloud_token"] = kwargs["cloud"].lease_token
            return {"summary": {"tasks": 1, "ok": 1, "failed": 0},
                    "tasks": [{"run_id": "r1", "status": "applied", "expected_rows": 3,
                               "duration_ms": 5, "error": None}]}

        st = scheduler.execute_scheduled(
            cfg, now=datetime(2026, 12, 28, 10, 0, 0), runner_fn=runner_fn,
            cloud_factory=lambda **kw: fake, node_client=fake,
            lock_path=os.path.join(tmp, "lease.lock"), state_path=os.path.join(tmp, "lease_state.json"),
            node_file=os.path.join(tmp, "node-none.json"),
            runtime_warehouse={"code": "WMWHSE1", "schema": "s", "ds_id": "ds"},
            provenance={"config_source": "cloud", "revision": 1, "updated_at": "2026-12-28 09:00:00",
                        "updated_by": "admin"},
            lease_heartbeat_seconds=0.05,
        )
        check("获授权节点执行成功并写入租约摘要",
              st["status"] == "ok" and st["lease"]["granted"] is True and
              st["lease"]["released"] is True and st["lease"]["node_id"] == "node-aaaa", st)
        check("runner 使用的是带 lease_token 的云客户端且上报 ok",
              seen.get("cloud_token") == "lease_test_token" and seen.get("apply") is True and
              fake.reports and fake.reports[0][0] == "ok" and fake.releases == ["lease_test_token"], seen)
        check("执行完成后租约已释放（假云端记录）", fake.lease_token is None)

        standby = FakeLeaseCloud(grant=False, reason="standby")
        called = {"n": 0}

        def runner_should_not_run(**kwargs):
            called["n"] += 1
            raise AssertionError("standby 节点不应取数")

        st2 = scheduler.execute_scheduled(
            cfg, now=datetime(2026, 12, 28, 10, 0, 0), runner_fn=runner_should_not_run,
            cloud_factory=lambda **kw: standby, node_client=standby,
            lock_path=os.path.join(tmp, "lease2.lock"), state_path=os.path.join(tmp, "lease_state2.json"),
            node_file=os.path.join(tmp, "node-none.json"),
            provenance={"config_source": "cloud", "revision": 1},
            lease_heartbeat_seconds=0.05,
        )
        check("待命节点不执行取数，状态 standby 且记录原因",
              st2["status"] == "standby" and called["n"] == 0 and st2["lease"]["granted"] is False and
              st2["lease"]["reason"] == "standby" and "待命" in (st2.get("error") or ""), st2)

        print("== 客户端续租线程 ==")
        fake_thread = FakeLeaseCloud(grant=True)
        fake_thread.lease_token = "lease_test_token"
        renewer = scheduler._LeaseRenewer(fake_thread, "lease_test_token", 1, interval=0.03)
        renewer.start()
        deadline = time.time() + 2.0
        while renewer.renewed_count < 1 and time.time() < deadline:
            time.sleep(0.02)
        renewer.stop()
        check("续租线程在间隔内成功续租", renewer.renewed_count >= 1 and renewer.error() is None,
              (renewer.renewed_count, renewer.error()))

        class LostCloud(FakeLeaseCloud):
            def renew_lease(self, lease_token, config_revision):
                raise CloudClientError("租约已失效", status=409)

        lost = LostCloud()
        renewer2 = scheduler._LeaseRenewer(lost, "lease_test_token", 1, interval=0.02)
        renewer2.start()
        deadline = time.time() + 2.0
        while renewer2.error() is None and time.time() < deadline:
            time.sleep(0.02)
        renewer2.stop()
        check("续租遇到 409 标记租约丢失", renewer2.error() is not None and "租约已失效" in renewer2.error(),
              renewer2.error())

        print("== run_scheduled 生产节点流程：首次注册 → 节点凭据取运行配置 → 租约执行 ==")
        import json

        class FakeEnrollCloud(FakeLeaseCloud):
            def __init__(self):
                super().__init__(grant=True)
                self.node_id = None
                self.client_kwargs = []
                self.enroll_names = []

            def enroll_node(self, name):
                self.enroll_names.append(name)
                self.node_id = "node-aaaa"
                return {"node_id": "node-aaaa", "node_token": "dmn_test_node_token",
                        "name": name, "created_at": "2026-12-28 10:00:00"}

            def get_scheduler_runtime(self):
                return {
                    "revision": 1,
                    "config": base_config(),
                    "warehouse": {"code": "WMWHSE1", "name": "广州一号仓", "schema": "sch", "ds_id": 1},
                    "updated_at": "2026-12-28 09:00:00",
                    "updated_by": "admin",
                }

        enroll_cloud = FakeEnrollCloud()

        def enroll_factory(base_url=None, **kwargs):
            enroll_cloud.client_kwargs.append((base_url, dict(kwargs)))
            for key in ("node_id", "node_token"):
                if key in kwargs:
                    setattr(enroll_cloud, key, kwargs[key])
            return enroll_cloud

        cfg_path = os.path.join(tmp, "scheduler.json")
        node_path = os.path.join(tmp, "node.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"config_source": "cloud", "cloud_base_url": "http://127.0.0.1:8787", "timeout": 5}, fh)
        enroll_seen = {}

        def enroll_runner(**kwargs):
            enroll_seen["token"] = getattr(kwargs["cloud"], "lease_token", None)
            return {"summary": {"tasks": 2, "ok": 1, "failed": 1},
                    "tasks": [{"run_id": "ra", "status": "applied", "expected_rows": 1,
                               "duration_ms": 3, "error": None},
                              {"run_id": "rb", "status": "failed", "expected_rows": 0,
                               "duration_ms": 1, "error": "boom"}]}

        st3 = scheduler.run_scheduled(
            config_path=cfg_path, now=datetime(2026, 12, 28, 10, 0, 0), runner_fn=enroll_runner,
            cloud_factory=enroll_factory, logger=scheduler.get_logger("dm-lease-test"),
            lock_path=os.path.join(tmp, "enroll.lock"), state_path=os.path.join(tmp, "enroll_state.json"),
            node_file=node_path, lease_heartbeat_seconds=0.05,
        )
        saved_node = node_identity.load_node_credentials(node_path)
        check("首次运行自动注册节点并写本地 node.json（不写进仓库）",
              saved_node and saved_node["node_id"] == "node-aaaa" and
              saved_node["node_token"] == "dmn_test_node_token" and len(enroll_cloud.enroll_names) == 1,
              saved_node and {k: saved_node[k] for k in ("node_id", "created_at")})
        check("注册后使用节点凭据构造客户端取运行配置并申请租约",
              any(kw.get("node_id") == "node-aaaa" and kw.get("node_token") == "dmn_test_node_token"
                  for _base, kw in enroll_cloud.client_kwargs) and
              enroll_cloud.claims and enroll_cloud.claims[0].get("config_revision") == 1 and
              enroll_seen.get("token") == "lease_test_token", enroll_cloud.client_kwargs)
        check("部分查询失败时节点上报 failed 并释放租约",
              st3["status"] == "failed" and enroll_cloud.reports and
              enroll_cloud.reports[0][0] == "failed" and enroll_cloud.reports[0][1] and
              st3["lease"]["released"] is True and enroll_cloud.releases == ["lease_test_token"], st3)

        print("")
        if FAILS:
            print("失败 %d 项：%s" % (len(FAILS), ", ".join(FAILS)))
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
    sys.exit(main())
