# -*- coding: utf-8 -*-
"""结算来源水位/业务日窗口策略/静默/自动重算/定稿告警与正式重开测试。

全部使用临时 SQLite，不联网、不碰业务库；断言业务规则而不是某天生产数值。
"""
import datetime
import io
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import auth, db, perms  # noqa: E402
from backend.settlement import engine, ledger, nightly, source_watermark, window_policy  # noqa: E402

WH1 = "WMWHSE1"
WH2 = "WMWHSE2"
D1 = "2026-12-25"
D2 = "2026-12-26"


def _ins(conn, wh, recv_no, date, qty=2, updated=None, person="张三"):
    updated = updated or (date + " 09:00:00")
    conn.execute(
        "INSERT INTO inbound_lines(warehouse_code, recv_no, part_code, qty_recv, recv_date, recv_time, recv_person, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (wh, recv_no, "A1", qty, date, date + " 09:00:00", person, updated),
    )


def _make(lag="1", quiet=None, since=None):
    tmp = tempfile.mkdtemp(prefix="settle_policy_")
    old_dir = db.DATA_DIR
    db.DATA_DIR = tmp
    conn = sqlite3.connect(os.path.join(tmp, "dashboard.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    conn.execute(db.DEALER_LOOKUP_DDL)
    conn.execute("ALTER TABLE ship_lines ADD COLUMN pick_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN check_person TEXT")
    conn.execute("ALTER TABLE ship_lines ADD COLUMN wave_person TEXT")
    conn.execute("INSERT INTO part_master(sku, price) VALUES ('A1', 100.0)")
    conn.execute("INSERT INTO work_breaks(start_time, end_time, enabled) VALUES ('12:00','13:00',1)")
    for idx, code in enumerate((WH1, WH2), 1):
        conn.execute(
            "INSERT INTO wh_warehouse(code, name, schema_name, enabled, priority) VALUES (?,?,?,1,?)",
            (code, code, "s_" + code.lower(), idx),
        )
    _ins(conn, WH1, "R1", D1)
    _ins(conn, WH1, "R2", D2)
    _ins(conn, WH2, "R3", D1)
    if lag is not None:
        db.set_meta(conn, "settle_lag_days", str(lag))
    if quiet is not None:
        db.set_meta(conn, "settle_quiet_minutes", str(quiet))
    if since:
        db.set_meta(conn, "settle_since", since)
    db.set_meta(conn, "settle_warehouses", WH1)
    # 这些用例要观察 settled 的自动重算/定稿告警，关闭自动 finalize；定稿由用例显式触发。
    db.set_meta(conn, "settle_auto_finalize", "0")
    conn.commit()
    return tmp, conn, old_dir


def _restore(old_dir):
    db.DATA_DIR = old_dir


def _now(day, hhmm="03:00:00"):
    return datetime.datetime.strptime(day + " " + hhmm, "%Y-%m-%d %H:%M:%S")


def _scheduler_v2(conn, wh1_enabled=True, receipt_days=5, ship_days=3):
    doc = {
        "revision": 7,
        "config": {
            "version": 2, "enabled": True, "workers": 2, "phase_count": 8,
            "schedule_utc_offset": "+08:00", "active_start": "08:05", "active_end": "20:55",
            "warehouses": [{
                "code": WH1, "enabled": wh1_enabled, "phase": 0,
                "ship": {"interval_min": 5, "window_days": ship_days},
                "receipt": {"interval_min": 20, "offset_ticks": 0, "window_days": receipt_days},
            }],
        },
    }
    db.set_meta(conn, "dm_sync_scheduler_config_v1", json.dumps(doc, ensure_ascii=False))


def test_source_watermark_collect_and_compare():
    tmp, conn, old_dir = _make()
    try:
        wm1 = source_watermark.collect(conn, WH1, D1)
        assert wm1["version"] == 1
        assert wm1["recv"] == {"rows": 1, "last": D1 + " 09:00:00", "qty": 2.0, "amount": 200.0}, wm1
        assert wm1["ship"]["rows"] == 0 and wm1["put"]["rows"] == 0, wm1
        wm2 = source_watermark.collect(conn, WH1, D1)
        assert source_watermark.same(wm1, wm2)
        text = source_watermark.to_text(wm1)
        assert source_watermark.same(source_watermark.from_text(text), wm1)
        assert source_watermark.from_text("") is None and source_watermark.from_text("bad json") is None
        # 数量/最后更新时间变化 → 水位不同
        _ins(conn, WH1, "R1b", D1, qty=1, updated=D1 + " 23:00:00")
        conn.commit()
        wm3 = source_watermark.collect(conn, WH1, D1)
        assert not source_watermark.same(wm1, wm3)
        assert wm3["recv"]["rows"] == 2 and wm3["recv"]["last"] == D1 + " 23:00:00"
        # 仅更新 updated_at（同数量）也必须能被水位发现
        conn.execute("UPDATE inbound_lines SET updated_at=? WHERE warehouse_code=? AND recv_no='R1'",
                     (D1 + " 23:30:00", WH1))
        conn.commit()
        wm4 = source_watermark.collect(conn, WH1, D1)
        assert not source_watermark.same(wm3, wm4)
        assert wm4["recv"]["last"] == D1 + " 23:30:00"
    finally:
        conn.close()
        _restore(old_dir)


def test_window_policy_effective_windows_and_lag_sources():
    tmp, conn, old_dir = _make(lag=None)
    try:
        # 无调度配置、无仓默认 → manifest 10 天，+1 缓冲 = 11 天
        p0 = window_policy.resolve_policy(conn, WH1, _now("2026-12-31", "02:00:00"))
        assert p0["max_window_days"] == 10 and p0["lag_days"] == 11 and p0["lag_source"] == "effective_windows", p0
        assert p0["eligible_before"] == "2026-12-20", p0
        assert p0["windows"]["receipt_putaway"]["source"] == "manifest"
        # v2 调度：发货 3 天/收货 5 天，取较大 5 + 缓冲 1 = 6 天
        _scheduler_v2(conn)
        conn.commit()
        p1 = window_policy.resolve_policy(conn, WH1, _now("2026-12-31", "02:00:00"))
        assert p1["windows"]["receipt_putaway"] == {"days": 5, "source": "scheduler_config"}, p1
        assert p1["windows"]["ship_tracking"] == {"days": 3, "source": "scheduler_config"}, p1
        assert p1["max_window_days"] == 5 and p1["lag_days"] == 6, p1
        assert p1["eligible_before"] == "2026-12-25", p1
        # 调度里该仓停用 → 退回 wh_warehouse.default_window_days，再退回 manifest
        _scheduler_v2(conn, wh1_enabled=False)
        conn.execute("UPDATE wh_warehouse SET default_window_days=? WHERE code=?",
                     (json.dumps({"receipt_putaway": 4, "ship_tracking": 2}), WH1))
        conn.commit()
        p2 = window_policy.resolve_policy(conn, WH1, _now("2026-12-31", "02:00:00"))
        assert p2["windows"]["receipt_putaway"] == {"days": 4, "source": "warehouse_default"}, p2
        assert p2["windows"]["ship_tracking"] == {"days": 2, "source": "warehouse_default"}, p2
        assert p2["lag_days"] == 5, p2
        # 显式 meta 覆盖（不再加缓冲）；buffer/quiet/settle_days 边界
        db.set_meta(conn, "settle_lag_days", "8")
        db.set_meta(conn, "settle_quiet_minutes", "180")
        db.set_meta(conn, "settle_days", "999")
        db.set_meta(conn, "settle_since", "2026-12-27")
        conn.commit()
        p3 = window_policy.resolve_policy(conn, WH1, _now("2026-12-31", "02:00:00"))
        assert p3["lag_days"] == 8 and p3["lag_source"] == "meta_override", p3
        assert p3["eligible_before"] == "2026-12-23", p3
        assert p3["quiet_minutes"] == 180 and p3["settle_days"] == 90 and p3["settle_since"] == "2026-12-27", p3
        assert p3["source_start"] == "2026-12-27", p3
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_lag_gate_uses_effective_window_and_since_boundary():
    tmp, conn, old_dir = _make(lag=None)
    try:
        # 12-25、12-26 两仓日：今天 12-31，窗口 5+缓冲=6 → 12-25 到期，12-26 未到期。
        _scheduler_v2(conn)
        conn.commit()
        res = nightly.nightly_tick(conn, now=_now("2026-12-31", "02:00:00"))
        assert res["ran"] is True and res["failed"] == 0, res
        assert [(r["warehouse"], r["date"]) for r in res["runs"]] == [(WH1, D1)], res["runs"]
        assert res["settled"] == 1, res
        assert ledger.get_settle_state(conn, WH1, D1)["status"] == "settled"
        assert ledger.get_settle_state(conn, WH1, D2) is None
        assert res["skipped"]["not_due"] >= 1, res["skipped"]
        assert res["policies"][WH1]["lag_days"] == 6, res["policies"][WH1]

        # settle_since 排除更早日期（12-24 有来源也不自动生成 state），但已有 state 仍会处理。
        tmp2, conn2, old_dir2 = _make(lag=None, since="2026-12-26")
        try:
            _scheduler_v2(conn2)
            conn2.commit()
            # 到 2027-01-01：窗口 5+1，12-26 才刚到期；12-25 虽也有来源但早于 settle_since。
            res2 = nightly.nightly_tick(conn2, now=_now("2027-01-01", "02:00:00"))
            assert res2["ran"] is True and res2["failed"] == 0, res2
            # 12-26 已到期且 >= settle_since；12-25 更早被排除
            assert [(r["warehouse"], r["date"]) for r in res2["runs"]] == [(WH1, D2)], res2["runs"]
            assert ledger.get_settle_state(conn2, WH1, D1) is None
            assert ledger.get_settle_state(conn2, WH1, D2)["status"] == "settled"
        finally:
            conn2.close()
            _restore(old_dir2)
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_quiet_gate_blocks_until_source_quiet_enough():
    tmp, conn, old_dir = _make(lag="1", quiet="120")
    try:
        conn.execute("UPDATE inbound_lines SET updated_at=? WHERE warehouse_code=? AND recv_no='R1'",
                     ("2026-12-31 01:00:00", WH1))
        conn.execute("UPDATE inbound_lines SET updated_at=? WHERE warehouse_code=? AND recv_no='R2'",
                     ("2026-12-31 01:00:00", WH1))
        conn.commit()
        res = nightly.nightly_tick(conn, now=_now("2026-12-31", "02:00:00"))
        assert res["ran"] is True and res["settled"] == 0 and res["runs"] == [], res
        assert res["skipped"]["source_not_quiet"] == 2, res["skipped"]
        assert ledger.list_settle_states(conn) == []
        # 到 03:30 已静默 150 分钟 → 允许结算
        res2 = nightly.nightly_tick(conn, now=_now("2026-12-31", "03:30:00"))
        assert res2["ran"] is True and res2["settled"] == 2 and res2["failed"] == 0, res2
        assert {(s["warehouse_code"], s["biz_date"]) for s in ledger.list_settle_states(conn)} == {(WH1, D1), (WH1, D2)}
    finally:
        conn.close()
        _restore(old_dir)


def test_nightly_unchanged_source_skips_and_changed_source_new_revision():
    tmp, conn, old_dir = _make(lag="1")
    try:
        res = nightly.nightly_tick(conn, now=_now("2026-12-31", "02:00:00"))
        assert res["settled"] == 2 and res["failed"] == 0, res
        last = ledger.latest_settle_run(conn, WH1, D1)
        stored = source_watermark.from_text(last["source_watermark"])
        assert stored and stored["recv"]["rows"] == 1, last
        # 次晚来源完全未变：不产生新 revision
        res2 = nightly.nightly_tick(conn, now=_now("2027-01-01", "02:00:00"))
        assert res2["settled"] == 0 and res2["runs"] == [], res2
        assert res2["skipped"]["unchanged"] == 2, res2["skipped"]
        assert ledger.get_settle_state(conn, WH1, D1)["current_revision"] == 1
        # 只改 updated_at（没有改金额数量）也必须触发重算；未变的 D2 不重算
        conn.execute("UPDATE inbound_lines SET updated_at=? WHERE warehouse_code=? AND recv_no='R1'",
                     ("2026-12-31 12:00:00", WH1))
        conn.commit()
        res3 = nightly.nightly_tick(conn, now=_now("2027-01-01", "03:00:00"))
        assert res3["settled"] == 1 and res3["failed"] == 0, res3
        assert [(r["warehouse"], r["date"], r["revision"]) for r in res3["runs"]] == [(WH1, D1, 2)], res3["runs"]
        assert ledger.get_settle_state(conn, WH1, D1)["current_revision"] == 2
        assert ledger.get_settle_state(conn, WH1, D2)["current_revision"] == 1
        assert res3["skipped"]["unchanged"] == 1, res3["skipped"]
        # 手工 CLI/engine 不受夜间业务日窗口限制
        manual = engine.run_settle(conn, WH1, D2, trigger="manual", operator="tester")
        assert manual["ok"] is True and manual["run"]["revision"] == 2, manual
    finally:
        conn.close()
        _restore(old_dir)


def test_finalized_source_change_alerts_only_then_formal_reopen_recalculates():
    tmp, conn, old_dir = _make(lag="1")
    try:
        assert nightly.nightly_tick(conn, now=_now("2026-12-31", "02:00:00"))["settled"] == 2
        state = ledger.finalize_settle(conn, WH1, D1, operator="lead")
        assert state["status"] == "finalized"
        audit_fin = conn.execute(
            "SELECT username, action FROM audit_log WHERE action='settle.finalize' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_fin and audit_fin["username"] == "lead", dict(audit_fin) if audit_fin else None
        # 定稿后来源变化 → 夜间只告警，不动状态/修订
        conn.execute(
            "UPDATE inbound_lines SET qty_recv=qty_recv+1, updated_at='2026-12-31 05:00:00' "
            "WHERE warehouse_code=? AND recv_no='R1'", (WH1,))
        conn.commit()
        res = nightly.nightly_tick(conn, now=_now("2027-01-01", "03:00:00"))
        assert res["settled"] == 0 and res["failed"] == 0 and res["runs"] == [], res
        assert res["new_alerts"] == 1, res
        alert = res["alerts"][0]
        assert alert["warehouse"] == WH1 and alert["biz_date"] == D1, alert
        assert alert["type"] == "finalized_source_changed" and "recv" in alert["changed_sources"], alert
        st = ledger.get_settle_state(conn, WH1, D1)
        assert st["status"] == "finalized" and st["current_revision"] == 1, st
        fact = conn.execute(
            "SELECT receive_qty FROM fact_inbound_day WHERE warehouse_code=? AND biz_date=? AND revision=1",
            (WH1, D1)).fetchone()
        assert int(fact["receive_qty"]) == 2, dict(fact)
        # 同一未解决告警次轮仍在 alerts 中，但不重复标 new/刷日志
        res2 = nightly.nightly_tick(conn, now=_now("2027-01-01", "03:10:00"))
        assert res2["new_alerts"] == 0 and len(res2["alerts"]) == 1, res2
        # 正式重开（必须原因 + 审计），夜间随后生成新 revision，仍要过 live 对账
        reopened = ledger.reopen_settle(conn, WH1, D1, "来源晚到，业务确认重算", operator="tester2")
        assert reopened["status"] == "reopened"
        audit_reopen = conn.execute(
            "SELECT username, action, detail FROM audit_log WHERE action='settle.reopen' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit_reopen and audit_reopen["username"] == "tester2", dict(audit_reopen) if audit_reopen else None
        detail = json.loads(audit_reopen["detail"])
        assert detail["reason"] == "来源晚到，业务确认重算" and detail["previous_revision"] == 1, detail
        res3 = nightly.nightly_tick(conn, now=_now("2027-01-01", "03:20:00"))
        assert res3["settled"] == 1 and res3["failed"] == 0, res3
        assert [(r["warehouse"], r["date"], r["revision"]) for r in res3["runs"]] == [(WH1, D1, 2)], res3["runs"]
        st3 = ledger.get_settle_state(conn, WH1, D1)
        assert st3["status"] == "settled" and st3["current_revision"] == 2, st3
        # 无原因禁止重开
        try:
            ledger.reopen_settle(conn, WH1, D2, " ", operator="tester2")
            raise AssertionError("不应允许 finalized 重开但状态不是 finalized")
        except ledger.SettlementError:
            pass
    finally:
        conn.close()
        _restore(old_dir)


def test_quiet_status_invalid_timestamp_blocks():
    wm = {"version": 1, "ship": {"last": "not-a-time"}, "recv": {"last": None}, "put": {"last": None}}
    out = window_policy.quiet_status(wm, _now("2026-12-31", "02:00:00"), 120)
    assert out["ok"] is False and out["reason"] == "invalid_timestamp", out
    ok = window_policy.quiet_status({"version": 1, "ship": {}, "recv": {}, "put": {}},
                                    _now("2026-12-31", "02:00:00"), 120)
    assert ok["ok"] is True, ok


def test_source_watermark_timestamp_compatible_with_old_python():
    # 生产自带 Python 3.6，没有 fromisoformat；解析必须走兼容实现。
    utc = source_watermark._parse_timestamp("2026-12-30T12:00:00Z")
    offset = source_watermark._parse_timestamp("2026-12-30T20:00:00+08:00")
    assert utc == offset and utc.tzinfo is None, (utc, offset)
    frac = source_watermark._parse_timestamp("2026-12-30 12:00:00.123456")
    assert frac.microsecond == 123456 and frac.tzinfo is None, frac
    wm = {"version": 1, "ship": {"last": "2026-12-30 12:00:00.123456"}, "recv": {}, "put": {}}
    last, invalid, age = source_watermark.latest_change(wm, _now("2026-12-31", "02:00:00"))
    assert last == frac and invalid == [] and age is not None and age > 0, (last, invalid, age)
    try:
        source_watermark._parse_timestamp("not-a-time")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid timestamp must raise ValueError")


def test_finalize_gate_requires_closed_source_window_and_quiet():
    tmp, conn, old_dir = _make(lag=None, quiet="120")
    try:
        _scheduler_v2(conn)
        conn.commit()
        # 12-30 02:00：5 天窗口 + 1 缓冲 → eligible_before=12-24；12-25 仍在窗口内。
        open1 = window_policy.finalize_status(conn, WH1, D1, _now("2026-12-30", "02:00:00"))
        assert open1["ok"] is False and open1["reason"] == "source_window_open", open1
        assert "eligible_before=2026-12-24" in open1["detail"], open1["detail"]
        # 12-31 02:00：12-25 已走出窗口，12-26 仍在窗口内。
        closed = window_policy.finalize_status(conn, WH1, D1, _now("2026-12-31", "02:00:00"))
        assert closed["ok"] is True and closed["reason"] == "quiet", closed
        open2 = window_policy.finalize_status(conn, WH1, D2, _now("2026-12-31", "02:00:00"))
        assert open2["ok"] is False and open2["reason"] == "source_window_open", open2
        # 来源 01:00 仍有更新：02:00 只静默 60 分钟，须拦；03:00 满 120 分钟才放行。
        conn.execute("UPDATE inbound_lines SET updated_at=? WHERE warehouse_code=? AND recv_no='R1'",
                     ("2026-12-31 01:00:00", WH1))
        conn.commit()
        not_quiet = window_policy.finalize_status(conn, WH1, D1, _now("2026-12-31", "02:00:00"))
        assert not_quiet["ok"] is False and not_quiet["reason"] == "source_not_quiet", not_quiet
        assert not_quiet["age_minutes"] == 60.0, not_quiet
        quiet_ok = window_policy.finalize_status(conn, WH1, D1, _now("2026-12-31", "03:00:00"))
        assert quiet_ok["ok"] is True and quiet_ok["age_minutes"] == 120.0, quiet_ok

        # engine 集成：窗口未结束/未静默时 finalize_blockers 必须带 FINALIZE_source_window 阻塞；
        # 到 2027-01-03 窗口、静默、稳定观察窗、年龄(9天)全过才允许 finalize。
        settled = engine.run_settle(conn, WH1, D1, trigger="manual", now="2026-12-31 04:00:00")
        assert settled["ok"] is True, settled
        blocked_early = engine.finalize_blockers(
            conn, WH1, D1, today="2026-12-30", now=_now("2026-12-30", "02:00:00"))
        assert any("FINALIZE_source_window" in b and "source_window_open" in b
                   for b in blocked_early), blocked_early
        blocked_quiet = engine.finalize_blockers(
            conn, WH1, D1, today="2026-12-31", now=_now("2026-12-31", "02:00:00"))
        assert any("FINALIZE_source_window" in b and "source_not_quiet" in b
                   for b in blocked_quiet), blocked_quiet
        assert engine.finalize_blockers(
            conn, WH1, D1, today="2027-01-03", now=_now("2027-01-03", "02:00:00")) == []
        st = engine.finalize_checked(
            conn, WH1, D1, operator="tester", today="2027-01-03",
            now=_now("2027-01-03", "02:00:00"))
        assert st["status"] == "finalized", st
        run = ledger.latest_settle_run(conn, WH1, D1)
        finalize_checks = json.loads(run["checks"])["finalize"]["checks"]
        gate = [c for c in finalize_checks if c["name"] == "FINALIZE_source_window"]
        assert gate and gate[0]["ok"] is True and "reason=quiet" in gate[0]["detail"], gate
    finally:
        conn.close()
        _restore(old_dir)


def _make_user(conn, username, role="admin", status="active"):
    uid = auth.create_user(conn, username, username, "test-pass", role=role, must_change=0)
    if status != "active":
        conn.execute("UPDATE users SET status=? WHERE id=?", (status, uid))
    conn.commit()
    return uid


def test_reopen_permission_requires_active_authorized_user():
    tmp, conn, old_dir = _make(lag="1")
    try:
        from api.startup import NEW_PERMISSION_GRANTS, ensure_new_permissions
        assert ledger.REOPEN_PERMISSION == "action.settle.reopen"
        assert "action.settle.reopen" in perms.PERM_CODES
        assert "action.settle.reopen" not in perms.PRESETS["editor"]
        assert "action.settle.reopen" not in perms.PRESETS["viewer"]
        assert ("action.settle.reopen", "action.users.manage") in NEW_PERMISSION_GRANTS
        _make_user(conn, "settle_admin", role="admin")
        _make_user(conn, "settle_editor", role="editor")
        _make_user(conn, "settle_off", role="admin", status="disabled")
        user = ledger.authorize_reopen(conn, "settle_admin")
        assert user["username"] == "settle_admin"
        for bad in ("", "   ", "no_such_user", "settle_editor", "settle_off"):
            try:
                ledger.authorize_reopen(conn, bad)
            except ledger.SettlementError:
                pass
            else:
                raise AssertionError("应拒绝无权限/停用/不存在用户：%r" % (bad,))
        # 已持有 action.users.manage 的存量管理员在启动补授后获得新权限。
        conn.execute(
            "DELETE FROM user_permissions WHERE user_id=? AND perm_code=?",
            (user["id"], "action.settle.reopen"))
        conn.commit()
        assert "action.settle.reopen" not in auth.effective_permissions(conn, user["id"])
        assert ensure_new_permissions(conn) >= 1
        assert "action.settle.reopen" in auth.effective_permissions(conn, user["id"])
    finally:
        conn.close()
        _restore(old_dir)


def test_cli_reopen_enforces_permission_and_writes_audit():
    tmp, conn, old_dir = _make(lag="1")
    old_connect = db.connect
    db_path = os.path.join(tmp, "dashboard.db")

    def _connect():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    try:
        _scheduler_v2(conn)
        conn.commit()
        _make_user(conn, "settle_admin", role="admin")
        _make_user(conn, "settle_editor", role="editor")
        _make_user(conn, "settle_off", role="admin", status="disabled")
        assert nightly.nightly_tick(conn, now=_now("2026-12-31", "03:00:00"))["settled"] == 2
        ledger.finalize_settle(conn, WH1, D1, operator="lead")
        db.connect = _connect
        from tools.settle import run as cli

        base = ["--reopen", "--date", D1, "--warehouse", WH1, "--reason", "来源晚到，业务确认重算"]
        for bad in ("", "no_such_user", "settle_editor", "settle_off"):
            args = base + (["--operator", bad] if bad else [])
            with redirect_stdout(io.StringIO()):
                rc = cli.main(args)
            assert rc == 1, (bad, rc)
            assert ledger.get_settle_state(conn, WH1, D1)["status"] == "finalized", bad
        # 批量不稳定定稿入口同样必须先通过权限校验，未授权不得发生重开。
        with redirect_stdout(io.StringIO()):
            rc = cli.main(["--reopen-unstable-finalized", "--reason", "复核",
                           "--operator", "settle_editor", "--today", "2026-12-31"])
        assert rc == 1 and ledger.get_settle_state(conn, WH1, D1)["status"] == "finalized", rc
        with redirect_stdout(io.StringIO()):
            rc = cli.main(base + ["--operator", "settle_admin"])
        assert rc == 0, rc
        state = ledger.get_settle_state(conn, WH1, D1)
        assert state["status"] == "reopened" and state["reopened_by"] == "settle_admin", state
        audit = conn.execute(
            "SELECT username, action, detail FROM audit_log WHERE action='settle.reopen' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit and audit["username"] == "settle_admin", dict(audit) if audit else None
        detail = json.loads(audit["detail"])
        assert detail["reason"] == "来源晚到，业务确认重算", detail
    finally:
        db.connect = old_connect
        conn.close()
        _restore(old_dir)


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                import traceback
                traceback.print_exc()
                print("FAIL", name, exc)
    print("ALL PASS" if not failed else "FAILED %d" % failed)
    sys.exit(1 if failed else 0)
