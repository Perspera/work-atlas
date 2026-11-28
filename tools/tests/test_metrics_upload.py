# -*- coding: utf-8 -*-
"""指标监控取数测试：当天文件夹优先 / 本机上传落盘与清理 / 新品清单导入。

只用临时目录与临时库，不读写线上 data/。
"""
import io
import os
import sqlite3
import sys
import tempfile
import zipfile
from datetime import date, datetime

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend import exporting  # noqa: E402
from backend.collect import pms_ingest  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def temp_conn():
    handle = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    handle.close()
    conn = sqlite3.connect(handle.name, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn, handle.name


def touch(path, content=b"PK\x03\x04dummy"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(content)


def main():
    work = tempfile.mkdtemp(prefix="metrics_test_")
    zroot = os.path.join(work, "z")
    uroot = os.path.join(work, "upload")
    z_day21 = os.path.join(zroot, "2026年", "11月", "11月21日", pms_ingest.TARGET_FILE)
    touch(z_day21)
    u_day22 = os.path.join(uroot, "2026年", "11月", "11月22日", pms_ingest.TARGET_FILE)
    touch(u_day22)
    config = {"pms_root": zroot, "pms_upload_dir": uroot}

    picked = pms_ingest.discover_source(config, today="2026-11-22")
    check("当天文件夹优先", picked and picked["path"] == u_day22 and picked["source"] == "upload", str(picked))
    picked = pms_ingest.discover_source(config, today="2026-11-23")
    check("当天没有则回退最近一次", picked and picked["export_date"] == "2026-11-22", str(picked))

    touch(z_day22 := os.path.join(zroot, "2026年", "11月", "11月22日", pms_ingest.TARGET_FILE))
    os.utime(z_day22, (1700000000, 1700000000))
    os.utime(u_day22, (1700000000, 1700000000))
    picked = pms_ingest.discover_source(config, today="2026-11-22")
    check("同日同时间 Z 盘优先", picked and picked["path"] == z_day22 and picked["source"] == "pms", str(picked))

    flat = os.path.join(uroot, "2026年", "11月", pms_ingest.TARGET_FILE)
    touch(flat)
    flat_ts = datetime(2026, 11, 20, 12, 0, 0).timestamp()
    os.utime(flat, (flat_ts, flat_ts))
    picked = pms_ingest.discover_source(config, today="2026-11-20")
    check("月目录平铺文件按 mtime 取当天", picked and picked["path"] == flat and picked["export_date"] == "2026-11-20", str(picked))

    # ---- 本机上传落盘（用真实今天，避免测试随日期过期） ----
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("xl/workbook.xml", "<workbook/>")
    raw = buffer.getvalue()
    check("xlsx 魔数通过", raw[:4] == b"PK\x03\x04")
    today = date.today()
    day = today.isoformat()
    target = pms_ingest.save_upload(config, raw, day=day)
    expected_target = os.path.join(
        uroot,
        "%04d年" % today.year,
        "%d月" % today.month,
        "%d月%d日" % (today.month, today.day),
        pms_ingest.TARGET_FILE,
    )
    check("上传落盘到 upload 根当天目录", target == expected_target, target)
    check("上传后文件内容完整", open(target, "rb").read() == raw)
    try:
        pms_ingest.save_upload(config, b"not-a-zip", day=day)
        check("非 xlsx 被拒绝", False)
    except ValueError as exc:
        check("非 xlsx 被拒绝", "xlsx" in str(exc), str(exc))

    old_dir = os.path.join(uroot, "2020年", "1月", "1月1日")
    touch(os.path.join(old_dir, pms_ingest.TARGET_FILE))
    removed = pms_ingest.prune_uploads(config, keep_days=1)
    check("超过保留期的上传被清理", removed >= 1 and not os.path.isdir(old_dir), str(removed))
    check("当天的上传不被清理", os.path.isfile(target))

    # ---- 月份归一化 ----
    for raw_month, expected in (
        ("2026-11", "2026-11"),
        ("2026/11", "2026-11"),
        ("202611", "2026-11"),
        ("2026年11月", "2026-11"),
        ("2026-11-22", "2026-11"),
        ("11月", "2026-11"),
    ):
        got = pms_ingest.normalize_month(raw_month)
        check("月份归一化 %s" % raw_month, got == expected, str(got))
    check("空月份走缺省", pms_ingest.normalize_month("", "2026-10") == "2026-10")

    # ---- 新品清单导入 ----
    conn, db_path = temp_conn()
    try:
        pms_ingest.ensure_schema(conn)
        conn.execute(
            "INSERT INTO pms_newpart (part_code, part_name, list_month, updated_at) "
            "VALUES ('OLD-1', '旧清单件', '2026-10', '2026-10-01 00:00:00')"
        )
        csv_path = os.path.join(work, "newpart.csv")
        with open(csv_path, "w", encoding="utf-8-sig") as handle:
            handle.write("备件编码,备件名称,清单月份\n")
            handle.write("C001,进水管,2026-11\n")
            handle.write("C002,回水管,2026-11\n")
            handle.write("C001,进水管重复,2026-11\n")
        result = pms_ingest.import_newpart(conn, csv_path, source_name="新品明细.csv")
        check("CSV 导入条数按编码去重", result["count"] == 2, str(result))
        check("CSV 导入记清单月份", result["list_month"] == "2026-11", str(result))
        rows = [dict(r) for r in conn.execute("SELECT part_code, list_month FROM pms_newpart ORDER BY part_code")]
        check("整表替换（旧清单被清掉）", [r["part_code"] for r in rows] == ["C001", "C002"], str(rows))
        status = pms_ingest.newpart_status(conn)
        check("清单状态可读", status["count"] == 2 and status["list_month"] == "2026-11", str(status))

        # 没有月份列：优先用 export_date，其次参数/当月
        pms_ingest.set_meta(conn, "export_date", "2026-09-05")
        csv2 = os.path.join(work, "newpart_no_month.csv")
        with open(csv2, "w", encoding="utf-8-sig") as handle:
            handle.write("配件编码,配件名称\n")
            handle.write("D001,新件一\n")
        result = pms_ingest.import_newpart(conn, csv2)
        check("缺月份列回退导出月", result["list_month"] == "2026-09", str(result))

        # 表头不对：报错且旧清单不动
        bad = os.path.join(work, "bad.csv")
        with open(bad, "w", encoding="utf-8-sig") as handle:
            handle.write("随便,列\n1,2\n")
        try:
            pms_ingest.import_newpart(conn, bad)
            check("表头缺失报错", False)
        except ValueError as exc:
            check("表头缺失报错", "备件编码" in str(exc), str(exc))
        check("失败不动旧清单",
              conn.execute("SELECT COUNT(*) FROM pms_newpart").fetchone()[0] == 1)

        # XLSX 导入
        xlsx_path = os.path.join(work, "newpart.xlsx")
        with open(xlsx_path, "wb") as handle:
            handle.write(
                exporting.xlsx_bytes(
                    "新品明细",
                    [["E001", "新件E", "2026-12"], ["E002", "新件F", "2026-12"]],
                    header=["备件编码", "备件名称", "清单月份"],
                )
            )
        result = pms_ingest.import_newpart(conn, xlsx_path)
        check("XLSX 导入可用", result["count"] == 2 and result["list_month"] == "2026-12", str(result))

        # 没有候选文件时 scan 不报错
        empty = os.path.join(work, "empty")
        os.makedirs(empty, exist_ok=True)
        report = pms_ingest.scan(conn, {"pms_root": "", "pms_upload_dir": empty})
        check("无候选时提示两类来源",
              report.get("skipped") and "本机上传" in report.get("reason", ""), str(report))
    finally:
        conn.close()
        try:
            os.remove(db_path)
        except OSError:
            pass

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "，".join(FAILS)))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
