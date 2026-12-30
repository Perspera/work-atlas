# -*- coding: utf-8 -*-
"""人工把归档文件拷到盘外后登记确认。

用法（两种等价写法）：
    python -m tools.cold_archive.ack --db <dashboard.db> --archive-id <id> --copied-to "外接盘/路径" [--by 操作人]
    python -m tools.cold_archive ack --db <dashboard.db> --archive-id <id> --copied-to "外接盘/路径"

只登记 offsite_ack_at / offsite_ack_by / offsite_copied_to；不上传、不验证远端副本、不删除任何文件。
没有 offsite_ack_at 的归档，后续 cleanup 一律跳过。
"""
import argparse
import json
import sys

from .core import ColdArchiveError, ack_archive


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tools.cold_archive.ack",
                                     description="登记冷归档已由人工拷到盘外")
    parser.add_argument("--db", required=True)
    parser.add_argument("--archive-id", required=True)
    parser.add_argument("--copied-to", required=True, help="盘外位置说明，如 外接盘/路径 或 另一台电脑名")
    parser.add_argument("--by", default="", help="确认人（默认当前系统用户名）")
    parser.add_argument("--now", default=None)
    args = parser.parse_args(argv)
    try:
        out = ack_archive(args.db, args.archive_id, args.copied_to, ack_by=args.by, now=args.now)
    except ColdArchiveError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
