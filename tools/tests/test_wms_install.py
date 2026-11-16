# -*- coding: utf-8 -*-
"""WMS 定时任务安装器测试（monkeypatch schtasks，绝不真正注册任务）。"""
import os
import sys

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
    calls = []
    old_argv = sys.argv
    old_run = install_task.run_schtasks
    old_list = install_task.list_task_names
    old_config_tasks = install_task.config_tasks

    try:
        install_task.list_task_names = lambda: ["WMS-Daily-Download"]

        def fake_run(args):
            calls.append(list(args))
            return 0

        install_task.run_schtasks = fake_run
        sys.argv = ["install_task.py", "--all"]
        code = install_task.main()
        creates = [call for call in calls if call[:1] == ["/Create"]]
        deletes = [call for call in calls if call[:1] == ["/Delete"]]
        check("--all 成功退出", code == 0, code)
        check("--all 为每个启用任务注册一次", len(creates) == 2, creates)
        check("--all 安装 today", any("WMS-Download-today" in call for call in creates), creates)
        check("--all 安装 yesterday", any("WMS-Download-yesterday" in call for call in creates), creates)
        check("--all 成功后清理旧任务", any("WMS-Daily-Download" in call for call in deletes), deletes)

        calls.clear()

        def no_schtasks(_args):
            calls.append("called")
            return 0

        install_task.run_schtasks = no_schtasks
        sys.argv = ["install_task.py", "--all", "--dry-run"]
        code = install_task.main()
        check("--dry-run 成功退出", code == 0, code)
        check("--dry-run 不调用 schtasks", not calls, calls)

        calls.clear()
        install_task.run_schtasks = fake_run

        def two_tasks(_data):
            return [
                {"id": "today", "name": "今日", "enabled": True,
                 "schedule": {"mode": "daily", "times": ["08:30"]}},
                {"id": "yesterday", "name": "昨日", "enabled": True,
                 "schedule": {"mode": "daily", "times": ["21:10"]}},
            ]

        install_task.config_tasks = two_tasks

        def fail_second(args):
            calls.append(list(args))
            return 1 if "WMS-Download-yesterday" in args else 0

        install_task.run_schtasks = fail_second
        sys.argv = ["install_task.py", "--all"]
        code = install_task.main()
        check("失败时返回非 0", code == 1, code)
        check("失败时不清理旧任务", not any(call[:1] == ["/Delete"] for call in calls), calls)
    finally:
        sys.argv = old_argv
        install_task.run_schtasks = old_run
        install_task.list_task_names = old_list
        install_task.config_tasks = old_config_tasks

    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
