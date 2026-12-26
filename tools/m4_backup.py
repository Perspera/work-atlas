#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M4 窗口用 SQLite 在线快照工具（只读读取源库、独立备份文件、校验 SHA256）。

部署脚本 `deploy/deploy.ps1` 不会备份正式库；线上窗口在发布前、切换前各做一次快照。
本工具可在云端 Python 3.11 直接运行，不依赖项目其它模块：

  python3.11 tools/m4_backup.py snapshot \
      --source /opt/work-atlas/shared/data/dashboard.db \
      --out /opt/work-atlas/backups/m4_pre_deploy_20261226_1905.db
  python3.11 tools/m4_backup.py verify \
      --file /opt/work-atlas/backups/m4_pre_deploy_20261226_1905.db \
      --sha256 <sha256>

`snapshot` 用 sqlite3 online backup API，只读打开源库（不会修改业务库），完成后对备份做
PRAGMA quick_check、计算 SHA256、写 `.sha256` 和 `.meta.json` 旁路文件。
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _write_text(path, text):
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _write_json(path, payload):
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def snapshot(source, out, note=""):
    src_path = Path(source).resolve()
    out_path = Path(out).resolve()
    if not src_path.is_file():
        raise SystemExit("源库不存在：%s" % src_path)
    if out_path.exists():
        raise SystemExit("备份目标已存在，拒绝覆盖：%s" % out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    started = _now()
    t0 = time.perf_counter()
    src = sqlite3.connect(src_path.as_uri() + "?mode=ro", uri=True, timeout=60)
    try:
        src.execute("PRAGMA busy_timeout=60000")
        dst = sqlite3.connect(str(out_path))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.commit()
            qc_row = dst.execute("PRAGMA quick_check").fetchone()
            quick_check = str(qc_row[0]) if qc_row else "no-result"
        finally:
            dst.close()
    finally:
        src.close()
    sha = _sha256_file(out_path)
    result = {
        "kind": "sqlite_online_backup",
        "started_at": started,
        "finished_at": _now(),
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "source": str(src_path),
        "backup_path": str(out_path),
        "bytes": out_path.stat().st_size,
        "sha256": sha,
        "quick_check": quick_check,
        "note": note,
    }
    _write_text(Path(str(out_path) + ".sha256"), sha + "  " + out_path.name + "\n")
    _write_json(Path(str(out_path) + ".meta.json"), result)
    return result


def verify(path, expected_sha=None):
    p = Path(path).resolve()
    if not p.is_file():
        raise SystemExit("备份不存在：%s" % p)
    sha = _sha256_file(p)
    conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        qc_row = conn.execute("PRAGMA quick_check").fetchone()
        quick_check = str(qc_row[0]) if qc_row else "no-result"
    finally:
        conn.close()
    ok = quick_check == "ok" and (not expected_sha or expected_sha.lower() == sha.lower())
    return {
        "checked_at": _now(), "file": str(p), "bytes": p.stat().st_size,
        "sha256": sha, "expected_sha256": expected_sha, "quick_check": quick_check,
        "ok": bool(ok),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="M4 窗口 SQLite 快照与校验")
    # Python 3.6's argparse does not support required=True on subparsers.
    sub = parser.add_subparsers(dest="command")
    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("--source", required=True)
    p_snap.add_argument("--out", required=True)
    p_snap.add_argument("--note", default="")
    p_verify = sub.add_parser("verify")
    p_verify.add_argument("--file", required=True)
    p_verify.add_argument("--sha256", default=None)
    args = parser.parse_args(argv)
    if not args.command:
        parser.error("a command is required (snapshot or verify)")
    if args.command == "snapshot":
        result = snapshot(args.source, args.out, args.note)
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        return 0 if result["quick_check"] == "ok" else 2
    result = verify(args.file, args.sha256)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
