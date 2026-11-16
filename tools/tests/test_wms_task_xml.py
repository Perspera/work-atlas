# -*- coding: utf-8 -*-
"""WMS 多任务计划任务 XML 单元测试（不调用 schtasks）。"""
import os
import sys
import xml.etree.ElementTree as ET

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "tools", "wms_download"))

import install_task  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    vbs = r"C:\Data\run & test.vbs"
    daily = install_task.task_xml(vbs, "今日任务", "today", {
        "mode": "daily",
        "times": ["08:30", "21:10"],
    })
    ET.fromstring(daily)
    check("daily XML 可解析", True)
    check("daily 生成两个 CalendarTrigger", daily.count("<CalendarTrigger>") == 2, daily[:200])
    check("daily 两个时间点", "08:30:00" in daily and "21:10:00" in daily)
    check("daily Action 带 --task today", "--task today" in daily)
    check("daily 不含 Repetition", "<Repetition>" not in daily)
    check("VBS 路径已 XML 转义", "run &amp; test.vbs" in daily)

    interval = install_task.task_xml(vbs, "今日任务", "today", {
        "mode": "interval",
        "intervalMinutes": 10,
        "startTime": "08:00",
        "endTime": "21:00",
    })
    ET.fromstring(interval)
    check("interval 只有一个 CalendarTrigger", interval.count("<CalendarTrigger>") == 1)
    check("interval 使用 PT10M", "<Interval>PT10M</Interval>" in interval)
    check("interval 结束时间换算为 13 小时", "<Duration>PT13H</Duration>" in interval)
    check("interval Action 带 --task today", "--task today" in interval)

    weekly = install_task.task_xml(vbs, "今日任务", "today", {
        "mode": "daily",
        "times": ["08:30", "08:30"],
    })
    check("重复时间点去重", weekly.count("<CalendarTrigger>") == 1)

    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
