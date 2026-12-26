# -*- coding: utf-8 -*-
"""DM 稳定分片取数测试（假 DataDrive；不联网、不写生产库）。

覆盖在线发现的 OFFSET 漂移问题：
* 整窗结果满 5000 行时丢弃探测结果，按日切片重取，不再跨调用 OFFSET；
* 单片仍超过单次上限时继续按时间二分；
* 发运跨片出现重复业务键时在创建批次前拒绝；
* 收货因“收货或上架”条件跨片重复时保留后读版本并去重。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.dm_sync import config, registry, runner  # noqa: E402

PASSED = 0
FAILED = 0


def check(name, cond, detail=""):
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print("OK   " + name)
    else:
        FAILED += 1
        print("FAIL " + name + ((" :: " + str(detail)) if detail else ""))


def to_raw(manifest, rows):
    mapping = registry.raw_columns_for(manifest)
    return [{mapping[column]: row[column] for column in manifest["columns"]} for row in rows]


def ship_canonical(manifest, idx, order_date):
    row = {column: "x" for column in manifest["columns"]}
    for column in manifest.get("numeric_columns", []):
        row[column] = "1"
    row.update({
        "wms单号": "W%05d" % idx,
        "wms单行号": "1",
        "状态": "已全部发运",
        "是否需要回传erp": "否",
        "订单日期": order_date,
    })
    return row


def receipt_canonical(manifest, recv_no, recv_time, put_time=None, put_qty="0"):
    row = {column: "x" for column in manifest["columns"]}
    for column in manifest.get("numeric_columns", []):
        row[column] = "1"
    row.update({
        "收货单号": recv_no,
        "批次号": "B1",
        "备件编码": "P-" + recv_no,
        "lpn": "L1",
        "收货日期": recv_time,
        "收货量": "1",
        "上架量": put_qty,
        "上架时间": put_time or "",
        "上架日期": (put_time or "")[:10],
    })
    return row


class WindowMcp:
    """按渲染 SQL 里的窗口，从给定 selector 返回原始行并按 max_rows 截断。"""

    def __init__(self, manifest, selector):
        self.manifest = manifest
        self.selector = selector
        self.calls = []

    def initialize(self):
        return None

    def query_direct(self, sql, ds_id, max_rows, timeout=None):
        windows = re.findall(r"TO_DATE\('([^']+)'", sql)
        ws, we = windows[0], windows[1]
        matched = self.selector(ws, we)
        returned = matched[:max_rows]
        self.calls.append({
            "window_start": ws, "window_end": we, "max_rows": max_rows,
            "matched": len(matched), "returned": len(returned),
            "has_offset": "OFFSET" in sql.upper(),
        })
        return to_raw(self.manifest, returned)


def load_inputs():
    ship = registry.load_query("ship_tracking")
    receipt = registry.load_query("receipt_putaway")
    warehouse = [w for w in registry.load_warehouses() if w["code"] == "WMWHSE1"][0]
    return ship, receipt, warehouse


def main():
    global PASSED, FAILED
    ship, receipt, warehouse = load_inputs()
    ship_manifest = ship["manifest"]
    receipt_manifest = receipt["manifest"]

    print("== manifest 声明 ==")
    check("ship 声明显式拒绝跨片重复键",
          ship_manifest.get("slice_dedupe") == "reject", ship_manifest.get("slice_dedupe"))
    check("receipt 声明显式允许跨片重复键后读覆盖",
          receipt_manifest.get("slice_dedupe") == "last", receipt_manifest.get("slice_dedupe"))
    ship_sql = ship["sql_template"]
    check("ship SQL 保留未完成任务并聚合为单行，同单行按最大 TASK_STATUS 取拣货进度",
          "OR NOT EXISTS" in ship_sql and "TD9.status = 9" in ship_sql
          and "td.status = 9" in ship_sql and "按最大状态聚合成一行" in ship_manifest["description"]
          and "decode(max(td.status), 0, NULL, max(pe.name) KEEP (DENSE_RANK LAST ORDER BY td.status))" in ship_sql
          and "    OD.EXTERNLINENO,\n    td.status\n" not in ship_sql,
          {"has_not_exists": "OR NOT EXISTS" in ship_sql,
           "has_td9_filter": "TD9.status = 9" in ship_sql,
           "aggregates_highest_status": "max(td.status)" in ship_sql,
           "manifest_mentions_open_status": "按最大状态聚合成一行" in ship_manifest["description"]})
    bad = dict(receipt_manifest, slice_dedupe="bad")
    try:
        registry.validate_manifest(bad)
        check("非法 slice_dedupe 被 registry 拒绝", False)
    except registry.RegistryError:
        check("非法 slice_dedupe 被 registry 拒绝", True)

    print("== 发运：整窗满 5000 时自动按日分片，OFFSET 不再使用 ==")
    ship_rows = []
    for day, count in (
        ("2026-12-20", 1800),
        ("2026-12-21", 1900),
        ("2026-12-22", 1800),
    ):
        for i in range(count):
            ship_rows.append(ship_canonical(ship_manifest, len(ship_rows),
                                            "%s 12:00:00" % day))
    ship_fake = WindowMcp(
        ship_manifest,
        lambda ws, we: [r for r in ship_rows if ws <= r["订单日期"] < we],
    )
    rows = runner.fetch_rows(
        ship, warehouse, "2026-12-20 00:00:00", "2026-12-23 00:00:00",
        client_factory=lambda timeout: ship_fake,
    )
    keys = {(r["wms单号"], r["wms单行号"]) for r in rows}
    check("跨三天 5500 行全部取回且键不重复", len(rows) == 5500 and len(keys) == 5500,
          (len(rows), len(keys)))
    check("所有 DataDrive 调用 max_rows=5000 且不含 OFFSET",
          all(c["max_rows"] == 5000 and not c["has_offset"] for c in ship_fake.calls),
          ship_fake.calls)
    check("先整窗探测一次，满页后改为 3 个日切片",
          len(ship_fake.calls) == 4
          and ship_fake.calls[0]["window_start"] == "2026-12-20 00:00:00"
          and ship_fake.calls[0]["window_end"] == "2026-12-23 00:00:00"
          and [c["window_start"][:10] for c in ship_fake.calls[1:]]
          == ["2026-12-20", "2026-12-21", "2026-12-22"],
          ship_fake.calls)

    print("== 发运：单个日片仍超上限时继续按时间二分 ==")
    one_day = []
    for i in range(5010):
        hour = i // 209
        minute = (i % 60)
        one_day.append(ship_canonical(ship_manifest, i,
                                      "2026-12-20 %02d:%02d:00" % (hour % 24, minute)))
    fake_split = WindowMcp(
        ship_manifest,
        lambda ws, we: [r for r in one_day if ws <= r["订单日期"] < we],
    )
    rows_split = runner.fetch_rows(
        ship, warehouse, "2026-12-20 00:00:00", "2026-12-21 00:00:00",
        client_factory=lambda timeout: fake_split,
    )
    check("单日 5010 行通过二分取全且无重复", len(rows_split) == 5010
          and len({r["wms单号"] for r in rows_split}) == 5010, len(rows_split))
    check("二分只使用 <=5000 的单次查询且无 OFFSET",
          all(c["max_rows"] == 5000 and not c["has_offset"] for c in fake_split.calls)
          and len(fake_split.calls) > 1,
          fake_split.calls)

    print("== 发运：跨片重复业务键在取数阶段直接拒绝 ==")
    old_size = config.DATADRIVE_PAGE_SIZE
    config.DATADRIVE_PAGE_SIZE = 3
    try:
        dup_rows = [
            ship_canonical(ship_manifest, 1, "2026-12-20 10:00:00"),
            ship_canonical(ship_manifest, 2, "2026-12-20 11:00:00"),
            ship_canonical(ship_manifest, 3, "2026-12-21 10:00:00"),
            ship_canonical(ship_manifest, 1, "2026-12-21 11:00:00"),  # 与第1行同键
        ]
        dup_fake = WindowMcp(
            ship_manifest,
            lambda ws, we: [r for r in dup_rows if ws <= r["订单日期"] < we],
        )
        try:
            runner.fetch_rows(
                ship, warehouse, "2026-12-20 00:00:00", "2026-12-22 00:00:00",
                client_factory=lambda timeout: dup_fake,
            )
            check("发运跨片重复键抛出 RunnerError", False)
        except runner.RunnerError as exc:
            check("发运跨片重复键抛出 RunnerError", "重复业务键" in str(exc), str(exc))
        check("重复拒绝发生在取数阶段，未上传云端", len(dup_fake.calls) >= 3,
              dup_fake.calls)
        allow_fake = WindowMcp(
            ship_manifest,
            lambda ws, we: [r for r in dup_rows if ws <= r["订单日期"] < we],
        )
        allowed = runner.fetch_rows(
            ship, warehouse, "2026-12-20 00:00:00", "2026-12-22 00:00:00",
            client_factory=lambda timeout: allow_fake, reject_duplicate_keys=False,
        )
        stats = runner.duplicate_stats(allowed, ship_manifest["key_fields"])
        check("dry-run 允许返回重复统计且统计为 1 组",
              len(allowed) == 4 and stats["duplicate_key_groups"] == 1, stats)

        print("== 收货：跨片重复按业务键保留后读版本 ==")
        early = receipt_canonical(receipt_manifest, "R1", "2026-12-20 01:00:00")
        late = receipt_canonical(receipt_manifest, "R1", "2026-12-20 01:00:00",
                                 "2026-12-21 10:00:00", "5")
        receipt_rows = [
            receipt_canonical(receipt_manifest, "R2", "2026-12-20 02:00:00"),
            receipt_canonical(receipt_manifest, "R3", "2026-12-21 09:00:00"),
        ]

        def receipt_select(ws, we):
            # 第1天片：R1 尚未上架；第2天片：R1 已有上架结果；整窗探测返回3行触发切片。
            if ws.startswith("2026-12-20") and we.startswith("2026-12-21"):
                return [early] + receipt_rows[:1]
            if ws.startswith("2026-12-21"):
                return [late] + receipt_rows[1:]
            if ws.startswith("2026-12-20") and we.startswith("2026-12-22"):
                return [late] + receipt_rows
            return []

        rec_fake = WindowMcp(receipt_manifest, receipt_select)
        merged = runner.fetch_rows(
            receipt, warehouse, "2026-12-20 00:00:00", "2026-12-22 00:00:00",
            client_factory=lambda timeout: rec_fake,
        )
        by_key = {(r["收货单号"], r["批次号"], r["备件编码"], r["lpn"], r["收货日期"]): r
                  for r in merged}
        r1 = by_key[("R1", "B1", "P-R1", "L1", "2026-12-20 01:00:00")]
        check("收货去重后剩 3 个业务键", len(merged) == 3 and len(by_key) == 3,
              (len(merged), len(by_key)))
        check("R1 保留后读上架版本（上架量=5、上架时间非空）",
              r1["上架量"] == "5" and r1["上架时间"] == "2026-12-21 10:00:00", r1)
        check("收货切片同样只用单次 <=3 的查询触发分片（无 OFFSET）",
              len(rec_fake.calls) == 3
              and all(c["max_rows"] == 3 and not c["has_offset"] for c in rec_fake.calls),
              rec_fake.calls)
    finally:
        config.DATADRIVE_PAGE_SIZE = old_size

    print("\n结果：PASSED=%d FAILED=%d" % (PASSED, FAILED))
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    main()
