# -*- coding: utf-8 -*-
"""冷归档命令行：export / ack / list / verify / restore / cleanup / policy。

示例：
    python -m tools.cold_archive export --db /opt/work-atlas/shared/data/dashboard.db \
        --warehouse WMWHSE1 --table ship_lines --month 2026-12 \
        --out-dir /opt/work-atlas/shared/data/cold_archive --by lead
    python -m tools.cold_archive.ack --db ... --archive-id cold_WMWHSE1_ship_2026-12-ab12cd \
        --copied-to "外接盘/2026-12"
    python -m tools.cold_archive list --db ...
    python -m tools.cold_archive verify --db ... --archive-id ... --deep
    python -m tools.cold_archive restore --db ... --archive-id ... --out D:/tmp/restore.db

说明：restore 只写独立的临时库文件，不写生产库；cleanup 默认只做只读检查（dry-run），
真删必须 --apply 且该仓策略 enabled=1，并同时满足结算 finalized、盘外已确认、归档逐日对平。
"""
import argparse
import json
import sys

from .core import (
    ALLOWED_TABLES,
    ColdArchiveError,
    ack_archive,
    export_month,
    list_archives,
    restore_month,
    verify_archive,
)
from .cleanup import _connect, cleanup_days, get_policy, set_policy


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def _add_db(p):
    p.add_argument("--db", required=True, help="dashboard.db 路径（生产只读导出；仅写归档账本表）")


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m tools.cold_archive")
    # 生产 Python 3.6 兼容：add_subparsers 没有 required 关键字（3.7+ 才有），改为解析后判空。
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("export", help="导出 (仓, 表, 自然月) 的原始行 → jsonl.gz + manifest + 账本")
    _add_db(p)
    p.add_argument("--warehouse", required=True, help="仓代码，如 WMWHSE1")
    p.add_argument("--table", required=True, choices=ALLOWED_TABLES)
    p.add_argument("--month", required=True, help="YYYY-MM")
    p.add_argument("--out-dir", default=None,
                   help="输出目录（默认：数据库同目录下 cold_archive/；生产请显式用 shared/data/cold_archive）")
    p.add_argument("--by", default="", help="操作人（写 created_by）")
    p.add_argument("--now", default=None, help="覆盖生成时间（测试/补录，YYYY-MM-DD HH:MM:SS）")

    p = sub.add_parser("ack", help="登记人工已拷到盘外（offsite_ack_at/by/copied_to，幂等）")
    _add_db(p)
    p.add_argument("--archive-id", required=True)
    p.add_argument("--copied-to", required=True, help="盘外位置说明，如 外接盘/路径 或 另一台电脑名")
    p.add_argument("--by", default="", help="确认人（默认当前系统用户名）")
    p.add_argument("--now", default=None)

    p = sub.add_parser("list", help="列归档账本")
    _add_db(p)
    p.add_argument("--warehouse", default=None)
    p.add_argument("--table", default=None, choices=ALLOWED_TABLES)

    p = sub.add_parser("verify", help="校验归档文件存在性/字节/sha256；--deep 再核对头与行数")
    _add_db(p)
    p.add_argument("--archive-id", required=True)
    p.add_argument("--deep", action="store_true")

    p = sub.add_parser("restore", help="把归档导入一个新的临时 SQLite 文件（审计/争议/重算，不写生产库）")
    _add_db(p)
    p.add_argument("--archive-id", required=True)
    p.add_argument("--out", required=True, help="临时库文件路径（必须不存在）")
    p.add_argument("--table", default=None, help="恢复表名（默认 restore_<ship|inbound>_<YYYY_MM>）")

    p = sub.add_parser("cleanup", help="按仓保留策略清理已归档且结算 finalized 的 DM 历史行（默认只检查）")
    _add_db(p)
    p.add_argument("--warehouse", default=None, help="仓代码；--apply 时必填")
    p.add_argument("--table", default=None, choices=ALLOWED_TABLES)
    p.add_argument("--today", default=None, help="覆盖“今天”(YYYY-MM-DD)，测试/演练用")
    p.add_argument("--apply", action="store_true", help="真正删除；不带时为只读检查（dry-run）")
    p.add_argument("--by", default="", help="操作人（写 audit_log）")
    p.add_argument("--batch-rows", type=int, default=2000, help="单批删除行数（默认 2000）")

    p = sub.add_parser("policy", help="查看/设置某仓冷归档清理策略（默认关闭）")
    _add_db(p)
    p.add_argument("--warehouse", required=True)
    p.add_argument("--enable", action="store_true", help="启用该仓清理")
    p.add_argument("--disable", action="store_true", help="停用该仓清理")
    p.add_argument("--set", dest="sets", action="append", metavar="KEY=N",
                   help="调整阈值：replay_floor_ship/replay_floor_inbound/terminal_tail_ship/"
                        "terminal_tail_inbound/min_settled_age_ship/min_settled_age_inbound/require_final")
    p.add_argument("--by", default="")
    p.add_argument("--now", default=None)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 2
    try:
        if args.cmd == "export":
            manifest = export_month(args.db, args.warehouse, args.table, args.month,
                                    out_dir=args.out_dir, created_by=args.by, now=args.now)
            _print(manifest)
            return 0
        if args.cmd == "ack":
            _print(ack_archive(args.db, args.archive_id, args.copied_to, ack_by=args.by, now=args.now))
            return 0
        if args.cmd == "list":
            _print(list_archives(args.db, warehouse_code=args.warehouse, table_name=args.table))
            return 0
        if args.cmd == "verify":
            res = verify_archive(args.db, args.archive_id, deep=args.deep)
            _print(res)
            return 0 if res.get("ok") else 1
        if args.cmd == "restore":
            _print(restore_month(args.db, args.archive_id, args.out, table_name=args.table))
            return 0
        if args.cmd == "cleanup":
            _print(cleanup_days(args.db, warehouse_code=args.warehouse, table=args.table,
                                today=args.today, apply=args.apply, by=args.by,
                                batch_rows=args.batch_rows))
            return 0
        if args.cmd == "policy":
            if args.enable and args.disable:
                raise ColdArchiveError("--enable 与 --disable 只能选一个")
            enabled = True if args.enable else (False if args.disable else None)
            updates = {}
            for kv in (args.sets or []):
                key, sep, val = kv.partition("=")
                if not sep:
                    raise ColdArchiveError("--set 需为 KEY=N：%s" % kv)
                try:
                    updates[key] = int(val)
                except Exception:
                    raise ColdArchiveError("--set 的 %s 必须是非负整数" % key)
            if enabled is not None or updates:
                _print(set_policy(args.db, args.warehouse, enabled=enabled, updates=updates,
                                  by=args.by, now=args.now))
            else:
                conn = _connect(args.db, readonly=True)
                try:
                    _print(get_policy(conn, args.warehouse))
                finally:
                    conn.close()
            return 0
    except ColdArchiveError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
