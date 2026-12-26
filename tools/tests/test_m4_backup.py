# -*- coding: utf-8 -*-
"""M4 窗口备份工具（tools/m4_backup.py）的离线测试。"""
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools import m4_backup as backup  # noqa: E402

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
    tmp = tempfile.mkdtemp(prefix="m4_backup_test_")
    try:
        src = os.path.join(tmp, "src.db")
        out = os.path.join(tmp, "backup.db")
        conn = sqlite3.connect(src)
        conn.execute("CREATE TABLE t(x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()
        result = backup.snapshot(src, out, "unit test")
        check("snapshot ok", result["quick_check"] == "ok" and os.path.isfile(out), result)
        check("snapshot sha256 64 hex", len(result["sha256"]) == 64, result["sha256"])
        check("sidecar sha256 exists", os.path.isfile(out + ".sha256"))
        check("sidecar meta exists", os.path.isfile(out + ".meta.json"))
        bconn = sqlite3.connect(out)
        val = bconn.execute("SELECT x FROM t").fetchone()[0]
        bconn.close()
        check("backup contains data", val == 1, val)
        v_ok = backup.verify(out, result["sha256"])
        check("verify accepts right sha", v_ok["ok"] is True, v_ok)
        v_bad = backup.verify(out, "0" * 64)
        check("verify rejects wrong sha", v_bad["ok"] is False, v_bad)
        refused = False
        try:
            backup.snapshot(src, out)
        except SystemExit:
            refused = True
        check("snapshot refuses overwrite", refused)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASSED=%d FAILED=%d" % (PASSED, FAILED))
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
