# -*- coding: utf-8 -*-
"""M4 取数工具（tools/m4_fetch.py）的离线测试（不连接 DataDrive）。"""
import gzip
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools import m4_fetch as fetch  # noqa: E402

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


def main():
    tmp = tempfile.mkdtemp(prefix="m4_fetch_test_")
    try:
        manifests = {
            "ship_tracking": {"manifest": {"code": "ship_tracking", "max_window_days": 10}},
            "receipt_putaway": {"manifest": {"code": "receipt_putaway", "max_window_days": 10}},
        }
        days = fetch.validate_window("2026-12-16 00:00:00", "2026-12-26 00:00:00", manifests)
        check("10-day window accepted", abs(days - 10.0) < 1e-9, days)
        bad = False
        try:
            fetch.validate_window("2026-12-16 00:00:00", "2026-12-26 00:00:01", manifests)
        except SystemExit:
            bad = True
        check("window over 10 days rejected", bad)
        bad = False
        try:
            fetch.validate_window("2026-12-26 00:00:00", "2026-12-26 00:00:00", manifests)
        except SystemExit:
            bad = True
        check("empty window rejected", bad)
        bad = False
        try:
            fetch.validate_window("2026/12/16", "2026-12-26 00:00:00", manifests)
        except SystemExit:
            bad = True
        check("bad time format rejected", bad)

        out = os.path.join(tmp, "rows.json.gz")
        calls = []

        def fake_fetch(query, wh, ws, we):
            calls.append((query["manifest"]["code"], wh["code"], ws, we))
            return [{"wms单号": "A", "行": 1}]

        meta = fetch.fetch_all(
            "2026-12-16 00:00:00", "2026-12-26 00:00:00",
            "WMWHSE1", 2, out, fetch_fn=fake_fetch,
        )
        check("fetch_all runs both queries", len(calls) == 2 and {c[0] for c in calls} == {"ship_tracking", "receipt_putaway"}, calls)
        check("fetch_all passes warehouse/window", all(c[1] == "WMWHSE1" and c[2] == "2026-12-16 00:00:00" and c[3] == "2026-12-26 00:00:00" for c in calls), calls)
        check("fetch_all reports ok rows", all(q["ok"] and q["rows"] == 1 for q in meta["queries"].values()), meta["queries"])
        with gzip.open(out, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
        check("rows file payload complete", payload["warehouse"]["code"] == "WMWHSE1" and payload["window_start"] == "2026-12-16 00:00:00" and len(payload["queries"]["ship_tracking"]["rows"]) == 1, list(payload.keys()))
        check("no temp file left", not os.path.exists(out + ".tmp"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
