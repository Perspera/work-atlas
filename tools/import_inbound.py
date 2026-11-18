# -*- coding: utf-8 -*-
"""把「收货上架跟踪」报表导入 inbound_lines（历史补数用）。

日常同步由看板扫描线程自动完成：只要报表出现在 source_dirs（开发环境是
Z:\\单据登记\\测试），扫描会按文件名/表头识别成 inbound 并入库。这个脚本用于：

  * 首次接入时把历史报表一次性补进去（可重复执行，按 line_key 幂等）；
  * 报表不在 source_dirs 里时手工指定文件导入。

用法：
    python tools/import_inbound.py --dry-run                 # 只看会导入多少行
    python tools/import_inbound.py                          # 导入 source_dirs 里的报表
    python tools/import_inbound.py "Z:\\单据登记\\测试\\【入库】收货上架跟踪-2026-11-18.xlsx"
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from backend import config_loader  # noqa: E402
from backend.collect import ingest  # noqa: E402
from backend.core import db  # noqa: E402

NAME_HINTS = ("收货上架跟踪", "收货上架")


def load_config():
    try:
        return config_loader.load()
    except Exception:
        return {}


def candidates(config):
    """source_dirs 里看起来像收货上架跟踪的报表（按文件名先过一遍，避免逐个打开大文件）。"""
    found = []
    for directory in ingest.resolve_dirs(config):
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if not any(hint in name for hint in NAME_HINTS):
                continue
            full = os.path.join(directory, name)
            if os.path.isfile(full) and full.lower().endswith((".xlsx", ".xls", ".csv")):
                found.append(full)
    return sorted(found)


def read_report(path):
    sheets = ingest.read_any(path)
    if not sheets:
        return None
    rows = max(sheets, key=lambda item: len(item[1]))[1]
    kind, header_idx, mapping, hits = ingest.detect_kind(rows)
    if kind != "inbound":
        print("  跳过（不是收货上架跟踪表：kind=%s hits=%s）" % (kind, hits))
        return None
    parsed = ingest.parse_inbound(rows, header_idx, mapping)
    return parsed


def main(argv):
    dry_run = "--dry-run" in argv
    files = [item for item in argv if not item.startswith("-")]
    if not files:
        files = candidates(load_config())
    if not files:
        print("没有找到收货上架跟踪报表：请在 config.json 的 source_dirs 里放入文件，或直接传文件路径。")
        return 1

    db.init_db()
    conn = db.connect()
    total_added = 0
    total_changed = 0
    dates = set()
    try:
        for path in files:
            print("读取：", path)
            parsed = read_report(path)
            if parsed is None:
                continue
            print("  解析 %d 行" % len(parsed))
            if dry_run:
                for row in parsed[:1]:
                    print("  样例：", {key: row[key] for key in ("recv_no", "part_code", "recv_person", "recv_date", "put_person", "put_date")})
                continue
            changes = ingest._upsert_inbound(conn, parsed, 0)
            conn.commit()
            total_added += changes["added"]
            total_changed += changes["changed"]
            dates |= changes["dates"]
            print("  新增 %d 行 / 更新 %d 行 / 涉及日期 %s" % (
                changes["added"], changes["changed"],
                ", ".join(sorted(changes["dates"])) or "—",
            ))
        if not dry_run and (total_added or total_changed):
            db.bump_version(conn)
        print("完成：新增 %d 行 / 更新 %d 行%s" % (
            total_added, total_changed, "（dry-run，未写库）" if dry_run else "",
        ))
        if dates:
            print("日期：", ", ".join(sorted(dates)))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
