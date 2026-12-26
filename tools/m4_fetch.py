#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M4 广州窗口取数：调用 DataDrive 两套正式口径，产出 preflight 可用的行文件。

示例：
  python tools/m4_fetch.py --window-start "2026-12-16 00:00:00" \
      --window-end "2026-12-26 00:00:00" \
      --out D:\\projects\\.tmp\\m4_rows_window.json.gz

只读取 DataDrive、只写本地 --out 文件（先写 .tmp 再原子替换）；不改数据库、不改线上。
Token 由 `tools.dm_sync.mcp_client` 按既定顺序加载（环境变量或本地 credentials），不打印。
"""
import argparse
import gzip
import json
import os
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.dm_sync import registry, runner  # noqa: E402

FMT = "%Y-%m-%d %H:%M:%S"
QUERY_ORDER = ["ship_tracking", "receipt_putaway"]


def validate_window(window_start, window_end, manifests=None):
    try:
        ws = datetime.strptime(window_start, FMT)
        we = datetime.strptime(window_end, FMT)
    except (TypeError, ValueError):
        raise SystemExit("窗口时间格式必须是 YYYY-MM-DD HH:MM:SS")
    if we <= ws:
        raise SystemExit("窗口结束时间必须晚于开始时间")
    manifests = manifests or {q["manifest"]["code"]: q["manifest"] for q in registry.discover_queries()}
    for code in QUERY_ORDER:
        max_days = int((manifests.get(code) or {}).get("max_window_days") or 10)
        if we - ws > timedelta(days=max_days):
            raise SystemExit("%s 窗口不能超过 %d 天（当前 %.2f 天）" % (code, max_days, (we - ws).total_seconds() / 86400.0))
    return (we - ws).total_seconds() / 86400.0


def fetch_all(window_start, window_end, warehouse="WMWHSE1", workers=2, out_path=None, fetch_fn=None):
    manifests = {q["manifest"]["code"]: q for q in registry.discover_queries()}
    missing = [c for c in QUERY_ORDER if c not in manifests]
    if missing:
        raise SystemExit("缺少查询定义：%s" % ",".join(missing))
    validate_window(window_start, window_end, {c: manifests[c]["manifest"] for c in QUERY_ORDER})
    warehouses = registry.load_warehouses()
    whs = [w for w in warehouses if w.get("code") == warehouse]
    if not whs:
        raise SystemExit("未知仓库：%s" % warehouse)
    wh = whs[0]
    fetch = fetch_fn or runner.fetch_rows
    results = {}
    started = time.time()

    def one(code):
        t0 = time.time()
        try:
            rows = fetch(manifests[code], wh, window_start, window_end)
            return code, {
                "ok": True, "rows": rows,
                "duration_ms": int((time.time() - t0) * 1000),
            }
        except Exception as exc:  # noqa: BLE001 - 保留诊断，顶层以 exit 2 失败
            return code, {
                "ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                "traceback": traceback.format_exc()[-3000:],
                "duration_ms": int((time.time() - t0) * 1000),
            }

    workers = max(1, min(int(workers), len(QUERY_ORDER)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for code, res in pool.map(one, QUERY_ORDER):
            results[code] = res
            print(code, "ok" if res.get("ok") else "FAILED",
                  "rows=" + str(len(res.get("rows", []))), "ms=" + str(res.get("duration_ms")),
                  flush=True)
    payload = {
        "warehouse": wh,
        "window_start": window_start,
        "window_end": window_end,
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "duration_ms": int((time.time() - started) * 1000),
        "queries": results,
    }
    if out_path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, out)
        print("saved", str(out), "size", out.stat().st_size, "total_ms", payload["duration_ms"], flush=True)
    meta = {
        "warehouse": wh.get("code"),
        "window_start": window_start,
        "window_end": window_end,
        "fetched_at": payload["fetched_at"],
        "duration_ms": payload["duration_ms"],
        "out": str(out_path) if out_path else None,
        "queries": {c: {k: v for k, v in results[c].items() if k != "rows"} for c in QUERY_ORDER},
    }
    meta["queries"] = {c: dict(meta["queries"][c], rows=len(results[c].get("rows", []))) for c in QUERY_ORDER}
    return meta


def main(argv=None):
    parser = argparse.ArgumentParser(description="M4 广州窗口 DataDrive 正式取数")
    parser.add_argument("--warehouse", default="WMWHSE1")
    parser.add_argument("--window-start", required=True)
    parser.add_argument("--window-end", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    meta = fetch_all(args.window_start, args.window_end, args.warehouse, args.workers, args.out)
    print(json.dumps(meta, ensure_ascii=False, indent=2), flush=True)
    return 0 if all(q.get("ok") for q in meta["queries"].values()) else 2


if __name__ == "__main__":
    sys.exit(main())
