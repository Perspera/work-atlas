# -*- coding: utf-8 -*-
"""M4 冷归档 export/ack/list/verify 隔离测试（临时 SQLite，不联网、不碰正式库）。"""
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
    ALLOWED_TABLES,
    ColdArchiveError,
    ack_archive,
    export_month,
    list_archives,
    restore_month,
    verify_archive,
)
from tools.cold_archive.core import _month_bounds  # noqa: E402


def _make_db(tmp):
    path = os.path.join(tmp, "dashboard.db")
    conn = sqlite3.connect(path)
    conn.executescript(db.SCHEMA)
    ship = [
        ("WMWHSE1", "2026-12-01", "A1", 100.5, 2, "张三"),
        ("WMWHSE1", "2026-12-01", "A2", 200.0, 3, "李四"),
        ("WMWHSE1", "2026-12-31", "A3", 50.25, 1, None),
        ("WMWHSE1", "2027-01-01", "B1", 999.0, 9, "次月"),
        ("WMWHSE1", "2026-11-30", "N1", 1.0, 1, "上月"),
        ("WMWHSE8", "2026-12-05", "O1", 2.0, 1, "别仓"),
        ("WMWHSE8", "2026-12-06", "O2", 3.0, 1, "别仓"),
        ("WMWHSE1", None, "Z1", 1.0, 1, "空日期"),
    ]
    for wh, day, wms, amount, qty, dealer in ship:
        conn.execute(
            "INSERT INTO ship_lines(warehouse_code,biz_date,wms_no,amount,qty,dealer_full,source,authority) "
            "VALUES(?,?,?,?,?,?,'dm','dm')", (wh, day, wms, amount, qty, dealer))
    inbound = [
        ("WMWHSE1", "2026-12-10", "R1", 5.0, 4.0),
        ("WMWHSE1", "2026-12-10", "R2", 2.5, 0.0),
        ("WMWHSE1", "2027-01-02", "R3", 1.0, 1.0),
    ]
    for wh, day, recv_no, qty_recv, qty_put in inbound:
        conn.execute(
            "INSERT INTO inbound_lines(warehouse_code,biz_date,recv_no,qty_recv,qty_put,source,authority) "
            "VALUES(?,?,?,?,?,'dm','dm')", (wh, day, recv_no, qty_recv, qty_put))
    conn.commit()
    conn.close()
    return path


def _read_gz_lines(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def _out_files(out_dir):
    return sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []


def test_export_ship_month():
    tmp = tempfile.mkdtemp(prefix="cold_archive_")
    try:
        db_path = _make_db(tmp)
        out_dir = os.path.join(tmp, "cold_archive")
        m = export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", out_dir=out_dir,
                         created_by="tester", now="2026-12-30 02:00:00")
        # 过滤：只含 WMWHSE1 + 2026-12，排除别仓/上/次月/空日期
        assert m["row_count"] == 3, m["row_count"]
        assert m["warehouse_code"] == "WMWHSE1" and m["table"] == "ship_lines"
        assert m["schema_version"] == 1
        assert m["period_start"] == "2026-12-01" and m["period_end"] == "2027-01-01"
        assert m["file_name"] == "cold_WMWHSE1_ship_2026-12.jsonl.gz", m["file_name"]
        assert m["file_path"] == os.path.join(out_dir, m["file_name"])
        assert m["created_at"] == "2026-12-30 02:00:00"
        assert m["created_by"] == "tester"
        assert m["retention_until"] == "2028-12-30 02:00:00", m["retention_until"]
        assert m["bytes"] == os.path.getsize(m["file_path"])
        h = hashlib.sha256(open(m["file_path"], "rb").read()).hexdigest()
        assert m["sha256"] == h
        # 逐日行数 + 金额校验和
        assert set(m["per_date"]) == {"2026-12-01", "2026-12-31"}
        assert m["per_date"]["2026-12-01"]["rows"] == 2
        assert m["per_date"]["2026-12-31"]["rows"] == 1
        assert abs(m["per_date"]["2026-12-01"]["numeric_sums"]["amount"] - 300.5) < 1e-9
        assert abs(m["per_date"]["2026-12-31"]["numeric_sums"]["amount"] - 50.25) < 1e-9
        assert abs(m["numeric_sums"]["amount"] - 350.75) < 1e-9
        assert abs(m["numeric_sums"]["qty"] - 6.0) < 1e-9
        # 内容：头 + 3 行，行内容与源一致（含中文/None）
        lines = _read_gz_lines(m["file_path"])
        assert len(lines) == 4, len(lines)
        head = lines[0]
        assert head["_kind"] == "cold_archive_header"
        assert head["warehouse_code"] == "WMWHSE1" and head["table"] == "ship_lines"
        assert head["schema_version"] == 1 and head["month"] == "2026-12"
        assert "amount" in head["columns"] and "amount" in m["columns"]
        rows = lines[1:]
        assert set(r["wms_no"] for r in rows) == {"A1", "A2", "A3"}
        a1 = [r for r in rows if r["wms_no"] == "A1"][0]
        assert a1["dealer_full"] == "张三" and abs(a1["amount"] - 100.5) < 1e-9
        a3 = [r for r in rows if r["wms_no"] == "A3"][0]
        assert a3["dealer_full"] is None
        # sidecar 与返回值一致
        side = json.load(open(os.path.join(out_dir, "cold_WMWHSE1_ship_2026-12.manifest.json"),
                              encoding="utf-8"))
        assert side["archive_id"] == m["archive_id"] and side["sha256"] == m["sha256"]
        assert side["per_date"] == m["per_date"] and side["created_by"] == "tester"
        # 账本已写入
        listed = list_archives(db_path)
        assert len(listed) == 1 and listed[0]["archive_id"] == m["archive_id"]
        assert listed[0]["columns"][:2] == ["id", "order_date"]
        assert listed[0]["offsite_ack_at"] is None and listed[0]["deleted_at"] is None
        # 重复导出被拒（同仓同表同月仍有未删除归档），文件不增加
        before = _out_files(out_dir)
        try:
            export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", out_dir=out_dir)
            raise AssertionError("重复导出应该被拒绝")
        except ColdArchiveError as exc:
            assert "拒绝重复导出" in str(exc), str(exc)
        assert _out_files(out_dir) == before
        assert len(list_archives(db_path)) == 1
        # 其它仓同月可导
        m8 = export_month(db_path, "WMWHSE8", "ship_lines", "2026-12", out_dir=out_dir)
        assert m8["row_count"] == 2 and m8["file_name"] == "cold_WMWHSE8_ship_2026-12.jsonl.gz"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_export_inbound_and_filters():
    tmp = tempfile.mkdtemp(prefix="cold_archive_")
    try:
        db_path = _make_db(tmp)
        out_dir = os.path.join(tmp, "out")
        m = export_month(db_path, "WMWHSE1", "inbound_lines", "2026-12", out_dir=out_dir)
        assert m["row_count"] == 2 and m["file_name"] == "cold_WMWHSE1_inbound_2026-12.jsonl.gz"
        assert abs(m["numeric_sums"]["qty_recv"] - 7.5) < 1e-9
        assert abs(m["per_date"]["2026-12-10"]["numeric_sums"]["qty_put"] - 4.0) < 1e-9
        lines = _read_gz_lines(m["file_path"])
        assert lines[0]["table"] == "inbound_lines" and len(lines) == 3
        assert set(r["recv_no"] for r in lines[1:]) == {"R1", "R2"}
        # 正常月份但无数据：仍生成空归档（只有头，0 行），供清理候选/审计留痕
        m0 = export_month(db_path, "WMWHSE1", "inbound_lines", "2026-11", out_dir=out_dir)
        assert m0["row_count"] == 0 and m0["per_date"] == {} and len(_read_gz_lines(m0["file_path"])) == 1
        # 非白名单表 / 非法月份 / 非法仓名
        for args in (("WMWHSE1", "meta", "2026-12"), ("WMWHSE1", "ship_lines", "2026-13"),
                     ("WMWHSE1", "ship_lines", "2026-1"), ("../x", "ship_lines", "2026-12")):
            try:
                export_month(db_path, args[0], args[1], args[2], out_dir=out_dir)
                raise AssertionError("应该拒绝：%r" % (args,))
            except ColdArchiveError:
                pass
        assert _month_bounds("2026-12") == ("2026-12-01", "2027-01-01")
        assert _month_bounds("2027-01") == ("2027-01-01", "2027-02-01")
        assert "meta" not in ALLOWED_TABLES
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_ack_list_verify():
    tmp = tempfile.mkdtemp(prefix="cold_archive_")
    try:
        db_path = _make_db(tmp)
        out_dir = os.path.join(tmp, "out")
        m = export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", out_dir=out_dir)
        mi = export_month(db_path, "WMWHSE1", "inbound_lines", "2026-12", out_dir=out_dir)
        # ack 未知 / 缺 copied-to
        for kwargs in ({"archive_id": "nope", "copied_to": "x"}, {"archive_id": m["archive_id"], "copied_to": "  "}):
            try:
                ack_archive(db_path, **kwargs)
                raise AssertionError("应该拒绝：%r" % kwargs)
            except ColdArchiveError:
                pass
        a1 = ack_archive(db_path, m["archive_id"], "外接盘/2026-12", ack_by="张三", now="2026-12-31 10:00:00")
        assert a1["already_acked"] is False
        assert a1["offsite_ack_at"] == "2026-12-31 10:00:00"
        assert a1["offsite_ack_by"] == "张三" and a1["offsite_copied_to"] == "外接盘/2026-12"
        # 幂等：第二次不改写第一次的确认信息
        a2 = ack_archive(db_path, m["archive_id"], "另一路径", ack_by="李四", now="2027-01-01 00:00:00")
        assert a2["already_acked"] is True
        assert a2["offsite_ack_at"] == "2026-12-31 10:00:00" and a2["offsite_copied_to"] == "外接盘/2026-12"
        assert a2["offsite_ack_by"] == "张三"
        # list 过滤与解码
        all_rows = list_archives(db_path)
        assert len(all_rows) == 2
        assert len(list_archives(db_path, warehouse_code="WMWHSE1", table_name="inbound_lines")) == 1
        assert len(list_archives(db_path, warehouse_code="WMWHSE8")) == 0
        row = list_archives(db_path, table_name="ship_lines")[0]
        assert isinstance(row["columns"], list) and isinstance(row["per_date"], dict)
        assert isinstance(row["numeric_sums"], dict) and row["offsite_ack_at"] is not None
        # verify：正常
        v = verify_archive(db_path, m["archive_id"])
        assert v["ok"] is True and v["actual_sha256"] == m["sha256"] and v["actual_bytes"] == m["bytes"]
        vd = verify_archive(db_path, m["archive_id"], deep=True)
        assert vd["ok"] is True and vd["deep_rows"] == 3, vd
        vi = verify_archive(db_path, mi["archive_id"], deep=True)
        assert vi["ok"] is True and vi["deep_rows"] == 2 and vi["offsite_ack_at"] is None
        # verify：文件被改 → sha/字节不符，ok=False；deep 仍能读时行数不变但不影响 sha 判定
        with open(m["file_path"], "ab") as fh:
            fh.write(b"tampered")
        vt = verify_archive(db_path, m["archive_id"])
        assert vt["ok"] is False and any("sha256" in p for p in vt["problems"])
        # verify：文件缺失 → 不抛异常，ok=False 且列出问题
        os.remove(mi["file_path"])
        vm = verify_archive(db_path, mi["archive_id"])
        assert vm["ok"] is False and any("文件不存在" in p for p in vm["problems"])
        # verify 未知 id
        try:
            verify_archive(db_path, "nope")
            raise AssertionError("应该拒绝未知 archive_id")
        except ColdArchiveError:
            pass
        # 重复导出被拒；但 ack 后再导仍被拒（门禁在清理不在 ack）
        try:
            export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", out_dir=out_dir)
            raise AssertionError("应该拒绝重复导出")
        except ColdArchiveError:
            pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_smoke():
    tmp = tempfile.mkdtemp(prefix="cold_archive_")
    try:
        db_path = _make_db(tmp)
        out_dir = os.path.join(tmp, "cli_out")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        p = subprocess.run(
            [sys.executable, "-m", "tools.cold_archive", "export", "--db", db_path,
             "--warehouse", "WMWHSE8", "--table", "ship_lines", "--month", "2026-12",
             "--out-dir", out_dir, "--by", "cli", "--now", "2026-12-30 03:00:00"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        assert p.returncode == 0, p.stderr + p.stdout
        m = json.loads(p.stdout)
        assert m["row_count"] == 2 and m["created_by"] == "cli"
        assert m["archive_id"].startswith("cold_WMWHSE8_ship_2026-12-")
        p = subprocess.run(
            [sys.executable, "-m", "tools.cold_archive.ack", "--db", db_path,
             "--archive-id", m["archive_id"], "--copied-to", "移动硬盘E:/冷归档",
             "--by", "cli-ack", "--now", "2026-12-31 09:00:00"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        assert p.returncode == 0, p.stderr + p.stdout
        a = json.loads(p.stdout)
        assert a["already_acked"] is False and a["offsite_ack_at"] == "2026-12-31 09:00:00"
        assert a["offsite_copied_to"] == "移动硬盘E:/冷归档"
        p = subprocess.run(
            [sys.executable, "-m", "tools.cold_archive", "list", "--db", db_path, "--warehouse", "WMWHSE8"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        assert p.returncode == 0, p.stderr + p.stdout
        rows = json.loads(p.stdout)
        assert len(rows) == 1 and rows[0]["offsite_ack_by"] == "cli-ack"
        p = subprocess.run(
            [sys.executable, "-m", "tools.cold_archive", "verify", "--db", db_path,
             "--archive-id", m["archive_id"], "--deep"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        assert p.returncode == 0, p.stderr + p.stdout
        assert json.loads(p.stdout)["ok"] is True
        p = subprocess.run(
            [sys.executable, "-m", "tools.cold_archive", "restore", "--db", db_path,
             "--archive-id", m["archive_id"], "--out", os.path.join(tmp, "cli_restore.db")],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        assert p.returncode == 0, p.stderr + p.stdout
        assert json.loads(p.stdout)["row_count"] == 2
        # 错误路径：未知 archive → 退出码 2
        p = subprocess.run(
            [sys.executable, "-m", "tools.cold_archive.ack", "--db", db_path,
             "--archive-id", "nope", "--copied-to", "x"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        assert p.returncode == 2, p.returncode
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_restore_to_temp_db():
    tmp = tempfile.mkdtemp(prefix="cold_archive_")
    try:
        db_path = _make_db(tmp)
        out_dir = os.path.join(tmp, "out")
        m = export_month(db_path, "WMWHSE1", "ship_lines", "2026-12", out_dir=out_dir)
        out = os.path.join(tmp, "restore", "audit.db")
        res = restore_month(db_path, m["archive_id"], out)
        assert res["row_count"] == 3 and res["table"] == "restore_ship_2026_12", res
        conn = sqlite3.connect(out)
        rows = conn.execute('SELECT wms_no, amount, qty, dealer_full, warehouse_code FROM "restore_ship_2026_12" '
                            'ORDER BY wms_no').fetchall()
        assert [r[0] for r in rows] == ["A1", "A2", "A3"], rows
        assert abs(rows[0][1] - 100.5) < 1e-9 and abs(rows[0][2] - 2) < 1e-9
        assert rows[0][3] == "张三" and rows[0][4] == "WMWHSE1"
        assert rows[2][3] is None
        meta = conn.execute("SELECT archive_id, table_name, month, row_count, sha256 FROM _cold_restore_meta").fetchall()
        assert len(meta) == 1 and meta[0][0] == m["archive_id"] and meta[0][3] == 3
        conn.close()
        # 自定义表名
        out_custom = os.path.join(tmp, "restore2.db")
        res2 = restore_month(db_path, m["archive_id"], out_custom, table_name="my_ship_audit")
        assert res2["table"] == "my_ship_audit"
        # 已存在的目标文件拒绝覆盖
        try:
            restore_month(db_path, m["archive_id"], out)
            raise AssertionError("已存在的目标库应被拒绝")
        except ColdArchiveError as exc:
            assert "拒绝覆盖" in str(exc), str(exc)
        # 归档文件被篡改 → 校验失败拒绝恢复，不留下目标文件
        with open(m["file_path"], "ab") as fh:
            fh.write(b"tamper")
        out2 = os.path.join(tmp, "should_not_exist.db")
        try:
            restore_month(db_path, m["archive_id"], out2)
            raise AssertionError("篡改的归档应拒绝恢复")
        except ColdArchiveError as exc:
            assert "校验未通过" in str(exc), str(exc)
        assert not os.path.exists(out2)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_export_ship_month, test_export_inbound_and_filters, test_ack_list_verify, test_cli_smoke,
             test_restore_to_temp_db]
    for fn in tests:
        fn()
        print("PASS", fn.__name__)
    print("ALL PASS (%d)" % len(tests))


if __name__ == "__main__":
    main()
