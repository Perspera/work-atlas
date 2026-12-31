# -*- coding: utf-8 -*-
"""入库预警阈值：每仓草稿/确认/生效与管理员接口测试（隔离临时库）。"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import snapshots  # noqa: E402
from backend.domain import inbound_alert_config as cfg  # noqa: E402
from backend.domain import inbound_board  # noqa: E402
from backend.domain import inbound_flow  # noqa: E402
from api.runtime import ApiError  # noqa: E402
from api.inbound_mixin import InboundMixin  # noqa: E402
import api.inbound_mixin as inbound_mixin_module  # noqa: E402


def _items(**overrides):
    out = []
    for key, _title, value, _unit, _label in inbound_flow.ALERT_DEFAULTS:
        item = {"key": key, "threshold_value": value, "enabled": True}
        if key in overrides:
            item["threshold_value"], item["enabled"] = overrides[key]
        out.append(item)
    return out


def _temp_store():
    tmp = tempfile.mkdtemp(prefix="inbound_alert_cfg_")
    path = os.path.join(tmp, "dm_snapshots.db")
    return tmp, path, snapshots.connect(readonly=False, path=path)


def test_normalize_items_validation():
    ok = cfg.normalize_items(_items(unreceived_overdue=(3.45678, False)))
    assert [x["key"] for x in ok] == [x[0] for x in inbound_flow.ALERT_DEFAULTS]
    by_key = {x["key"]: x for x in ok}
    assert by_key["unreceived_overdue"]["threshold_value"] == 3.4568
    assert by_key["unreceived_overdue"]["enabled"] is False
    assert by_key["unreceived_overdue"]["unit"] == "天"
    # 阈值单位只读、跟随默认口径；请求里带英文 unit 不参与落库。
    raw = _items()
    raw[0]["unit"] = "year"
    assert cfg.normalize_items(raw)[0]["unit"] == "天"

    def expect_error(items, needle):
        try:
            cfg.normalize_items(items)
        except cfg.AlertConfigError as exc:
            assert needle in str(exc), (needle, str(exc))
            return
        raise AssertionError("应拒绝：%s" % needle)

    expect_error([], "请填写全部 5 项阈值")
    expect_error(_items()[:4], "缺少")
    expect_error(_items() + [dict(_items()[0])], "重复")
    expect_error(_items() + [{"key": "unknown", "threshold_value": 1, "enabled": True}], "未知的预警类型")
    expect_error(_items(transit_unconfirmed_overdue=(0, True)), "大于 0")
    expect_error(_items(transit_unconfirmed_overdue=(-1, True)), "大于 0")
    expect_error(_items(transit_unconfirmed_overdue=(float("nan"), True)), "大于 0")
    expect_error(_items(transit_unconfirmed_overdue=(float("inf"), True)), "大于 0")
    expect_error(_items(transit_unconfirmed_overdue=(1e12, True)), "不超过")
    expect_error(_items(transit_unconfirmed_overdue=(True, True)), "请填写大于 0 的阈值")
    expect_error(_items(transit_unconfirmed_overdue=("abc", True)), "必须是数值")
    expect_error(_items(transit_unconfirmed_overdue=(1, "yes")), "启用标记必须是布尔值")
    # 0/1 启用标记兼容；未显式给 enabled 时默认启用。
    raw = _items()
    for item in raw:
        item.pop("enabled")
    assert all(x["enabled"] is True for x in cfg.normalize_items(raw))
    raw = _items()
    raw[0]["enabled"] = 0
    assert cfg.normalize_items(raw)[0]["enabled"] is False


def test_draft_and_confirm_lifecycle_per_warehouse():
    tmp, path, sc = _temp_store()
    original_list = cfg.warehouses.list_warehouses
    cfg.warehouses.list_warehouses = lambda conn, enabled_only=False: [
        {"code": "WMWHSE1", "name": "广州仓"}, {"code": "WMWHSE2", "name": "辽宁仓"},
    ]
    try:
        payload = cfg.list_alert_settings(None, sc)
        assert [a["key"] for a in payload["alerts"]] == [x[0] for x in inbound_flow.ALERT_DEFAULTS]
        assert [a["default_value"] for a in payload["alerts"]] == [10.0, 4.0, 48.0, 15.0,2.0]
        assert [w["warehouse_code"] for w in payload["warehouses"]] == ["WMWHSE1", "WMWHSE2"]
        s0 = cfg.get_warehouse_settings(sc, "WMWHSE1")
        assert s0["confirmed"] is False and s0["revision"] == 0 and s0["dirty"] is False
        assert all(i["threshold_value"] == i["default_value"] and i["enabled"] is True for i in s0["items"])
        assert all(i["effective_value"] is None and i["effective_enabled"] is None for i in s0["items"])

        # 只保存草稿：不建生效值、不写确认记录。
        saved = cfg.save_draft(sc, "WMWHSE1", _items(unreceived_overdue=(3.5, False)),
                               now="2026-12-30 12:00:00")
        assert saved["updated_at"] == "2026-12-30 12:00:00"
        assert sc.execute("SELECT COUNT(*) FROM dm_alert_active").fetchone()[0] == 0
        assert sc.execute("SELECT COUNT(*) FROM dm_alert_confirmations").fetchone()[0] == 0
        s1 = cfg.get_warehouse_settings(sc, "WMWHSE1")
        assert s1["confirmed"] is False and s1["dirty"] is False
        item = {i["key"]: i for i in s1["items"]}["unreceived_overdue"]
        assert (item["threshold_value"], item["enabled"], item["effective_value"]) == (3.5, False, None)
        assert all(i["effective_value"] is None for i in s1["items"])
        assert cfg.get_warehouse_settings(sc, "WMWHSE2")["items"][0]["threshold_value"] == 10.0

        first = cfg.confirm(sc, "WMWHSE1", {"username": "tester", "display_name": "测试管理员"},
                            now="2026-12-30 12:01:00")
        assert first["revision"] == 1 and first["confirmed_by"] == "tester"
        assert first["confirmed_by_name"] == "测试管理员"
        s2 = cfg.get_warehouse_settings(sc, "WMWHSE1")
        assert s2["confirmed"] is True and s2["revision"] == 1 and s2["dirty"] is False
        assert (s2["confirmed_at"], s2["confirmed_by_name"]) == ("2026-12-30 12:01:00", "测试管理员")
        eff = {i["key"]: i for i in s2["items"]}["unreceived_overdue"]
        assert (eff["threshold_value"], eff["effective_value"], eff["effective_enabled"]) == (3.5, 3.5, False)
        active = dict(sc.execute(
            "SELECT alert_key, threshold_value FROM dm_alert_active WHERE warehouse_code='WMWHSE1'"
        ).fetchall())
        assert active["unreceived_overdue"] == 3.5 and len(active) == 5
        assert not sc.execute("SELECT 1 FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE2'").fetchone()

        # 确认后改草稿只标 dirty，生效值仍保持上次确认的快照。
        cfg.save_draft(sc, "WMWHSE1", _items(unreceived_overdue=(5.0, True)), now="2026-12-30 12:02:00")
        s3 = cfg.get_warehouse_settings(sc, "WMWHSE1")
        assert s3["confirmed"] is True and s3["dirty"] is True
        item = {i["key"]: i for i in s3["items"]}["unreceived_overdue"]
        assert (item["threshold_value"], item["enabled"]) == (5.0, True)
        assert (item["effective_value"], item["effective_enabled"]) == (3.5, False)
        active_row = sc.execute(
            "SELECT threshold_value, enabled FROM dm_alert_active "
            "WHERE warehouse_code='WMWHSE1' AND alert_key='unreceived_overdue'"
        ).fetchone()
        assert tuple(active_row) == (3.5, 0)

        second = cfg.confirm(sc, "WMWHSE1", {"username": "tester"}, now="2026-12-30 12:03:00")
        assert second["revision"] == 2 and second["confirmed_by_name"] == "tester"
        s4 = cfg.get_warehouse_settings(sc, "WMWHSE1")
        assert s4["dirty"] is False
        item = {i["key"]: i for i in s4["items"]}["unreceived_overdue"]
        assert (item["effective_value"], item["effective_enabled"]) == (5.0, True)

        # 未建草稿的仓也能显式确认默认值，且只影响该仓。
        fresh = cfg.confirm(sc, "WMWHSE2", {"username": "tester", "display_name": "测试管理员"},
                            now="2026-12-30 12:04:00")
        assert fresh["revision"] == 1
        active2 = dict(sc.execute(
            "SELECT alert_key, threshold_value FROM dm_alert_active WHERE warehouse_code='WMWHSE2'"
        ).fetchall())
        assert active2 == {k: float(v) for k, _t, v, _u, _l in inbound_flow.ALERT_DEFAULTS}
        assert cfg.get_warehouse_settings(sc, "WMWHSE1")["revision"] == 2

        try:
            cfg.confirm(sc, "WMWHSE1", {"display_name": "无账号"})
        except cfg.AlertConfigError as exc:
            assert "确认人不能为空" in str(exc)
        else:
            raise AssertionError("缺少确认人应被拒绝")
    finally:
        cfg.warehouses.list_warehouses = original_list
        sc.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_board_alerts_follow_confirmed_warehouses_not_draft():
    """入库 board 的预警只认已确认仓的生效阈值：草稿不生效，重确认后按新值重算。"""
    tmp, path, sc = _temp_store()
    main = sqlite3.connect(":memory:")
    try:
        for code in ("WMWHSE1", "WMWHSE2"):
            sc.execute(
                "INSERT INTO dm_snapshot_versions (dataset, warehouse_code, snapshot_at, row_count) "
                "VALUES ('unreceived_balance', ?, '2026-12-30 12:00:00', 1)", (code,))
            # 业务日 2026-12-30 时已等待 5 天多：默认阈值 15 天不超期，确认成 2 天才超期。
            sc.execute(
                "INSERT INTO dm_unreceived_balance "
                "(warehouse_code, asn_no, sku, asn_type, ext_prefix, entry_dt, qty_expected, qty_received, "
                "qty_open, snapshot_at, ext_no, box_count, load_count) "
                "VALUES (?, 'ASN-OLD-1', 'SKU-1', '采购入库', '', '2026-12-25 08:00:00', 10, 0, 10, "
                "'2026-12-30 12:00:00', '', 1, 1)", (code,))

        anchor, now = "2026-12-30", "2026-12-30 12:05:00"
        codes = ["WMWHSE1", "WMWHSE2"]

        def alerts_of(board):
            return {item["key"]: item for item in board["alerts"]}

        def board_for(visible):
            return inbound_board.build_board(main, visible, anchor, now=now, snapshot_path=path)

        # 草稿把未收超期阈值改到 2 天，但未确认时 board 不返回任何预警。
        cfg.save_draft(sc, "WMWHSE1", _items(unreceived_overdue=(2.0, True)), now="2026-12-30 12:01:00")
        before = board_for(codes)
        assert before["available"] is True
        assert before["thresholds_confirmed"] is False and before["confirmed_warehouses"] == []
        assert before["alerts"] == []

        # 确认 WMWHSE1（revision=1）：只有该仓生效，board 反映已确认仓并按其阈值算出超期。
        cfg.confirm(sc, "WMWHSE1", {"username": "tester", "display_name": "测试管理员"}, now="2026-12-30 12:02:00")
        row = sc.execute(
            "SELECT revision, confirmed_by FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE1'"
        ).fetchone()
        assert tuple(row) == (1, "tester")
        first = board_for(codes)
        assert first["thresholds_confirmed"] is False
        assert first["confirmed_warehouses"] == ["WMWHSE1"]
        alert = alerts_of(first)["unreceived_overdue"]
        assert (alert["threshold"], alert["count"]) == (2.0, 1)
        assert board_for(["WMWHSE1"])["thresholds_confirmed"] is True

        # 确认后再改草稿不生效：board 仍按已生效的 2 天计算。
        cfg.save_draft(sc, "WMWHSE1", _items(unreceived_overdue=(50.0, True)), now="2026-12-30 12:03:00")
        alert = alerts_of(board_for(codes))["unreceived_overdue"]
        assert (alert["threshold"], alert["count"]) == (2.0, 1)

        # 重新确认：revision 递增为 2，board 按新阈值 50 天重算，5 天多的种子行不再超期。
        second = cfg.confirm(sc, "WMWHSE1", {"username": "tester"}, now="2026-12-30 12:04:00")
        assert second["revision"] == 2
        row = sc.execute(
            "SELECT revision, confirmed_by_name FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE1'"
        ).fetchone()
        assert tuple(row) == (2, "tester")
        alert = alerts_of(board_for(codes))["unreceived_overdue"]
        assert (alert["threshold"], alert["count"]) == (50.0, 0)

        # 确认第二个仓（默认阈值 15 天，revision=1）：两仓均确认，board 阈值不再唯一但确认仓齐全。
        cfg.confirm(sc, "WMWHSE2", {"username": "tester"}, now="2026-12-30 12:05:00")
        row = sc.execute(
            "SELECT revision FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE2'"
        ).fetchone()
        assert int(row[0]) == 1
        both = board_for(codes)
        assert both["thresholds_confirmed"] is True
        assert both["confirmed_warehouses"] == ["WMWHSE1", "WMWHSE2"]
        alert = alerts_of(both)["unreceived_overdue"]
        assert alert["threshold_values"] == [15.0, 50.0] and alert["threshold"] is None and alert["count"] == 0
    finally:
        main.close()
        sc.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_confirm_accepts_sqlite_row_user():
    """总部不带仓头时 self.user 是 sqlite3.Row：confirm 必须能读取确认人并正常落库。"""
    tmp, path, sc = _temp_store()
    actor_conn = sqlite3.connect(":memory:")
    actor_conn.row_factory = sqlite3.Row
    try:
        actor = actor_conn.execute(
            "SELECT 'admin' AS username, '管理员' AS display_name"
        ).fetchone()
        assert isinstance(actor, sqlite3.Row)
        result = cfg.confirm(sc, "WMWHSE1", actor, now="2026-12-30 14:00:00")
        assert result["revision"] == 1 and result["confirmed_by"] == "admin"
        assert result["confirmed_by_name"] == "管理员"
        row = sc.execute(
            "SELECT revision, confirmed_by, confirmed_by_name, confirmed_at "
            "FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE1'"
        ).fetchone()
        assert tuple(row) == (1, "admin", "管理员", "2026-12-30 14:00:00")
        active_count = sc.execute(
            "SELECT COUNT(*) FROM dm_alert_active WHERE warehouse_code='WMWHSE1'"
        ).fetchone()[0]
        assert active_count == 5
        # 无确认人（None / 空字典 / 空 Row）仍按原文案拒绝，且不产生确认记录。
        empty_row = actor_conn.execute("SELECT '' AS username, '' AS display_name").fetchone()
        for empty in (None, {}, empty_row):
            try:
                cfg.confirm(sc, "WMWHSE2", empty)
            except cfg.AlertConfigError as exc:
                assert "确认人不能为空" in str(exc)
            else:
                raise AssertionError("缺少确认人应被拒绝")
        assert not sc.execute("SELECT 1 FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE2'").fetchone()
    finally:
        actor_conn.close()
        sc.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_confirm_rolls_back_when_active_write_fails():
    tmp, path, sc = _temp_store()
    try:
        cfg.save_draft(sc, "WMWHSE1", _items(transit_unconfirmed_overdue=(20.0, True)))
        cfg.confirm(sc, "WMWHSE1", {"username": "tester", "display_name": "测试管理员"}, now="2026-12-30 13:00:00")
        cfg.save_draft(sc, "WMWHSE1", _items(transit_unconfirmed_overdue=(30.0, True)))
        # 人为让 active 表不可写：确认必须整体回滚，旧生效值与 revision 不被破坏。
        sc.execute("DROP TABLE dm_alert_active")
        try:
            cfg.confirm(sc, "WMWHSE1", {"username": "tester"}, now="2026-12-30 13:01:00")
        except sqlite3.Error:
            pass
        else:
            raise AssertionError("active 写入失败时应抛出 sqlite3.Error")
        row = sc.execute(
            "SELECT revision, confirmed_at FROM dm_alert_confirmations WHERE warehouse_code='WMWHSE1'"
        ).fetchone()
        assert tuple(row) == (1, "2026-12-30 13:00:00")
    finally:
        sc.close()
        shutil.rmtree(tmp, ignore_errors=True)


class _FakeHandler(InboundMixin):
    def __init__(self, body=None, allowed=True):
        self.body = body
        self.allowed = allowed
        self.conn = None
        self.user = {"id": 7, "username": "admin", "display_name": "管理员"}
        self.payload = None
        self.required = []
        self.audit_calls = []
        self.bump_calls = []
        self.cache_clears = 0

    def require(self, code):
        self.required.append(code)
        if not self.allowed:
            raise ApiError(403, "无权限")

    def read_json(self):
        return self.body

    def client_ip(self):
        return "10.0.0.8"

    def json_out(self, payload, status=200, headers=None):
        self.payload = payload
        self.status = status


def test_api_permissions_audit_and_cache():
    tmp, path, seed = _temp_store()
    seed.close()
    original_connect = snapshots.connect
    original_get = inbound_mixin_module.warehouses.get_warehouse
    original_list = cfg.warehouses.list_warehouses
    original_audit = inbound_mixin_module.db.audit
    original_bump = inbound_mixin_module.db.bump_version
    original_clear = inbound_flow.clear_flow_cache
    audit_calls, bump_calls, clear_calls = [], [], []

    def fake_connect(readonly=False, path_arg=None, **kwargs):
        return original_connect(readonly=readonly, path=path)

    inbound_mixin_module.snapshots.connect = fake_connect
    inbound_mixin_module.warehouses.get_warehouse = lambda conn, code: (
        {"code": "WMWHSE1", "name": "广州仓", "enabled": 1} if code == "WMWHSE1" else None
    )
    cfg.warehouses.list_warehouses = lambda conn, enabled_only=False: [
        {"code": "WMWHSE1", "name": "广州仓"}, {"code": "WMWHSE2", "name": "辽宁仓"},
    ]
    inbound_mixin_module.db.audit = lambda *args, **kwargs: audit_calls.append(args)
    inbound_mixin_module.db.bump_version = lambda *args, **kwargs: bump_calls.append(args)
    inbound_mixin_module.inbound_flow.clear_flow_cache = lambda: clear_calls.append(True)
    try:
        # 三个接口都要求用户管理权限；无权限时不应写审计/清缓存/返回数据。
        for method, body in (("api_inbound_alert_config", None),
                             ("api_inbound_alert_config_save", {"warehouse_code": "WMWHSE1", "items": _items()}),
                             ("api_inbound_alert_config_confirm", {"warehouse_code": "WMWHSE1"})):
            denied = _FakeHandler(body=body, allowed=False)
            try:
                getattr(denied, method)(None, {})
            except ApiError as exc:
                assert exc.status == 403 and exc.message == "无权限"
            else:
                raise AssertionError("无权限应拒绝")
            assert denied.required == ["action.users.manage"] and denied.payload is None
        assert audit_calls == [] and bump_calls == [] and clear_calls == []

        # GET：只读列出配置，不写审计、不刷缓存。
        reader = _FakeHandler()
        reader.api_inbound_alert_config(None, {})
        assert reader.payload["warehouses"][0]["warehouse_code"] == "WMWHSE1"
        assert reader.payload["warehouses"][0]["confirmed"] is False
        assert audit_calls == [] and bump_calls == [] and clear_calls == []

        # PUT：保存草稿；无权限以外的错误不写审计。
        writer = _FakeHandler(body={"warehouse_code": "WMWHSE1", "items": _items(unreceived_overdue=(3.0, True))})
        writer.api_inbound_alert_config_save(None, {})
        assert writer.payload["ok"] is True and writer.payload["warehouse_code"] == "WMWHSE1"
        assert writer.payload["saved_at"]
        assert clear_calls == [] and len(bump_calls) == 1 and len(audit_calls) == 1
        args = audit_calls[0]
        assert args[3] == "inbound.alert_config.save" and args[4] == "入库预警阈值 · 广州仓"
        detail = json.loads(args[5])
        assert detail["warehouse_code"] == "WMWHSE1" and len(detail["items"]) == 5
        assert {i["key"]: i for i in detail["items"]}["unreceived_overdue"]["threshold_value"] == 3.0

        # 参数错误：缺项/未知仓库 → 400，且不会写库、审计、版本。
        bad_items = _FakeHandler(body={"warehouse_code": "WMWHSE1", "items": _items()[:3]})
        try:
            bad_items.api_inbound_alert_config_save(None, {})
        except ApiError as exc:
            assert exc.status == 400 and "请填写全部 5 项阈值" in exc.message
        else:
            raise AssertionError("缺项应 400")
        bad_wh = _FakeHandler(body={"warehouse_code": "NOPE", "items": _items()})
        try:
            bad_wh.api_inbound_alert_config_save(None, {})
        except ApiError as exc:
            assert exc.status == 400 and exc.message == "仓库不存在或已停用"
        else:
            raise AssertionError("未知仓应 400")
        assert len(bump_calls) == 1 and len(audit_calls) == 1

        # POST：确认后才清缓存、写审计并递增版本。
        confirmer = _FakeHandler(body={"warehouse_code": "WMWHSE1"})
        confirmer.api_inbound_alert_config_confirm(None, {})
        assert confirmer.payload["ok"] is True and confirmer.payload["revision"] == 1
        assert confirmer.payload["confirmed_by_name"] == "管理员"
        assert clear_calls == [True] and len(bump_calls) == 2 and len(audit_calls) == 2
        assert audit_calls[1][3] == "inbound.alert_config.confirm" and audit_calls[1][4] == "入库预警阈值 · 广州仓"
        detail = json.loads(audit_calls[1][5])
        assert detail["revision"] == 1 and detail["confirmed_by"] == "admin"
        assert {i["key"]: i for i in detail["items"]}["unreceived_overdue"]["threshold_value"] == 3.0

        # 确认后的读取回显生效值与确认人；另一仓仍未确认。
        reader2 = _FakeHandler()
        reader2.api_inbound_alert_config(None, {})
        first = reader2.payload["warehouses"][0]
        assert first["confirmed"] is True and first["dirty"] is False and first["revision"] == 1
        assert first["confirmed_by_name"] == "管理员"
        item = {i["key"]: i for i in first["items"]}["unreceived_overdue"]
        assert (item["effective_value"], item["effective_enabled"]) == (3.0, True)
        assert reader2.payload["warehouses"][1]["confirmed"] is False
    finally:
        inbound_mixin_module.snapshots.connect = original_connect
        inbound_mixin_module.warehouses.get_warehouse = original_get
        cfg.warehouses.list_warehouses = original_list
        inbound_mixin_module.db.audit = original_audit
        inbound_mixin_module.db.bump_version = original_bump
        inbound_mixin_module.inbound_flow.clear_flow_cache = original_clear
        shutil.rmtree(tmp, ignore_errors=True)


def test_routes_registered():
    from api import routes
    triples = {(row[0], row[1], row[2]) for row in routes.ROUTES}
    assert ("GET", r"^/api/inbound/alert-config$", "api_inbound_alert_config") in triples
    assert ("PUT", r"^/api/inbound/alert-config$", "api_inbound_alert_config_save") in triples
    assert ("POST", r"^/api/inbound/alert-config/confirm$", "api_inbound_alert_config_confirm") in triples


if __name__ == "__main__":
    tests = [
        test_normalize_items_validation,
        test_draft_and_confirm_lifecycle_per_warehouse,
        test_board_alerts_follow_confirmed_warehouses_not_draft,
        test_confirm_accepts_sqlite_row_user,
        test_confirm_rolls_back_when_active_write_fails,
        test_api_permissions_audit_and_cache,
        test_routes_registered,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print("PASS", fn.__name__)
        except Exception:
            failed += 1
            import traceback
            traceback.print_exc()
            print("FAIL", fn.__name__)
    print("ALL PASS (%d)" % (len(tests) - failed) if not failed else "FAILED (%d/%d)" % (failed, len(tests)))
    sys.exit(1 if failed else 0)
