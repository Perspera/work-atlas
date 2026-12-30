# -*- coding: utf-8 -*-
"""结算运维 CLI（施工版 §6.2）。

用法（生产用系统自带 python3 3.6.8 即可）：
  python3 -m tools.settle.run --date 2026-12-28 --warehouse WMWHSE1 --trigger manual --operator ops
  python3 -m tools.settle.run --date 2026-12-28 --warehouse WMWHSE1 --finalize
    # finalize 会实时校验 R6 跨仓可加总与本仓现算对账；只认证三张 fact 的 scope，不等于可删原始行
  python3 -m tools.settle.run --nightly-once            # 手动触发一轮夜间批处理（仍受时间窗限制）
  python3 -m tools.settle.run --status --warehouse WMWHSE1 --days 7
  python3 -m tools.settle.run --reopen --date ... --warehouse ... --reason "补录后重开" --operator 管理员账号
  python3 -m tools.settle.run --audit-finalized         # 只读复核已 finalized 仓日是否仍满足当前门禁
  python3 -m tools.settle.run --reopen-unstable-finalized --reason "稳定窗复核" --operator 管理员账号
退出码：0 全部成功/无未决；1 有失败或被 finalize 门拒绝。
"""
import argparse
import datetime
import json
import sys

from backend.core import db
from backend.settlement import engine, ledger, nightly, stability


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def _status(conn, args):
    out = {}
    wh = args.warehouse[0] if args.warehouse else None
    if wh and args.date:
        out["state"] = ledger.get_settle_state(conn, wh, args.date)
        out["runs"] = []
        rows = conn.execute(
            "SELECT run_id, status, revision, trigger, started_at, finished_at, source_counts, checks "
            "FROM settle_run WHERE warehouse_code=? AND biz_date=? ORDER BY revision DESC",
            (wh, args.date),
        ).fetchall()
        for r in rows:
            d = dict(r)
            for key in ("source_counts", "checks"):
                try:
                    d[key] = json.loads(d[key]) if d[key] else None
                except (TypeError, ValueError):
                    pass
            out["runs"].append(d)
    else:
        out["states"] = ledger.list_settle_states(conn, warehouse_code=wh,
                                                  biz_date=args.date or None, limit=500)
    _print(out)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="16 仓结算运维 CLI（scope：订单日结+入库日汇+入库人日）")
    parser.add_argument("--date", help="业务日 YYYY-MM-DD（run/finalize/reopen/status 用）")
    parser.add_argument("--warehouse", action="append", help="仓编码，可重复；缺省=所有启用仓")
    parser.add_argument("--trigger", default="manual", help="settle_run.trigger；手动默认 manual")
    parser.add_argument("--operator", default="cli",
                        help="操作人；正式重开须为持有 action.settle.reopen 权限的启用用户")
    parser.add_argument("--note", default=None)
    parser.add_argument("--finalize", action="store_true", help="结算成功后按 finalize 动态门禁尝试 finalize（只认证三张 fact 的 scope）")
    parser.add_argument("--reopen", action="store_true", help="重开已 finalized 的 (仓,日)，需 --reason")
    parser.add_argument("--reason", default="", help="reopen 原因（必填）")
    parser.add_argument("--status", action="store_true", help="只读查看结算状态/运行记录，不写库")
    parser.add_argument("--nightly-once", action="store_true", help="执行一轮夜间批处理 tick（仍受窗口/开关限制）")
    parser.add_argument("--audit-finalized", action="store_true",
                        help="只读复核所有 finalized 仓日：R6/现算对账/来源稳定观察窗/尾期（不写库）")
    parser.add_argument("--reopen-unstable-finalized", action="store_true",
                        help="把不满足当前 finalize 门禁（含稳定观察窗）的 finalized 仓日 reopen，需 --reason")
    parser.add_argument("--today", default=None, help="仅测试/补跑：覆盖 finalize 判断用的今天 YYYY-MM-DD")
    args = parser.parse_args(argv)

    conn = db.connect()
    try:
        if args.status:
            return _status(conn, args)
        if args.nightly_once:
            if not args.today:
                res = nightly.nightly_tick(conn)
            else:
                now = datetime.datetime.strptime(args.today + " 02:00:00", "%Y-%m-%d %H:%M:%S")
                res = nightly.nightly_tick(conn, now=now)
            _print(res)
            return 0 if res.get("failed", 0) == 0 and not (res.get("skipped") or {}).get("errors") else 1
        if args.audit_finalized:
            report = stability.audit_finalized(conn, today=args.today)
            _print(report)
            return 0 if report.get("unstable", 0) == 0 else 1
        if args.reopen_unstable_finalized:
            if not str(args.reason or "").strip():
                parser.error("--reopen-unstable-finalized 需要 --reason")
            try:
                ledger.authorize_reopen(conn, args.operator)
            except ledger.SettlementError as exc:
                _print({"ok": False, "error": str(exc)})
                return 1
            report = stability.reopen_unstable_finalized(
                conn, operator=args.operator, reason=args.reason, today=args.today)
            _print(report)
            return 0 if report.get("reopened", 0) == report.get("unstable", 0) else 1
        if not args.date or not args.warehouse:
            parser.error("需要 --date 和 --warehouse（或使用 --status / --nightly-once / --audit-finalized / --reopen-unstable-finalized）")
        if args.reopen:
            try:
                ledger.authorize_reopen(conn, args.operator)
            except ledger.SettlementError as exc:
                _print({"ok": False, "error": str(exc)})
                return 1
            for wh in args.warehouse:
                st = ledger.reopen_settle(conn, wh, args.date, args.reason, operator=args.operator)
                _print({"reopened": st})
            return 0
        today = datetime.datetime.strptime(args.today, "%Y-%m-%d").date() if args.today else None
        overall_ok = True
        for wh in args.warehouse:
            res = engine.run_settle(conn, wh, args.date, trigger=args.trigger, operator=args.operator, note=args.note)
            item = {"warehouse": wh, "date": args.date, "ok": res.get("ok"),
                    "revision": (res.get("run") or {}).get("revision"),
                    "status": (res.get("run") or {}).get("status"),
                    "error": res.get("error")}
            if res.get("checks"):
                item["checks_summary"] = res["checks"].get("summary")
            if args.finalize and res.get("ok"):
                try:
                    st = engine.finalize_checked(conn, wh, args.date, operator=args.operator, today=today)
                    item["finalized"] = True
                    item["state"] = st.get("status")
                except engine.SettlementEngineError as exc:
                    item["finalized"] = False
                    item["finalize_error"] = str(exc)
                    overall_ok = False
            if not res.get("ok"):
                overall_ok = False
            _print(item)
        return 0 if overall_ok else 1
    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
