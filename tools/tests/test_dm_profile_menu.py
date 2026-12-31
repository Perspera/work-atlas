# -*- coding: utf-8 -*-
"""DataDrive 员工档案交互菜单测试（不联网、不读写真实凭据）。"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from tools.dm_sync import config, datadrive_profiles as dd, menu  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


@contextlib.contextmanager
def isolated(tmp):
    old_profiles = config.DEFAULT_PROFILES_FILE
    old_credentials = config.DEFAULT_CREDENTIALS_FILE
    config.DEFAULT_PROFILES_FILE = Path(tmp) / "datadrive_profiles.json"
    config.DEFAULT_CREDENTIALS_FILE = Path(tmp) / ".credentials.yaml"
    old_env = {
        key: os.environ.get(key)
        for key in ("DM_DATADRIVE_PROFILE", "MCP_DATADRIVE_TOKEN_EMP_A", "MCP_DATADRIVE_TOKEN_EMP_B")
    }
    for key in old_env:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        config.DEFAULT_PROFILES_FILE = old_profiles
        config.DEFAULT_CREDENTIALS_FILE = old_credentials
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main():
    tmp = tempfile.mkdtemp(prefix="dm_menu_")

    class FakePowerShell:
        def __init__(self, responses):
            self.responses = list(responses)
            self.scripts = []

        def __call__(self, script, timeout=20):
            self.scripts.append(script)
            if not self.responses:
                raise AssertionError("unexpected PowerShell call: %s" % script)
            return self.responses.pop(0)

    def run_task_action(enabled, responses, answers):
        fake = FakePowerShell(responses)
        answer_iter = iter(answers)
        old_run = menu._run_powershell
        old_ask = menu._ask
        menu._run_powershell = fake
        menu._ask = lambda prompt: next(answer_iter)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                menu._action_scheduled_task(enabled)
        finally:
            menu._run_powershell = old_run
            menu._ask = old_ask
        return out.getvalue(), fake.scripts

    try:
        with isolated(tmp):
            dd.add_profile("emp_a", label="员工A", token="token-a")
            dd.add_profile("emp_b", label="员工B", token="token-b")
            state = dd.list_profiles()
            rows = menu._profile_rows(state)
            check("列表显示员工信息与 Key 状态", len(rows) == 2 and "员工A" in rows[0] and "Key已配置" in rows[0])
            check("列表不包含 Key 明文", all("token-a" not in row and "token-b" not in row for row in rows))

            asked = iter(["2"])
            old_ask = menu._ask
            menu._ask = lambda prompt: next(asked)
            try:
                chosen = menu._choose_profile(state, "选择：")
            finally:
                menu._ask = old_ask
            check("可按序号选择档案", chosen == "emp_b", chosen)

            asked = iter(["2", ""])
            old_ask = menu._ask
            menu._ask = lambda prompt: next(asked)
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    menu._action_switch()
            finally:
                menu._ask = old_ask
            check("切换动作会更新当前员工", dd.list_profiles()["active"] == "emp_b")
            check("切换后提示正常", "已切换当前员工" in out.getvalue())

            called = []
            old_run = menu._run_scheduler_state
            menu._run_scheduler_state = lambda: called.append(True)
            asked = iter(["1", "n", ""])
            old_ask = menu._ask
            menu._ask = lambda prompt: next(asked)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    menu._action_switch_and_sync()
            finally:
                menu._ask = old_ask
                menu._run_scheduler_state = old_run
            check("切换后可选择不立即同步", dd.list_profiles()["active"] == "emp_a" and not called)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                menu._print_scheduler_state({
                    "status": "ok",
                    "datadrive_profile": {"id": "emp_a", "label": "员工A"},
                    "queries": [
                        {"query_code": "ship_tracking", "status": "ok", "tasks": 1, "ok": 1, "failed": 0},
                    ],
                })
            text = out.getvalue()
            check("同步状态摘要显示员工和成功结果", "成功 (ok)" in text and "员工A (emp_a)" in text and "ship_tracking: ok" in text, text)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                menu._print_scheduler_state({
                    "status": "failed",
                    "error": "bad token-a",
                    "queries": [{"query_code": "receipt_putaway", "status": "failed", "tasks": 1, "ok": 0, "failed": 1, "error": "boom token-a"}],
                }, ["token-a"])
            text = out.getvalue()
            check("失败摘要不泄露 Key", "token-a" not in text and "失败 (failed)" in text, text)

            asked = iter(["0"])
            old_ask = menu._ask
            menu._ask = lambda prompt: next(asked)
            try:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    rc = menu.main([])
            finally:
                menu._ask = old_ask
            check("输入 0 退出菜单", rc == 0 and "员工A" in out.getvalue())

            called = []
            old_run = menu._run_scheduler_state
            menu._run_scheduler_state = lambda: called.append(True)
            asked = iter(["y", ""])
            old_ask = menu._ask
            menu._ask = lambda prompt: next(asked)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    menu._action_full_sync(confirm=True)
            finally:
                menu._ask = old_ask
                menu._run_scheduler_state = old_run
            check("确认后会触发完整同步一次", bool(called))

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                menu._print_home(dd.list_profiles())
            home = out.getvalue()
            check(
                "主菜单提供停用/恢复定时同步入口",
                "[7] 停用定时同步" in home and "[8] 恢复定时同步" in home,
                home,
            )

            fake = FakePowerShell([(0, "Ready|True\r\n", "")])
            old_run = menu._run_powershell
            menu._run_powershell = fake
            try:
                status, error = menu._scheduled_task_status()
            finally:
                menu._run_powershell = old_run
            check("可解析计划任务状态与启用位", status == ("Ready", True) and error == "", (status, error))

            out, scripts = run_task_action(
                False,
                [(0, "Ready|True\r\n", ""), (0, "", ""), (0, "Disabled|False\r\n", "")],
                ["y", ""],
            )
            check(
                "菜单可停用计划任务并复核结果",
                len(scripts) == 3
                and "Get-ScheduledTask" in scripts[0]
                and "Disable-ScheduledTask" in scripts[1]
                and "WMS-DM-Sync-WMWHSE1" in scripts[1]
                and "已停用定时同步" in out
                and all("Stop-ScheduledTask" not in s and "Stop-Process" not in s for s in scripts),
                (out, scripts),
            )

            out, scripts = run_task_action(False, [(0, "Ready|True\r\n", "")], ["n", ""])
            check("取消停用时不修改计划任务", len(scripts) == 1 and "已取消" in out, (out, scripts))

            out, scripts = run_task_action(
                False,
                [(0, "Running|True\r\n", ""), (0, "", ""), (0, "Running|False\r\n", "")],
                ["y", ""],
            )
            check(
                "停用时提示在途同步不被中断",
                "Disable-ScheduledTask" in scripts[1] and "停用前已有一轮正在执行" in out,
                out,
            )

            out, scripts = run_task_action(False, [(0, "Disabled|False\r\n", "")], [""])
            check("已停用时无需重复停用", len(scripts) == 1 and "无需重复停用" in out, (out, scripts))

            out, scripts = run_task_action(
                True,
                [(0, "Disabled|False\r\n", ""), (0, "", ""), (0, "Ready|True\r\n", "")],
                ["y", ""],
            )
            check(
                "菜单可恢复计划任务并复核结果",
                len(scripts) == 3
                and "Enable-ScheduledTask" in scripts[1]
                and "已恢复定时同步" in out,
                (out, scripts),
            )

            out, scripts = run_task_action(True, [(0, "Ready|True\r\n", "")], [""])
            check("已启用时无需重复恢复", len(scripts) == 1 and "无需重复恢复" in out, (out, scripts))

            out, scripts = run_task_action(
                False,
                [(0, "Ready|True\r\n", ""), (1, "", "Access is denied.")],
                ["y", ""],
            )
            check(
                "停用失败时保留错误提示",
                len(scripts) == 2 and "停用定时同步失败" in out and "Access is denied." in out,
                (out, scripts),
            )

            out, scripts = run_task_action(False, [(1, "", "Get-ScheduledTask : Access is denied.")], [""])
            check("无法查询计划任务时提示权限/注册问题", "无法查询计划任务" in out and "管理员身份" in out, out)

            task_calls = []
            old_action = menu._action_scheduled_task
            old_ask = menu._ask
            asked = iter(["7", "8", "0"])
            menu._action_scheduled_task = lambda enabled: task_calls.append(enabled)
            menu._ask = lambda prompt: next(asked)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = menu.main([])
            finally:
                menu._action_scheduled_task = old_action
                menu._ask = old_ask
            check("菜单序号 7/8 分别调用停用/恢复", rc == 0 and task_calls == [False, True], task_calls)
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)
    if FAILS:
        print("FAILED: %s" % FAILS)
        return 1
    print("ALL OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
