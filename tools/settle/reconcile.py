# -*- coding: utf-8 -*-
"""并行对账只读 CLI：旧口径现算 vs 日结事实（不写库、不改状态）。

用法（生产用系统自带 python3 3.6.8 即可）：
  python3 -m tools.settle.reconcile --date 2026-12-29
  python3 -m tools.settle.reconcile --from 2026-12-23 --to 2026-12-29 --warehouse WMWHSE1
  python3 -m tools.settle.reconcile                       # 对全部 settled/finalized 仓日
  python3 -m tools.settle.reconcile --date 2026-12-29 --json /tmp/reconcile.json --csv /tmp/reconcile.csv

说明：
- 以只读 URI 打开 SQLite（mode=ro，内核层拒绝主库写入）；现算 kpi 仅创建 TEMP 作用域视图，不改主库；
- 输出差异清单（旧值/新值/差值）；结算后源表新增或更正产生 diff 属正常现象，由业务判断是否重开重算；
- 退出码：0 对账完成（无论有无 diff）；2 仅在 --fail-on-diff 且存在 diff/缺事实时。
"""
import argparse
import datetime
import io
import json
import os
import sqlite3
import sys
import urllib.parse

from backend.core import db as core_db
from backend.settlement import reconcile as rec


def _ro_connect(path):
    abs_path = os.path.abspath(path)
    if not os.path.isfile(abs_path):
        raise SystemExit("database not found: %s" % abs_path)
    uri = "file:%s?mode=ro" % urllib.parse.quote(abs_path.replace("\\", "/"))
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    # 注意：不设 PRAGMA query_only —— 现算 kpi 需要在 TEMP 中建作用域视图（temp 库不落主库）；
    # 主库写入由 URI mode=ro 在内核层拒绝。
    return conn


def _dates(args):
    if args.date:
        return [rec._valid_date(args.date)]
    if args.date_from or args.date_to:
        d0 = datetime.datetime.strptime(args.date_from or args.date_to, "%Y-%m-%d").date()
        d1 = datetime.datetime.strptime(args.date_to or args.date_from, "%Y-%m-%d").date()
        out = []
        while d0 <= d1:
            out.append(d0.isoformat())
            d0 += datetime.timedelta(days=1)
        return out
    return [None]


def _out(obj):
    print(rec.dumps(obj))


def main(argv=None):
    parser = argparse.ArgumentParser(description="16 仓并行对账（只读，旧现算 vs 日结事实）")
    parser.add_argument("--db", default=core_db.DB_PATH, help="SQLite 路径（默认按当前环境解析）")
    parser.add_argument("--date", help="单个业务日 YYYY-MM-DD")
    parser.add_argument("--from", dest="date_from", help="起始业务日 YYYY-MM-DD")
    parser.add_argument("--to", dest="date_to", help="结束业务日 YYYY-MM-DD")
    parser.add_argument("--warehouse", action="append", help="仓编码，可重复；缺省=全部")
    parser.add_argument("--limit", type=int, default=2000, help="最多对账仓日数（默认 2000）")
    parser.add_argument("--all-states", action="store_true", help="无日期时也纳入非 settled 状态（默认仅 settled/finalized）")
    parser.add_argument("--json", dest="json_path", help="把完整结果写入 JSON 文件")
    parser.add_argument("--csv", dest="csv_path", help="把差异清单写入 CSV 文件")
    parser.add_argument("--fail-on-diff", action="store_true", help="有 diff/缺事实时退出码 2")
    parser.add_argument("--detail", action="store_true", help="stdout 打印全部仓日（默认只打印汇总与差异仓日）")
    args = parser.parse_args(argv)

    conn = _ro_connect(args.db)
    try:
        dates = _dates(args)
        merged = {"summary": {"pairs": 0, "match": 0, "diff": 0, "missing_fact": 0}, "rows": []}
        for d in dates:
            res = rec.reconcile(conn, warehouses=args.warehouse, biz_date=d,
                                states_only=not args.all_states, limit=args.limit)
            for k in merged["summary"]:
                merged["summary"][k] += res["summary"].get(k, 0)
            merged["rows"].extend(res["rows"])
    finally:
        conn.close()

    if args.json_path:
        with io.open(args.json_path, "w", encoding="utf-8") as fh:
            fh.write(rec.dumps(merged))
    if args.csv_path:
        text = rec.to_csv_text(merged)
        with io.open(args.csv_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)

    if args.detail:
        _out(merged)
    else:
        brief = []
        for r in merged["rows"]:
            if r["status"] == "match" and not args.detail:
                continue
            brief.append({
                "warehouse_code": r["warehouse_code"],
                "biz_date": r["biz_date"],
                "status": r["status"],
                "settle_status": r.get("settle_status"),
                "revision": r.get("revision"),
                "sections": dict((k, {"status": v.get("status"), "diffs": v.get("diffs")})
                                 for k, v in (r.get("sections") or {}).items()),
            })
        _out({"summary": merged["summary"], "diff_rows": brief,
              "json": args.json_path, "csv": args.csv_path, "db": os.path.abspath(args.db)})

    if args.fail_on_diff and (merged["summary"]["diff"] or merged["summary"]["missing_fact"]):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
