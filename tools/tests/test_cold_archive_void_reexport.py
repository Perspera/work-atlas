# -*- coding: utf-8 -*-
"""冷归档受控作废/重导隔离测试（临时 SQLite + 临时目录，不联网、不碰正式库）。

覆盖：操作人/原因校验、审计、唯一 active 约束、失败回滚保旧、重复作废/重导、
verify --deep 数值重算、重导后 cleanup 使用新归档且旧文件/旧行保留。
"""
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend.core import db  # noqa: E402
from tools.cold_archive import (  # noqa: E402
    ColdArchiveError,
    ack_archive,
    cleanup_days,
    export_month,
    list_archives,
    re_export_month,
    restore_month,
    set_policy,
    verify_archive,
    void_archive,
)
import tools.cold_archive.core as cold_core  # noqa: E402

OLD_NOW = "2026-12-30 19:40:00"


def _make_db(tmp):
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    ship = [
        ("WMWHSE1", "2026-12-01", "A1", 100.5, 2, "张三"),
        ("WMWHSE1", "2026-12-01", "A2", 200.0, 3, "李四"),
        ("WMWHSE1", "2026-12-15", "A3", 50.25, 1, None),
        ("WMWHSE1", "2026-12-31", "A4", 10.0, 1, "王五"),
        ("WMWHSE1", "2027-01-01", "B1", 999.0, 9, "次月"),
        ("WMWHSE8", "2026-12-05", "O1", 2.0, 1, "别仓"),
    ]
    for wh, day, wms, amount, qty, dealer in ship:
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,dealer_full,source,authority) "
            "VALUES(?,?,?,?,?,?,'dm','dm')", (wh, day, wms, amount, qty, dealer))
    inbound = [
        ("WMWHSE1", "2026-12-10", "R1", 5.0, 4.0),
        ("WMWHSE1", "2026-12-31", "R2", 2.5, 0.0),
        ("WMWHSE1", "2027-01-02", "R3", 1.0, 1.0),
    ]
    for wh, day, recv_no, qty_recv, qty_put in inbound:
        conn.execute(
            "INSERT INTO inbound_lines(warehouse_code,biz_date,recv_no,qty_recv,qty_put,source,authority) "
            "VALUES(?,?,?,?,?,'dm','dm')", (wh, day, recv_no, qty_recv, qty_put))
    conn.commit()
    conn.close()
    return path


def _make_cleanup_db(tmp):
    """2026-11-01：legacy 1 行 + dm 2 行，已 finalized 且早于重放保护期。"""
    path = os.path.join(tmp, "cleanup.db")
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    conn.execute(
        "INSERT INTO wh_warehouse(code,name,schema_name,enabled) VALUES('WMWHSE1','广州','DS_TestWMS3',1)")
    rows = [
        ("WMWHSE1", "2026-11-01", "L1", 500.0, 9, "legacy"),
        ("WMWHSE1", "2026-11-01", "D1", 100.0, 2, "dm"),
        ("WMWHSE1", "2026-11-01", "D2", 200.0, 3, "dm"),
    ]
    for wh, day, wms, amount, qty, auth in rows:
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,source,authority,"
            "status,erp_required,erp_status,updated_at) "
            "VALUES(?,?,?,?,?,?,?,'已全部发运','否','',?)",
            (wh, day, wms, amount, qty, auth, auth, day + " 09:00:00"))
    conn.execute(
        "INSERT INTO settle_state(warehouse_code,biz_date,current_revision,status,finalized_at,updated_at) "
        "VALUES('WMWHSE1','2026-11-01',1,'finalized','2026-11-05 03:00:00','2026-12-29 03:00:00')")
    conn.commit()
    conn.close()
    return path


def _read_gz_lines(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def _rows(db_path, sql, args=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _manifest_rows(db_path, wh=None, table=None, month=None):
    sql = "SELECT * FROM cold_archive_manifest WHERE 1=1"
    args = []
    if wh:
        sql += " AND warehouse_code=?"
        args.append(wh)
    if table:
        sql += " AND table_name=?"
        args.append(table)
    if month:
        sql += " AND month=?"
        args.append(month)
    sql += " ORDER BY created_at, archive_id"
    return _rows(db_path, sql, args)


def _audit_rows(db_path, action=None):
    if action:
        return _rows(db_path, "SELECT * FROM audit_log WHERE action=? ORDER BY id", (action,))
    return _rows(db_path, "SELECT * FROM audit_log ORDER BY id")


def _expect_error(fn, *substrings):
    try:
        fn()
    except ColdArchiveError as exc:
        text = str(exc)
        for sub in substrings:
            assert sub in text, "错误信息缺少 %r：%s" % (sub, text)
        return text
    raise AssertionError("预期抛出 ColdArchiveError（%s），但调用成功" % (substrings,))


def _files(dir_path):
    return sorted(os.listdir(dir_path)) if os.path.isdir(dir_path) else []


def _export_old(db_path, tmp, wh="WMWHSE1", table="ship_lines", month="2026-12", by="alice"):
    out_dir = os.path.join(tmp, "cold_archive")
    m = export_month(db_path, wh, table, month, out_dir=out_dir, created_by=by, now=OLD_NOW)
    return m, out_dir


def _active_count(db_path, wh="WMWHSE1", table="ship_lines", month="2026-12"):
    return len([r for r in _manifest_rows(db_path, wh, table, month) if r["deleted_at"] is None])


def test_export_and_ack_write_audit():
    tmp = tempfile.mkdtemp(prefix="cold_void_audit_")
    try:
        db_path = _make_db(tmp)
        m, _ = _export_old(db_path, tmp)
        rows = _audit_rows(db_path, "cold_archive_export")
        assert len(rows) == 1, rows
        r = rows[0]
        assert r["username"] == "alice" and r["target"] == m["archive_id"] and r["ts"] == OLD_NOW, r
        d = json.loads(r["detail"])
        assert d["created_by"] == "alice" and d["warehouse_code"] == "WMWHSE1"
        assert d["table"] == "ship_lines" and d["month"] == "2026-12"
        assert d["row_count"] == 4 and d["sha256"] == m["sha256"], d
        assert d["file_name"] == m["file_name"]
        a = ack_archive(db_path, m["archive_id"], "外接盘/2026-12", ack_by="bob",
                        now="2026-12-31 09:00:00")
        assert a["already_acked"] is False
        ack_rows = _audit_rows(db_path, "cold_archive_ack")
        assert len(ack_rows) == 1, ack_rows
        ar = ack_rows[0]
        assert ar["username"] == "bob" and ar["target"] == m["archive_id"] and ar["ts"] == "2026-12-31 09:00:00"
        ad = json.loads(ar["detail"])
        assert ad == {"copied_to": "外接盘/2026-12", "ack_by": "bob", "ack_at": "2026-12-31 09:00:00"}, ad
        # 重复 ack 幂等：不改写原确认信息，不重复写审计
        a2 = ack_archive(db_path, m["archive_id"], "另一个位置", ack_by="carol",
                         now="2027-01-01 00:00:00")
        assert a2["already_acked"] is True
        assert a2["offsite_ack_by"] == "bob" and a2["offsite_copied_to"] == "外接盘/2026-12"
        assert a2["offsite_ack_at"] == "2026-12-31 09:00:00"
        assert len(_audit_rows(db_path, "cold_archive_ack")) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_void_validation_audit_and_idempotent():
    tmp = tempfile.mkdtemp(prefix="cold_void_valid_")
    try:
        db_path = _make_db(tmp)
        m, out_dir = _export_old(db_path, tmp)
        aid = m["archive_id"]
        old_bytes = open(m["file_path"], "rb").read()
        old_sidecar = open(m["manifest_file"], "rb").read()
        _expect_error(lambda: void_archive(db_path, "", "合规原因", "op"),
                      "archive_id")
        _expect_error(lambda: void_archive(db_path, "cold_missing", "合规原因", "op"),
                      "归档不存在")
        for bad_reason in ("", "   ", "x", "坏\n原因", "长" * 501):
            _expect_error(lambda r=bad_reason: void_archive(db_path, aid, r, "op", now="2027-01-02 10:00:00"),
                          "原因")
        for bad_by in ("", "   ", "坏\n操作人", "b" * 129):
            _expect_error(lambda b=bad_by: void_archive(db_path, aid, "合规原因", b, now="2027-01-02 10:00:00"),
                          "操作人")
        # 校验失败不得改任何状态、文件或写审计
        rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
        assert len(rows) == 1 and rows[0]["deleted_at"] is None
        assert _audit_rows(db_path, "cold_archive_void") == []
        assert open(m["file_path"], "rb").read() == old_bytes
        assert open(m["manifest_file"], "rb").read() == old_sidecar
        res = void_archive(db_path, aid, "  关账后发现快照不完整  ", " operator ",
                           now="2027-01-02 10:00:00")
        assert res["already_voided"] is False
        assert res["deleted_at"] == "2027-01-02 10:00:00"
        assert res["voided_by"] == "operator" and res["void_reason"] == "关账后发现快照不完整"
        assert res["replaced_by"] is None
        # 旧行仍在、旧文件原样保留
        rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
        assert len(rows) == 1 and rows[0]["archive_id"] == aid
        assert os.path.exists(m["file_path"]) and os.path.exists(m["manifest_file"])
        assert open(m["file_path"], "rb").read() == old_bytes
        assert open(m["manifest_file"], "rb").read() == old_sidecar
        voids = _audit_rows(db_path, "cold_archive_void")
        assert len(voids) == 1, voids
        v = voids[0]
        assert v["username"] == "operator" and v["target"] == aid and v["ts"] == "2027-01-02 10:00:00"
        vd = json.loads(v["detail"])
        assert vd["reason"] == "关账后发现快照不完整" and vd["by"] == "operator"
        assert vd["warehouse_code"] == "WMWHSE1" and vd["table_name"] == "ship_lines"
        assert vd["month"] == "2026-12" and vd["deleted_at"] == "2027-01-02 10:00:00"
        assert vd["replaced_by"] is None and vd["sha256"] == m["sha256"], vd
        # 重复作废：幂等返回，不改原作废信息，不重复审计
        r2 = void_archive(db_path, aid, "关账后发现快照不完整", "operator",
                          now="2027-01-03 10:00:00")
        assert r2["already_voided"] is True
        assert r2["deleted_at"] == "2027-01-02 10:00:00"
        assert len(_audit_rows(db_path, "cold_archive_void")) == 1
        r3 = void_archive(db_path, aid, "另一个不同原因", "other",
                          now="2027-01-04 10:00:00")
        assert r3["already_voided"] is True
        assert r3["voided_by"] == "operator" and r3["void_reason"] == "关账后发现快照不完整"
        assert r3["deleted_at"] == "2027-01-02 10:00:00"
        assert len(_audit_rows(db_path, "cold_archive_void")) == 1
        listed = list_archives(db_path, "WMWHSE1", "ship_lines")
        assert len(listed) == 1 and listed[0]["deleted_at"] == "2027-01-02 10:00:00"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_unique_active_constraint():
    tmp = tempfile.mkdtemp(prefix="cold_void_unique_")
    try:
        db_path = _make_db(tmp)
        m, out_dir = _export_old(db_path, tmp)
        # 直接插第二条 active → 唯一部分索引拒绝
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO cold_archive_manifest(archive_id,warehouse_code,table_name,month,"
                "period_start,period_end,file_name,file_path,row_count,bytes,sha256,"
                "columns_json,per_date_json,numeric_sums_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("dup_active", "WMWHSE1", "ship_lines", "2026-12", "2026-12-01", "2027-01-01",
                 "x.jsonl.gz", os.path.join(out_dir, "x.jsonl.gz"), 0, 0, "00", "[]", "{}", "{}",
                 "2027-01-01 00:00:00"))
            conn.commit()
            raise AssertionError("唯一 active 部分索引应拒绝第二条 active")
        except sqlite3.IntegrityError:
            conn.rollback()
        finally:
            conn.close()
        # export_month 在旧 active 未作废时仍拒绝重复导出，且不写新文件/不写审计
        files_before = _files(out_dir)
        audit_before = len(_audit_rows(db_path))
        _expect_error(lambda: export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                           out_dir=out_dir, created_by="x"),
                      "拒绝重复导出")
        assert _files(out_dir) == files_before
        assert len(_audit_rows(db_path)) == audit_before
        assert len(_manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")) == 1
        # 作废旧 active 后可登记新 active；再插第二条 active 仍被唯一索引拒绝
        void_archive(db_path, m["archive_id"], "作废以释放唯一 active", "tester",
                     now="2027-01-02 10:00:00")
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO cold_archive_manifest(archive_id,warehouse_code,table_name,month,"
                "period_start,period_end,file_name,file_path,row_count,bytes,sha256,"
                "columns_json,per_date_json,numeric_sums_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("new_active_1", "WMWHSE1", "ship_lines", "2026-12", "2026-12-01", "2027-01-01",
                 "y.jsonl.gz", os.path.join(out_dir, "y.jsonl.gz"), 0, 0, "00", "[]", "{}", "{}",
                 "2027-01-02 10:00:00"))
            conn.commit()
        finally:
            conn.close()
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO cold_archive_manifest(archive_id,warehouse_code,table_name,month,"
                "period_start,period_end,file_name,file_path,row_count,bytes,sha256,"
                "columns_json,per_date_json,numeric_sums_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("new_active_2", "WMWHSE1", "ship_lines", "2026-12", "2026-12-01", "2027-01-01",
                 "z.jsonl.gz", os.path.join(out_dir, "z.jsonl.gz"), 0, 0, "00", "[]", "{}", "{}",
                 "2027-01-02 10:00:01"))
            conn.commit()
            raise AssertionError("第二条 active 应被唯一索引拒绝")
        except sqlite3.IntegrityError:
            conn.rollback()
        finally:
            conn.close()
        assert _active_count(db_path) == 1
        assert len(_manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")) == 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_re_export_replaces_active_and_audits():
    tmp = tempfile.mkdtemp(prefix="cold_void_replace_")
    try:
        db_path = _make_db(tmp)
        m, out_dir = _export_old(db_path, tmp)
        old_id = m["archive_id"]
        old_bytes = open(m["file_path"], "rb").read()
        old_sidecar = open(m["manifest_file"], "rb").read()
        # 模拟关账后更正/补齐：改一行金额并补 12-31 一行（范围内）
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE ship_lines SET amount=250.5 WHERE wms_no='A2'")
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,dealer_full,source,authority) "
            "VALUES('WMWHSE1','2026-12-31','A5',12.25,2,'补录','dm','dm')")
        conn.commit()
        conn.close()
        new = re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", old_id,
                              "关账后补齐 12-31 并更正 A2", "operator",
                              out_dir=out_dir, now="2027-01-03 10:00:00")
        new_id = new["archive_id"]
        assert new_id != old_id and new_id.startswith("cold_WMWHSE1_ship_2026-12-")
        assert new["old_archive_id"] == old_id and new["voided_at"] == "2027-01-03 10:00:00"
        assert new["row_count"] == 5 and new["created_by"] == "operator"
        assert new["replaces_archive_id"] == old_id
        assert new["file_name"] == new_id + ".jsonl.gz"
        assert new["manifest_file"].endswith(new_id + ".manifest.json")
        assert new["file_path"] != m["file_path"]
        # 旧文件/旧 sidecar 原样保留，新文件独立存在
        assert os.path.exists(m["file_path"]) and os.path.exists(new["file_path"])
        assert os.path.exists(m["manifest_file"]) and os.path.exists(new["manifest_file"])
        assert open(m["file_path"], "rb").read() == old_bytes
        assert open(m["manifest_file"], "rb").read() == old_sidecar
        side = json.load(open(new["manifest_file"], encoding="utf-8"))
        assert side["created_by"] == "operator" and side["replaces_archive_id"] == old_id
        rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
        assert len(rows) == 2
        by_id = {r["archive_id"]: r for r in rows}
        oldr, newr = by_id[old_id], by_id[new_id]
        assert oldr["deleted_at"] == "2027-01-03 10:00:00"
        assert oldr["voided_by"] == "operator" and oldr["void_reason"] == "关账后补齐 12-31 并更正 A2"
        assert oldr["replaced_by"] == new_id and oldr["replaces_archive_id"] is None
        assert oldr["created_by"] == "alice" and oldr["file_path"] == m["file_path"]
        assert oldr["sha256"] == m["sha256"]
        assert newr["deleted_at"] is None and newr["voided_by"] is None
        assert newr["replaces_archive_id"] == old_id and newr["created_by"] == "operator"
        assert newr["created_at"] == "2027-01-03 10:00:00" and newr["row_count"] == 5
        assert newr["sha256"] == new["sha256"]
        assert _active_count(db_path) == 1
        # 新旧文件内容各自正确；旧文件仍可独立校验/恢复
        new_objs = _read_gz_lines(new["file_path"])
        old_objs = _read_gz_lines(m["file_path"])
        assert len(new_objs) == 6 and len(old_objs) == 5  # 含头行
        new_amounts = {o["wms_no"]: o["amount"] for o in new_objs[1:]}
        old_amounts = {o["wms_no"]: o["amount"] for o in old_objs[1:]}
        assert new_amounts["A2"] == 250.5 and new_amounts.get("A5") == 12.25, new_amounts
        assert old_amounts["A2"] == 200.0 and "A5" not in old_amounts, old_amounts
        vn = verify_archive(db_path, new_id, deep=True)
        vo = verify_archive(db_path, old_id, deep=True)
        assert vn["ok"] is True, vn
        assert vo["ok"] is True and vo["deleted_at"] == "2027-01-03 10:00:00", vo
        restored = restore_month(db_path, old_id, os.path.join(tmp, "restore_old.db"))
        assert restored["row_count"] == 4
        conn = sqlite3.connect(os.path.join(tmp, "restore_old.db"))
        try:
            got = dict(conn.execute("SELECT wms_no, amount FROM restore_ship_2026_12").fetchall())
        finally:
            conn.close()
        assert got["A2"] == 200.0 and "A5" not in got and len(got) == 4, got
        # 审计：作废旧 + 登记新 同事务两条
        voids = [r for r in _audit_rows(db_path, "cold_archive_void") if r["target"] == old_id]
        assert len(voids) == 1
        v = voids[0]
        assert v["username"] == "operator" and v["ts"] == "2027-01-03 10:00:00"
        vd = json.loads(v["detail"])
        assert vd["reason"] == "关账后补齐 12-31 并更正 A2" and vd["by"] == "operator"
        assert vd["replaced_by"] == new_id and vd["sha256"] == m["sha256"]
        ree = _audit_rows(db_path, "cold_archive_reexport")
        assert len(ree) == 1
        r = ree[0]
        assert r["username"] == "operator" and r["target"] == new_id and r["ts"] == "2027-01-03 10:00:00"
        rd = json.loads(r["detail"])
        assert rd["reason"] == "关账后补齐 12-31 并更正 A2" and rd["by"] == "operator"
        assert rd["replaced_archive_id"] == old_id
        assert rd["old_sha256"] == m["sha256"] and rd["new_sha256"] == new["sha256"]
        assert rd["warehouse_code"] == "WMWHSE1" and rd["table_name"] == "ship_lines"
        assert rd["month"] == "2026-12" and rd["row_count"] == 5
        # 重复重导（仍传旧 expect）→ 明确报错，不产生新文件/新行/新审计/双 active
        files_before = _files(out_dir)
        audits_before = len(_audit_rows(db_path))
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", old_id,
                                              "重复调用", "operator", out_dir=out_dir,
                                              now="2027-01-04 10:00:00"),
                      "已于", "拒绝重复重导", new_id)
        assert _files(out_dir) == files_before
        assert len(_audit_rows(db_path)) == audits_before
        assert len(_manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")) == 2
        assert _active_count(db_path) == 1
        active_now = [r for r in _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
                      if r["deleted_at"] is None]
        assert len(active_now) == 1 and active_now[0]["archive_id"] == new_id
        # 不存在的 expect / 不属于该仓表月 / 新 active 但缺原因或操作人
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              "cold_missing", "原因合规", "operator",
                                              out_dir=out_dir), "不存在")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-11", new_id,
                                              "原因合规", "operator", out_dir=out_dir), "不属于")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", new_id,
                                              "", "operator", out_dir=out_dir), "原因")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", new_id,
                                              "原因合规", "", out_dir=out_dir), "操作人")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", "",
                                              "原因合规", "operator", out_dir=out_dir), "expect-archive-id")
        assert _files(out_dir) == files_before and len(_audit_rows(db_path)) == audits_before
        assert _active_count(db_path) == 1 and len(_manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")) == 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_re_export_failure_rolls_back_and_keeps_old_active():
    tmp = tempfile.mkdtemp(prefix="cold_void_fail_")
    try:
        db_path = _make_db(tmp)
        m, out_dir = _export_old(db_path, tmp)
        other = export_month(db_path, "WMWHSE8", "ship_lines", "2026-12", out_dir=out_dir,
                             created_by="alice", now=OLD_NOW)
        old_id = m["archive_id"]
        old_bytes = open(m["file_path"], "rb").read()
        files_base = _files(out_dir)
        audit_base = len(_audit_rows(db_path))
        rows_base = len(_manifest_rows(db_path))

        def assert_preserved():
            rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
            assert len(rows) == 1 and rows[0]["archive_id"] == old_id
            assert rows[0]["deleted_at"] is None and rows[0]["voided_by"] is None
            assert rows[0]["void_reason"] is None and rows[0]["replaced_by"] is None
            assert len(_manifest_rows(db_path)) == rows_base
            assert _active_count(db_path) == 1
            assert len(_audit_rows(db_path, "cold_archive_void")) == 0
            assert len(_audit_rows(db_path, "cold_archive_reexport")) == 0
            assert len(_audit_rows(db_path)) == audit_base
            assert _files(out_dir) == files_base
            assert open(m["file_path"], "rb").read() == old_bytes
            assert os.path.exists(other["file_path"]) and os.path.exists(other["manifest_file"])

        # 参数/归属校验失败都在写文件和事务之前
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              "cold_nope", "原因合规", "operator", out_dir=out_dir),
                      "不存在")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              other["archive_id"], "原因合规", "operator", out_dir=out_dir),
                      "不属于")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "inbound_lines", "2026-12",
                                              old_id, "原因合规", "operator", out_dir=out_dir),
                      "不属于")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-11",
                                              old_id, "原因合规", "operator", out_dir=out_dir),
                      "不属于")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              old_id, "", "operator", out_dir=out_dir), "原因")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              old_id, "x", "operator", out_dir=out_dir), "原因")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              old_id, "原因合规", "", out_dir=out_dir), "操作人")
        _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                              old_id, "原因合规", "  ", out_dir=out_dir), "操作人")
        assert_preserved()

        # 1) 深度校验失败：新文件应清理，旧 active 与旧文件不变，不写账本/审计
        orig_verify = cold_core._verify_manifest_dict

        def failing_verify(manifest, deep=False):
            if deep and manifest.get("replaces_archive_id"):
                return {"ok": False, "problems": ["模拟数值合计不一致"]}
            return orig_verify(manifest, deep=deep)

        cold_core._verify_manifest_dict = failing_verify
        try:
            _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                                  old_id, "模拟校验失败", "operator",
                                                  out_dir=out_dir, now="2027-01-03 10:00:00"),
                          "新归档校验未通过", "旧归档保持 active", "模拟数值合计不一致")
            assert_preserved()
        finally:
            cold_core._verify_manifest_dict = orig_verify

        # 2) 事务内“登记新归档”失败：旧行软作废也必须回滚，新文件清理
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_new_manifest BEFORE INSERT ON cold_archive_manifest "
                "WHEN NEW.archive_id <> '%s' BEGIN SELECT RAISE(ABORT, 'simulated manifest insert failure'); END"
                % old_id)
            conn.commit()
        finally:
            conn.close()
        try:
            _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                                  old_id, "模拟登记失败", "operator",
                                                  out_dir=out_dir, now="2027-01-03 10:00:00"),
                          "替换归档事务失败", "已回滚并保留旧归档 active")
            assert_preserved()
        finally:
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_new_manifest")
                conn.commit()
            finally:
                conn.close()

        # 3) 事务内写审计失败（此时旧行已更新、新行已插入、作废审计已写）：整事务回滚
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TRIGGER fail_reexport_audit BEFORE INSERT ON audit_log "
                "WHEN NEW.action='cold_archive_reexport' "
                "BEGIN SELECT RAISE(ABORT, 'simulated reexport audit failure'); END")
            conn.commit()
        finally:
            conn.close()
        try:
            _expect_error(lambda: re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12",
                                                  old_id, "模拟审计失败", "operator",
                                                  out_dir=out_dir, now="2027-01-03 10:00:00"),
                          "替换归档事务失败", "已回滚并保留旧归档 active")
            assert_preserved()
            # 作废审计也必须随事务回滚
            assert _audit_rows(db_path, "cold_archive_void") == []
        finally:
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("DROP TRIGGER IF EXISTS fail_reexport_audit")
                conn.commit()
            finally:
                conn.close()

        # 4) 故障解除后重试应成功，且只有一条 active
        new = re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", old_id,
                              "故障解除后重试", "operator", out_dir=out_dir,
                              now="2027-01-03 10:00:00")
        rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
        assert len(rows) == 2 and _active_count(db_path) == 1
        oldr = [r for r in rows if r["archive_id"] == old_id][0]
        assert oldr["deleted_at"] == "2027-01-03 10:00:00" and oldr["replaced_by"] == new["archive_id"]
        assert len(_audit_rows(db_path, "cold_archive_void")) == 1
        assert len(_audit_rows(db_path, "cold_archive_reexport")) == 1
        assert open(m["file_path"], "rb").read() == old_bytes
        assert len(_read_gz_lines(new["file_path"])) == 5
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_re_export_rejects_stale_snapshot_if_db_changes_after_export():
    """导出完成到替换事务之间源表被修改：事务内重算发现不一致，拒绝替换并保旧。"""
    tmp = tempfile.mkdtemp(prefix="cold_void_stale_")
    try:
        db_path = _make_db(tmp)
        m, out_dir = _export_old(db_path, tmp)
        old_id = m["archive_id"]
        old_bytes = open(m["file_path"], "rb").read()
        files_base = _files(out_dir)
        audit_base = len(_audit_rows(db_path))
        orig_write = cold_core._write_export_files
        calls = {"n": 0}

        def write_then_drift(*args, **kwargs):
            manifest = orig_write(*args, **kwargs)
            calls["n"] += 1
            # 改非数值字段：行数/数值合计都没变，只有逐行哈希能发现快照已过期
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "UPDATE ship_lines SET dealer_full='关账后更正' "
                    "WHERE warehouse_code='WMWHSE1' AND wms_no='A2'")
                conn.commit()
            finally:
                conn.close()
            return manifest

        cold_core._write_export_files = write_then_drift
        try:
            _expect_error(lambda: re_export_month(
                db_path, "WMWHSE1", "ship_lines", "2026-12", old_id,
                "模拟导出后源表变化", "operator", out_dir=out_dir,
                now="2027-01-03 10:00:00"),
                "新归档与当前库不一致", "导出后数据已变化", "旧归档 active", "行内容已变化")
        finally:
            cold_core._write_export_files = orig_write
        assert calls["n"] == 1
        rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
        assert len(rows) == 1 and rows[0]["archive_id"] == old_id
        assert rows[0]["deleted_at"] is None and rows[0]["replaced_by"] is None
        assert _active_count(db_path) == 1
        assert len(_audit_rows(db_path, "cold_archive_void")) == 0
        assert len(_audit_rows(db_path, "cold_archive_reexport")) == 0
        assert len(_audit_rows(db_path)) == audit_base
        assert _files(out_dir) == files_base
        assert open(m["file_path"], "rb").read() == old_bytes
        old_objs = _read_gz_lines(m["file_path"])
        assert {o["wms_no"]: o["dealer_full"] for o in old_objs[1:]}["A2"] == "李四"

        # 使用最新数据重试成功，新归档包含变更后的字段
        new = re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", old_id,
                              "使用最新快照重试", "operator", out_dir=out_dir,
                              now="2027-01-04 10:00:00")
        assert new["row_count"] == 4 and new["old_archive_id"] == old_id
        objs = _read_gz_lines(new["file_path"])
        got = {o["wms_no"]: o["dealer_full"] for o in objs[1:]}
        assert got["A2"] == "关账后更正", got
        assert _active_count(db_path) == 1
        assert open(m["file_path"], "rb").read() == old_bytes
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_void_and_reexport():
    tmp = tempfile.mkdtemp(prefix="cold_void_cli_")
    try:
        db_path = _make_db(tmp)
        m, out_dir = _export_old(db_path, tmp)
        old_id = m["archive_id"]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        def run(*args):
            return subprocess.run([sys.executable, "-B", "-m", "tools.cold_archive"] + list(args),
                                  cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")

        # 缺 --by 由 argparse 拒绝
        p = run("void", "--db", db_path, "--archive-id", old_id, "--reason", "测试原因")
        assert p.returncode == 2, (p.returncode, p.stderr)
        # 显式空操作人/短原因由核心校验拒绝并输出中文错误，旧归档不变
        p = run("void", "--db", db_path, "--archive-id", old_id, "--reason", "测试原因", "--by", "")
        assert p.returncode == 2 and "操作人必填" in p.stderr, (p.returncode, p.stderr)
        p = run("void", "--db", db_path, "--archive-id", old_id, "--reason", "x", "--by", "cli-op")
        assert p.returncode == 2 and "原因" in p.stderr, (p.returncode, p.stderr)
        assert _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")[0]["deleted_at"] is None

        p = run("re-export", "--db", db_path, "--warehouse", "WMWHSE1", "--table", "ship_lines",
                "--month", "2026-12", "--expect-archive-id", old_id,
                "--reason", "CLI 受控重导", "--by", "cli-op", "--out-dir", out_dir,
                "--now", "2027-01-05 10:00:00")
        assert p.returncode == 0, p.stderr + p.stdout
        new = json.loads(p.stdout)
        assert new["old_archive_id"] == old_id and new["row_count"] == 4
        new_id = new["archive_id"]
        assert new_id != old_id and new["created_by"] == "cli-op"
        assert os.path.exists(m["file_path"]) and os.path.exists(new["file_path"])
        assert _active_count(db_path) == 1
        # 重复 CLI 重导（旧 expect）→ 退出码 2、明确报错、无新文件
        files_before = _files(out_dir)
        p = run("re-export", "--db", db_path, "--warehouse", "WMWHSE1", "--table", "ship_lines",
                "--month", "2026-12", "--expect-archive-id", old_id,
                "--reason", "重复 CLI 重导", "--by", "cli-op", "--out-dir", out_dir,
                "--now", "2027-01-06 10:00:00")
        assert p.returncode == 2 and "拒绝重复重导" in p.stderr, (p.returncode, p.stderr)
        assert _files(out_dir) == files_before
        active_now = [r for r in _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")
                      if r["deleted_at"] is None]
        assert len(active_now) == 1 and active_now[0]["archive_id"] == new_id
        p = run("verify", "--db", db_path, "--archive-id", new_id, "--deep")
        assert p.returncode == 0 and json.loads(p.stdout)["ok"] is True, p.stderr + p.stdout

        # CLI void 正常路径 + 重复幂等
        inbound = export_month(db_path, "WMWHSE1", "inbound_lines", "2026-12", out_dir=out_dir,
                               created_by="alice", now=OLD_NOW)
        iid = inbound["archive_id"]
        p = run("void", "--db", db_path, "--archive-id", iid,
                "--reason", "CLI 作废测试", "--by", "cli-op", "--now", "2027-01-06 10:00:00")
        assert p.returncode == 0, p.stderr + p.stdout
        v = json.loads(p.stdout)
        assert v["already_voided"] is False and v["voided_by"] == "cli-op"
        assert v["void_reason"] == "CLI 作废测试" and v["deleted_at"] == "2027-01-06 10:00:00"
        p = run("void", "--db", db_path, "--archive-id", iid,
                "--reason", "CLI 作废测试", "--by", "cli-op", "--now", "2027-01-07 10:00:00")
        assert p.returncode == 0, p.stderr + p.stdout
        assert json.loads(p.stdout)["already_voided"] is True
        assert len([r for r in _audit_rows(db_path, "cold_archive_void") if r["target"] == iid]) == 1
        assert os.path.exists(inbound["file_path"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_verify_deep_recomputes_numeric_sums_and_day_sha():
    tmp = tempfile.mkdtemp(prefix="cold_void_verify_")
    try:
        db_path = _make_db(tmp)
        m, _ = _export_old(db_path, tmp)
        aid = m["archive_id"]
        assert verify_archive(db_path, aid, deep=True)["ok"] is True
        row = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-12")[0]
        orig_total = row["numeric_sums_json"]
        orig_per_date = row["per_date_json"]
        orig_sha = row["sha256"]
        orig_bytes = row["bytes"]

        def set_col(col, val):
            conn = sqlite3.connect(db_path)
            try:
                conn.execute("UPDATE cold_archive_manifest SET %s=? WHERE archive_id=?" % col, (val, aid))
                conn.commit()
            finally:
                conn.close()

        # 1) 只篡改账本顶层 numeric_sums：浅校验看不出，deep 必须重算并拒绝
        totals = json.loads(orig_total)
        totals["amount"] = float(totals["amount"]) + 1.0
        set_col("numeric_sums_json", json.dumps(totals, ensure_ascii=False))
        assert verify_archive(db_path, aid, deep=False)["ok"] is True
        v = verify_archive(db_path, aid, deep=True)
        assert v["ok"] is False, v
        assert any("顶层 numeric_sums" in p or "数值列合计不一致" in p for p in v["problems"]), v["problems"]
        assert v.get("deep_numeric_sums_checked") is True
        set_col("numeric_sums_json", orig_total)

        # 2) 只篡改逐日 numeric_sums：deep 必须拒绝并指出日期
        per_date = json.loads(orig_per_date)
        day = sorted(per_date.keys())[0]
        per_date[day]["numeric_sums"]["amount"] = float(per_date[day]["numeric_sums"]["amount"]) + 1.0
        set_col("per_date_json", json.dumps(per_date, ensure_ascii=False))
        assert verify_archive(db_path, aid, deep=False)["ok"] is True
        v = verify_archive(db_path, aid, deep=True)
        assert v["ok"] is False, v
        assert any("逐日数值列合计不一致 %s" % day in p for p in v["problems"]), v["problems"]
        # 3) 只篡改逐日 sha256：deep 必须拒绝
        per_date2 = json.loads(orig_per_date)
        per_date2[day]["sha256"] = "0" * 64
        set_col("per_date_json", json.dumps(per_date2, ensure_ascii=False))
        v = verify_archive(db_path, aid, deep=True)
        assert v["ok"] is False and any("逐日 sha256 不一致 %s" % day in p for p in v["problems"]), v
        set_col("per_date_json", orig_per_date)
        set_col("numeric_sums_json", orig_total)

        # 4) 行内容与整文件 sha/bytes 被同步篡改（账本文件摘要重算），deep 仍靠逐日 sha/数值重算识破
        with gzip.open(m["file_path"], "rb") as gz:
            raw_lines = gz.read().splitlines(keepends=True)
        out_lines = [raw_lines[0]]
        changed = False
        for raw in raw_lines[1:]:
            obj = json.loads(raw.decode("utf-8"))
            if obj.get("wms_no") == "A1":
                obj["amount"] = float(obj["amount"]) + 10.0
                changed = True
            out_lines.append((json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")) + "\n").encode("utf-8"))
        assert changed
        with open(m["file_path"], "wb") as raw_fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0, compresslevel=6) as gz:
                for line in out_lines:
                    gz.write(line)
        new_bytes = os.path.getsize(m["file_path"])
        new_sha = hashlib.sha256(open(m["file_path"], "rb").read()).hexdigest()
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("UPDATE cold_archive_manifest SET bytes=?, sha256=? WHERE archive_id=?",
                         (new_bytes, new_sha, aid))
            conn.commit()
        finally:
            conn.close()
        assert verify_archive(db_path, aid, deep=False)["ok"] is True
        v = verify_archive(db_path, aid, deep=True)
        assert v["ok"] is False, v
        joined = "; ".join(v["problems"])
        assert "逐日 sha256 不一致" in joined, v["problems"]
        assert "逐日数值列合计不一致" in joined, v["problems"]
        assert "顶层 numeric_sums" in joined or "数值列合计不一致" in joined, v["problems"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cleanup_uses_new_active_archive_after_re_export():
    tmp = tempfile.mkdtemp(prefix="cold_void_cleanup_")
    try:
        db_path = _make_cleanup_db(tmp)
        set_policy(db_path, "WMWHSE1", enabled=True, by="tester", now="2026-12-01 00:00:00")
        old = export_month(db_path, "WMWHSE1", "ship_lines", "2026-11", out_dir=os.path.join(tmp, "cold_archive"),
                           created_by="tester", now="2026-12-01 02:00:00")
        ack_archive(db_path, old["archive_id"], "外接盘/2026-11", ack_by="tester",
                    now="2026-12-02 10:00:00")
        # 关账后补录一条 dm 行（已终态、更新时间很老）：旧归档行数/数值已不匹配
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,source,authority,"
            "status,erp_required,erp_status,updated_at) "
            "VALUES('WMWHSE1','2026-11-01','D3',50.0,1,'dm','dm','已全部发运','否','','2026-11-01 10:00:00')")
        conn.commit()
        conn.close()

        def find(rep):
            for wh in rep["warehouses"]:
                for tb in wh["tables"]:
                    for item in tb["days"]:
                        if item["date"] == "2026-11-01":
                            return item
            return None

        # 旧归档 active 但已与当前行不符：cleanup 拦截，不删任何行
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today="2026-12-30")
        it = find(rep)
        assert it["archive_id"] == old["archive_id"] and it["eligible"] is False, it
        assert any(r.startswith("archive_rows_mismatch") for r in it["reasons"]), it["reasons"]
        assert "archive_numeric_sums_mismatch" in it["reasons"], it["reasons"]
        conn = sqlite3.connect(db_path)
        assert conn.execute("SELECT COUNT(*) FROM ship_lines WHERE authority='dm'").fetchone()[0] == 3
        conn.close()
        # 受控重导：生成新归档；新归档尚未盘外确认时仍拦截
        new = re_export_month(db_path, "WMWHSE1", "ship_lines", "2026-11", old["archive_id"],
                              "关账后补录 D3，重新导出完整月", "tester",
                              out_dir=os.path.join(tmp, "cold_archive"), now="2026-12-06 10:00:00")
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today="2026-12-30")
        it = find(rep)
        assert it["archive_id"] == new["archive_id"], it
        assert "archive_not_acked_offsite" in it["reasons"], it["reasons"]
        assert not any(r.startswith("archive_rows_mismatch") for r in it["reasons"]), it["reasons"]
        # 人工盘外确认新归档后：cleanup 使用新归档并通过全部门禁，只删 dm，保留 legacy
        ack_archive(db_path, new["archive_id"], "外接盘/2026-11-新", ack_by="tester",
                    now="2026-12-07 09:00:00")
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today="2026-12-30")
        it = find(rep)
        assert it["eligible"] is True and it["archive_id"] == new["archive_id"], it
        assert it["archive_rows"] == 4, it
        rep = cleanup_days(db_path, warehouse_code="WMWHSE1", table="ship_lines", today="2026-12-30",
                           apply=True, by="tester")
        it = find(rep)
        assert it.get("status") == "deleted" and it["deleted"] == 3, it
        conn = sqlite3.connect(db_path)
        try:
            left = conn.execute(
                "SELECT wms_no, authority FROM ship_lines WHERE warehouse_code='WMWHSE1' "
                "AND biz_date='2026-11-01' ORDER BY wms_no").fetchall()
        finally:
            conn.close()
        assert left == [("L1", "legacy")], left
        # 清理审计指向新归档
        cl = _audit_rows(db_path, "cold_archive_cleanup")
        assert len(cl) == 1, cl
        cd = json.loads(cl[0]["detail"])
        assert cd["archive_id"] == new["archive_id"] and cd["rows_deleted"] == 3, cd
        assert cl[0]["target"] == "WMWHSE1/ship_lines/2026-11-01"
        # 旧归档行与旧文件仍在，且旧/新均可深度校验
        rows = _manifest_rows(db_path, "WMWHSE1", "ship_lines", "2026-11")
        assert len(rows) == 2 and _active_count(db_path, "WMWHSE1", "ship_lines", "2026-11") == 1
        oldr = [r for r in rows if r["archive_id"] == old["archive_id"]][0]
        assert oldr["deleted_at"] == "2026-12-06 10:00:00" and oldr["replaced_by"] == new["archive_id"]
        assert os.path.exists(old["file_path"]) and os.path.exists(new["file_path"])
        assert verify_archive(db_path, old["archive_id"], deep=True)["ok"] is True
        assert verify_archive(db_path, new["archive_id"], deep=True)["ok"] is True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [
        test_export_and_ack_write_audit,
        test_void_validation_audit_and_idempotent,
        test_unique_active_constraint,
        test_re_export_replaces_active_and_audits,
        test_re_export_failure_rolls_back_and_keeps_old_active,
        test_re_export_rejects_stale_snapshot_if_db_changes_after_export,
        test_cli_void_and_reexport,
        test_verify_deep_recomputes_numeric_sums_and_day_sha,
        test_cleanup_uses_new_active_archive_after_re_export,
    ]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
