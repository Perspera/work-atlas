# -*- coding: utf-8 -*-
"""一次性校验：采集 + 三指标，与方案 v1.0 的实测值对照。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core import db            # noqa: E402
from backend.domain import metrics     # noqa: E402
from api.runtime import CONFIG         # noqa: E402


def show(tag, numer, denom):
    rate = numer / denom if denom else 0
    print("%-14s %8d / %8d = %7.2f%%" % (tag, numer, denom, rate * 100))


def main():
    conn = db.connect()
    print("PMS 目录：", CONFIG.get("pms_root"))
    report = metrics.scan(conn, CONFIG, force=True)
    print("采集：", json.dumps(report, ensure_ascii=False))
    data = metrics.summary(conn, CONFIG)
    if not data.get("ready"):
        print("未就绪：", data.get("message"))
        return
    print("数据日 %s / 导出日 %s / 明细 %d 行 / 本月窗口 %d 行"
          % (data["data_date"], data["export_date"], data["line_count"], data["window_lines"]))
    reg = data["regular"]
    show("非新品·事业部", reg["hq"]["numer"], reg["hq"]["denom"])
    show("非新品·凯程", reg["kc"]["numer"], reg["kc"]["denom"])
    print("非新品·75/25         = %7.2f%%  差额 %d"
          % (reg["mix_rate"] * 100, reg["mix_diff"]))
    show("新品", data["newpart"]["numer"], data["newpart"]["denom"])
    show("BO七天(成熟 %s)" % data["bo"]["mature_until"], data["bo"]["numer"], data["bo"]["denom"])
    print("基线（方案 v1.0 §8，2026-11-21 导出）：事业部 97.77% / 凯程 96.91% / 75-25 97.56% / 新品 97.94% / BO 66.41%")
    print("\n负责人：")
    for o in data["owners"]:
        print("  %-8s %7d / %7d = %6.2f%%  新品 %4d/%4d  BO %3d/%3d"
              % (o["owner"], o["f_hit"], o["e_denom"], (o["rate"] or 0) * 100,
                 o["new_hit"], o["new_denom"], o["bo_hit"], o["bo_denom"]))
    print("\n满足方式：")
    for m in data["modes"]:
        print("  %-26s %6d 行，其中算拦截 %d" % (m["mode"], m["lines"], m["hit"]))
    print("\n门禁：")
    for q in data["quality"]:
        print("  %s %-18s %6d  %s" % (q["code"], q["name"], q["value"], q["level"]))
    print("\n日表（前 3 天 / 后 3 天）：")
    for row in data["daily"][:3] + data["daily"][-3:]:
        print("  %s 事业部 %5d/%5d %6.2f%%  凯程 %4d/%4d %6.2f%%  75-25 %6.2f%%  新品 %3d/%3d  BO %3d/%3d"
              % (row["date"], row["hq_numer"], row["hq_denom"], (row["hq_rate"] or 0) * 100,
                 row["kc_numer"], row["kc_denom"], (row["kc_rate"] or 0) * 100,
                 (row["mix_rate"] or 0) * 100, row["new_numer"], row["new_denom"],
                 row["bo_numer"], row["bo_denom"]))
    conn.close()


if __name__ == "__main__":
    main()
