# -*- coding: utf-8 -*-
"""DM 同步机器人命令行入口。

在仓库根目录运行：python -m tools.dm_sync <list|validate|dry-run|run|status> ...
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "tools.dm_sync"

from . import __version__, config, registry, runner  # noqa: E402
from .cloud_client import CloudClient  # noqa: E402
from .logging_util import setup_logging  # noqa: E402
from .registry import RegistryError, discover_queries, load_warehouses  # noqa: E402


def _add_common(parser):
    parser.add_argument("--verbose", action="store_true", help="输出 DEBUG 级日志")
    parser.add_argument("--log-file", default=None, help="日志文件（默认 tools/dm_sync/logs/dm_sync.log）")


def _add_window_args(parser):
    parser.add_argument("--start", default=None,
                        help="窗口开始（含），YYYY-MM-DD HH:MM:SS；默认 end - 该仓库/查询的 default_window_days"
                             "（WMWHSE1 万友尊达广州：发运/收货 10 天；其他 15 仓：发运 2 天、收货 5 天）")
    parser.add_argument("--end", default=None, help="窗口结束（不含），YYYY-MM-DD HH:MM:SS；默认当前秒级时间")
    parser.add_argument("--query", action="append", default=None, help="只跑指定 query code，可重复")
    parser.add_argument("--warehouse", action="append", default=None, help="只跑指定仓库 code，可重复")
    parser.add_argument("--chunk-size", type=int, default=config.DEFAULT_CHUNK_SIZE,
                        help="每片行数 1-%d（默认 %d）" % (config.MAX_CHUNK_ROWS, config.DEFAULT_CHUNK_SIZE))
    parser.add_argument("--workers", type=int, default=config.DEFAULT_WORKERS,
                        help="任务并发数 1-%d（默认 %d；2 并发只读实测 16 仓约 3.5 分钟，需评估 DM 负载）"
                             % (config.MAX_WORKERS, config.DEFAULT_WORKERS))


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m tools.dm_sync",
        description="work-atlas DM 同步机器人（M1：只写 dm_* 台账，不切旧页面/旧表）",
    )
    parser.add_argument("--version", action="version", version="dm_sync " + __version__)
    sub = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    p_list = sub.add_parser("list", help="列出注册查询与仓库映射（离线，不联网）")
    _add_common(p_list)

    p_validate = sub.add_parser("validate", help="离线校验注册查询/仓库映射（不联网；键唯一性由 dry-run 实查）")
    p_validate.add_argument("codes", nargs="*", metavar="code", help="只校验指定查询 code；省略则校验全部")
    _add_common(p_validate)

    p_dry = sub.add_parser("dry-run", help="从 DataDrive 取数并规范化、统计键重复；不上传云端、不写任何表")
    _add_window_args(p_dry)
    _add_common(p_dry)

    p_run = sub.add_parser("run", help="取数并提交 dm_* 批次；加 --apply 才落到统一账本")
    _add_window_args(p_run)
    p_run.add_argument("--run-id-salt", default="",
                       help="仅当同 run_id 旧批次失败需要另起批次时使用；同盐同数据 run_id 稳定幂等")
    p_run.add_argument("--apply", action="store_true",
                       help="提交成功后立即增量落账（只允许已线上切换的仓库；默认仅写 dm_* 批次台账）")
    _add_common(p_run)

    p_status = sub.add_parser("status", help="通过云端管理只读接口查看批次与状态")
    p_status.add_argument("--status", dest="batch_status", choices=("staging", "committed", "failed"), default=None)
    p_status.add_argument("--limit", type=int, default=20)
    _add_common(p_status)
    return parser


def _cmd_list():
    queries = discover_queries()
    warehouses = load_warehouses()
    payload = {
        "queries": [
            {
                "code": q["manifest"]["code"],
                "name": q["manifest"].get("name", ""),
                "mode": q["manifest"]["mode"],
                "target_table": q["manifest"].get("target_table"),
                "window_days": q["manifest"]["window_days"],
                "columns": len(q["manifest"]["columns"]),
                "key_fields": q["manifest"]["key_fields"],
                "sql_path": q["sql_path"],
            }
            for q in queries
        ],
        "warehouses": warehouses,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_validate(args):
    """离线结构校验：注册表、manifest、只读 SQL、占位符与 16 仓逐一渲染。

    不连接 DataDrive、云端或数据库。键/字段的实际唯一性属数据相关检查，
    由 ``dry-run`` 输出 duplicate_stats 再确认。
    """
    queries = discover_queries()
    warehouses = load_warehouses()
    wanted = list(args.codes or [])
    known = {q["manifest"]["code"] for q in queries}
    unknown = [code for code in wanted if code not in known]
    if unknown:
        raise RegistryError("未知查询 code：%s" % ", ".join(unknown))
    selected = [q for q in queries if not wanted or q["manifest"]["code"] in wanted]
    # 仓库默认窗口策略必须与已注册查询及其 max_window_days 对得上；不匹配时提前报错，
    # 避免拼错查询 code 退回 manifest.window_days=10 或运行期才失败。
    known_manifests = {q["manifest"]["code"]: q["manifest"] for q in queries}
    for warehouse in warehouses:
        for code, days in (warehouse.get("default_window_days") or {}).items():
            if code not in known_manifests:
                raise RegistryError(
                    "仓库 %s 的 default_window_days 含未知查询 code：%s"
                    % (warehouse["code"], code)
                )
            max_days = known_manifests[code]["max_window_days"]
            if days > max_days:
                raise RegistryError(
                    "仓库 %s 的 default_window_days[%s]=%d 超过 max_window_days=%d"
                    % (warehouse["code"], code, days, max_days)
                )
    results = []
    for query in selected:
        manifest = query["manifest"]
        for warehouse in warehouses:
            # 固定示例窗口仅用于验证占位符绑定与渲染后 SQL；不会联网。
            registry.render_sql(manifest, query["sql_template"], warehouse,
                                "2026-12-24 00:00:00", "2026-12-25 00:00:00")
        results.append({
            "code": manifest["code"],
            "columns": len(manifest["columns"]),
            "key_fields": manifest["key_fields"],
            "rendered_warehouses": len(warehouses),
            "sql_path": query["sql_path"],
        })
    payload = {
        "ok": True,
        "mode": "offline-structural",
        "queries": results,
        "warehouses": len(warehouses),
        "note": "已验证 manifest/只读 SQL/占位符与 16 仓渲染；数据级键唯一性需在 DataDrive 可用时用 dry-run 验证。",
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_sync(args):
    setup_logging(args.log_file, args.verbose)
    try:
        result = runner.run_sync(
            query_codes=args.query or None,
            warehouse_codes=args.warehouse or None,
            window_start=args.start,
            window_end=args.end,
            chunk_size=args.chunk_size,
            workers=args.workers,
            dry_run=(args.command == "dry-run"),
            run_id_salt=getattr(args, "run_id_salt", ""),
            apply=bool(getattr(args, "apply", False)),
        )
    except (runner.RunnerError, RegistryError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print("运行前检查/初始化失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2
    print(runner.format_result(result))
    return 0 if result["summary"]["failed"] == 0 else 1


def _cmd_status(args):
    try:
        cloud = CloudClient()
        batches = cloud.list_batches(status=args.batch_status, limit=args.limit)
        states = cloud.list_state()
    except Exception as exc:  # noqa: BLE001
        print("状态查询失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2
    payload = {
        "batches": batches.get("batches", batches) if isinstance(batches, dict) else batches,
        "states": states.get("states", states) if isinstance(states, dict) else states,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "list":
        try:
            return _cmd_list()
        except RegistryError as exc:
            print("错误：%s" % exc, file=sys.stderr)
            return 2
    if args.command == "validate":
        try:
            return _cmd_validate(args)
        except RegistryError as exc:
            print("错误：%s" % exc, file=sys.stderr)
            return 2
    if args.command in ("dry-run", "run"):
        return _cmd_sync(args)
    if args.command == "status":
        return _cmd_status(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
