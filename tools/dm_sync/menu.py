# -*- coding: utf-8 -*-
"""DM 同步员工档案交互菜单（供 切换DM同步员工.bat 双击启动）。

管理本机档案选择/Key、触发同步以及停用/恢复本机计划任务；
不改变云端调度配置，不打印任何 Key。
"""
from __future__ import annotations

import datetime as dt
import getpass
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "tools.dm_sync"

from . import config, datadrive_profiles as dd, registry, runner, scheduler  # noqa: E402
from .logging_util import redact_text, setup_logging  # noqa: E402

SCHEDULER_TASK_NAME = "WMS-DM-Sync-WMWHSE1"
_POWERSHELL_TIMEOUT_SECONDS = 20
_POWERSHELL_PREFIX = (
    "$ErrorActionPreference='Stop'; "
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    "$OutputEncoding=[Console]::OutputEncoding; "
)


class _MenuExit(Exception):
    """用户按 Ctrl+C 或关闭输入，退出菜单。"""


def _ask(prompt):
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        raise _MenuExit()


def _wait_enter():
    _ask("按回车返回主菜单...")


def _read_state():
    try:
        return dd.list_profiles()
    except dd.ProfileError as exc:
        print("读取档案失败：%s" % redact_text(exc))
        return {"active": None, "profiles": []}


def _profile_rows(state):
    rows = []
    for idx, item in enumerate(state.get("profiles") or [], 1):
        mark = "  [当前]" if item.get("active") else ""
        key_state = "Key已配置" if item.get("key_configured") else "Key未配置"
        rows.append("%d. %s [%s]  %s%s" % (
            idx, item.get("label") or item.get("id"), item.get("id"), key_state, mark
        ))
    return rows


def _print_home(state):
    profiles = state.get("profiles") or []
    active = state.get("active")
    active_label = next(
        (item.get("label") or item.get("id") for item in profiles if item.get("id") == active),
        None,
    )
    print()
    print("=" * 58)
    print(" DM 同步 - 员工档案与定时任务")
    print("=" * 58)
    if not profiles:
        print(" 尚未配置员工档案（当前沿用旧单令牌兼容路径）")
    else:
        if active:
            print(" 当前员工：%s (%s)" % (active_label or active, active))
        else:
            print(" 当前员工：尚未选择（请用 [1] 选择）")
        print(" 已有档案：")
        for row in _profile_rows(state):
            print("   " + row)
    print("-" * 58)
    print(" [1] 切换当前员工（下一次定时周期自动生效）")
    print(" [2] 切换员工并立即完整同步一次")
    print(" [3] 立即完整同步一次（使用当前员工）")
    print(" [4] 只读自检（不上传、不写账本）")
    print(" [5] 更新员工 API Key")
    print(" [6] 新增员工档案")
    print(" [7] 停用定时同步（只停计划任务，不中断在途同步）")
    print(" [8] 恢复定时同步（请先确认无其他同步机运行）")
    print(" [0] 退出")


def _run_powershell(script, timeout=_POWERSHELL_TIMEOUT_SECONDS):
    """执行本机 PowerShell 并返回 (退出码, 标准输出, 标准错误)。"""
    if sys.platform != "win32":
        return 1, "", "计划任务停用/恢复仅支持 Windows"
    try:
        completed = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-Command", script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        return 1, "", "找不到 powershell.exe"
    except subprocess.TimeoutExpired:
        return 1, "", "PowerShell 执行超时（%s 秒）" % timeout
    except OSError as exc:
        return 1, "", "无法调用 PowerShell：%s" % exc
    return completed.returncode, (completed.stdout or "").strip(), (completed.stderr or "").strip()


def _compact_error(text):
    return " ".join((text or "").split())[:300] or "未知错误"


def _scheduled_task_status():
    """读取计划任务状态，返回 ((State, Enabled), 错误文本)。"""
    task_name = SCHEDULER_TASK_NAME.replace("'", "''")
    script = (
        _POWERSHELL_PREFIX
        + "$t = Get-ScheduledTask -TaskName '%s' -ErrorAction Stop; " % task_name
        + "Write-Output (([string]$t.State) + '|' + ([string][bool]$t.Settings.Enabled))"
    )
    rc, out, err = _run_powershell(script)
    if rc != 0:
        return None, _compact_error(err or out or "PowerShell 退出码 %s" % rc)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if not lines:
        return None, "计划任务状态为空"
    parts = lines[-1].split("|")
    if len(parts) != 2 or not parts[0].strip() or parts[1].strip().lower() not in ("true", "false"):
        return None, "无法识别计划任务状态：%s" % lines[-1]
    return (parts[0].strip(), parts[1].strip().lower() == "true"), ""


def _set_scheduled_task_enabled(enabled):
    """停用/恢复本机计划任务；不强制结束正在执行的一轮。"""
    cmdlet = "Enable-ScheduledTask" if enabled else "Disable-ScheduledTask"
    task_name = SCHEDULER_TASK_NAME.replace("'", "''")
    script = (
        _POWERSHELL_PREFIX
        + "%s -TaskName '%s' -ErrorAction Stop | Out-Null" % (cmdlet, task_name)
    )
    return _run_powershell(script)


def _action_scheduled_task(enabled):
    action = "恢复定时同步" if enabled else "停用定时同步"
    status, error = _scheduled_task_status()
    if error:
        print("%s失败：无法查询计划任务 %s：%s" % (action, SCHEDULER_TASK_NAME, error))
        print("请确认本机已注册该计划任务；如提示权限不足，请右键以管理员身份运行 bat。")
        _wait_enter()
        return
    state, task_enabled = status
    print("计划任务 %s 当前状态：%s（%s）" % (
        SCHEDULER_TASK_NAME, state, "已启用" if task_enabled else "已停用",
    ))
    if enabled:
        if task_enabled:
            print("定时同步当前已启用，无需重复恢复。")
            _wait_enter()
            return
        prompt = (
            "将恢复定时同步（允许计划任务下一次触发）；请先确认没有其他同步机在运行"
            "（当前单机模式无多机互斥）。输入 y 确认，其他取消："
        )
    else:
        if not task_enabled:
            print("定时同步当前已停用，无需重复停用。")
            if state == "Running":
                print("注意：停用前启动的一轮仍在执行，不会被中断；请等它自然结束。")
            _wait_enter()
            return
        prompt = "将停用定时同步（不再触发新周期；不会中断正在执行的一轮）。输入 y 确认，其他取消："
    if _ask(prompt).strip().lower() not in ("y", "yes"):
        print("已取消。")
        _wait_enter()
        return
    rc, out, err = _set_scheduled_task_enabled(enabled)
    if rc != 0:
        print("%s失败：%s" % (action, _compact_error(err or out or "PowerShell 退出码 %s" % rc)))
        print("请确认当前 Windows 账号有权限操作计划任务；如提示权限不足，请右键以管理员身份运行 bat。")
        _wait_enter()
        return
    after, error = _scheduled_task_status()
    if error:
        print("已执行%s，但无法确认结果：%s" % (action, error))
        _wait_enter()
        return
    after_state, after_enabled = after
    if enabled:
        if not after_enabled:
            print("恢复失败：计划任务仍为停用状态（%s）。" % after_state)
        else:
            print("已恢复定时同步：任务状态 %s，已启用。下一次触发按云端配置运行。" % after_state)
            if after_state == "Running":
                print("任务当前有一轮正在执行；请等其自然结束。")
    else:
        if after_enabled:
            print("停用失败：计划任务仍为启用状态（%s）。" % after_state)
        else:
            print("已停用定时同步：不会再触发新周期（当前状态 %s）。" % after_state)
            if state == "Running" or after_state == "Running":
                print("停用前已有一轮正在执行，该轮不会被中断；请等它自然结束后再确认无在途同步。")
            else:
                print("停用只影响计划任务，不会中断手工启动的同步；切换前仍请确认没有在途同步。")
    _wait_enter()


def _choose_profile(state, title):
    profiles = state.get("profiles") or []
    if not profiles:
        print("没有可用档案，请先新增员工档案。")
        return None
    print(title)
    while True:
        raw = _ask("请输入序号（0 取消）：").strip()
        if raw in ("", "0"):
            return None
        for item in profiles:
            if raw.lower() == str(item.get("id", "")).lower():
                return item.get("id")
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(profiles):
                return profiles[index - 1].get("id")
        print("输入无效，请输入 1-%d 的序号或档案 ID。" % len(profiles))


def _prompt_new_key(prompt):
    first = getpass.getpass(prompt)
    second = getpass.getpass("请再次输入确认：")
    if first != second:
        raise dd.ProfileError("两次输入的 API Key 不一致，操作已取消")
    return first


def _switch_profile(state):
    target = _choose_profile(state, "选择要切换到的员工：")
    if not target:
        print("已取消。")
        return None
    profile = dd.use_profile(target)
    print("已切换当前员工：%s (%s)" % (profile.label, profile.id))
    print("下一次定时周期会自动使用该员工；周期进行中的同步不受影响。")
    return profile


def _action_switch():
    state = _read_state()
    if _switch_profile(state) is not None:
        _wait_enter()


def _run_scheduler_state():
    log = setup_logging(str(scheduler.DEFAULT_LOG_FILE), False)
    secrets = []
    try:
        resolved = dd.resolve_datadrive_profile()
        if resolved is not None:
            secrets.append(resolved.token)
    except dd.ProfileError:
        pass
    print("正在执行完整同步，请勿关闭窗口...")
    try:
        # 沿用现网旧后端的单机兼容路径；显式传入 CloudClient 可避免被
        # 本工作树里的节点/租约流程拦截（现网尚未发布节点接口）。
        state = scheduler.run_scheduled(
            str(scheduler.DEFAULT_CONFIG_FILE), logger=log,
            cloud_factory=scheduler.CloudClient,
            legacy=True,
        )
    except scheduler.SchedulerError as exc:
        print("调度配置错误：%s" % redact_text(exc, secrets))
        return None
    except Exception as exc:  # noqa: BLE001
        print("完整同步失败：%s: %s" % (type(exc).__name__, redact_text(exc, secrets)))
        return None
    _print_scheduler_state(state, secrets)
    return state


def _print_scheduler_state(state, secrets=()):
    status = state.get("status")
    labels = {
        "ok": "成功",
        "failed": "失败",
        "disabled": "云端调度已禁用，未执行",
        "outside_active_window": "当前不在云端运行时间段，未执行",
        "already_running": "已有同步正在执行，本次未重复运行",
        "config_unavailable": "无法取得云端调度配置",
        "config_invalid": "云端调度配置无效",
    }
    print("同步结果：%s (%s)" % (labels.get(status, status), status))
    profile = state.get("datadrive_profile") or {}
    if profile.get("id"):
        print("使用员工：%s (%s)" % (profile.get("label") or profile.get("id"), profile.get("id")))
    if state.get("error"):
        print("错误：%s" % redact_text(state.get("error"), secrets))
    for query in state.get("queries") or []:
        print(" - %s: %s（任务 %s，成功 %s，失败 %s）" % (
            query.get("query_code"), query.get("status"),
            query.get("tasks", 0), query.get("ok", 0), query.get("failed", 0),
        ))
        if query.get("error"):
            print("   错误：%s" % redact_text(query.get("error"), secrets))


def _has_active_profile(state):
    profiles = state.get("profiles") or []
    active = state.get("active")
    if not profiles:
        return True  # 未启用档案功能时沿用旧单令牌兼容路径
    if not active:
        print("已配置员工档案但尚未选择当前员工，请先用 [1] 选择。")
        return False
    if not any(item.get("id") == active and item.get("key_configured") for item in profiles):
        print("当前员工缺少 API Key，请先用 [5] 更新 Key。")
        return False
    return True


def _action_full_sync(confirm=True):
    state = _read_state()
    if not _has_active_profile(state):
        _wait_enter()
        return
    if confirm:
        active = state.get("active")
        current = next(
            (item for item in state.get("profiles") or [] if item.get("id") == active),
            None,
        )
        if current:
            text = "将使用当前员工 %s (%s) 执行一次完整同步（实际落账）。输入 y 确认，其他取消：" % (
                current.get("label") or current.get("id"), current.get("id"),
            )
        else:
            text = "尚未配置员工档案，将沿用旧单令牌兼容路径执行完整同步。输入 y 确认，其他取消："
        if _ask(text).strip().lower() not in ("y", "yes"):
            print("已取消。")
            return
    _run_scheduler_state()
    _wait_enter()


def _action_switch_and_sync():
    state = _read_state()
    profile = _switch_profile(state)
    if profile is None:
        return
    if _ask("是否现在立即执行完整同步？输入 y 确认，其他跳过：").strip().lower() in ("y", "yes"):
        _action_full_sync(confirm=False)
    else:
        print("已切换，当前未执行同步。")
        _wait_enter()


def _action_readonly_test():
    state = _read_state()
    target = _choose_profile(state, "选择要只读自检的员工：")
    if not target:
        print("已取消。")
        return
    token = ""
    try:
        profile = dd.resolve_datadrive_profile(profile_id=target)
        if profile is None:
            raise dd.ProfileError("DataDrive 档案不存在：%s" % target)
        token = profile.token
        warehouses = {item["code"]: item for item in registry.load_warehouses()}
        warehouse_code = "WMWHSE1" if "WMWHSE1" in warehouses else next(iter(warehouses), None)
        if warehouse_code is None:
            raise runner.RunnerError("没有可用仓库")
        print("开始只读自检：%s (%s)，仓库 %s（不上传、不写账本）..." % (
            profile.label, profile.id, warehouse_code
        ))
        now = dt.datetime.now().replace(microsecond=0)
        start = now - dt.timedelta(minutes=30)
        result = runner.run_sync(
            warehouse_codes=[warehouse_code],
            window_start=start.strftime("%Y-%m-%d %H:%M:%S"),
            window_end=now.strftime("%Y-%m-%d %H:%M:%S"),
            workers=1,
            dry_run=True,
            datadrive_profile=profile,
            now=now,
        )
        summary = result.get("summary") or {}
        tasks = result.get("tasks") or []
        failed = int(summary.get("failed", 0))
        ok = failed == 0 and len(tasks) > 0
        print("自检结果：%s（任务 %s，成功 %s，失败 %s）" % (
            "通过" if ok else "失败", summary.get("tasks", len(tasks)),
            summary.get("ok", len(tasks) - failed), failed,
        ))
        for task in tasks:
            line = " - %s / %s: %s" % (
                task.get("query_code"), task.get("warehouse_code"), task.get("status")
            )
            if task.get("expected_rows") is not None:
                line += "，%s 行" % task.get("expected_rows")
            if task.get("error"):
                line += "，错误：%s" % redact_text(task.get("error"), [token])
            print(line)
    except (dd.ProfileError, runner.RunnerError, registry.RegistryError) as exc:
        print("只读自检失败：%s" % redact_text(exc, [token] if token else []))
    except Exception as exc:  # noqa: BLE001
        print("只读自检失败：%s: %s" % (
            type(exc).__name__, redact_text(exc, [token] if token else [])
        ))
    _wait_enter()


def _action_update_key():
    state = _read_state()
    target = _choose_profile(state, "选择要更新 Key 的员工：")
    if not target:
        print("已取消。")
        return
    token = ""
    try:
        token = _prompt_new_key("请输入员工 %s 的新 DataDrive API Key（不回显）：" % target)
        profile = dd.update_key(target, token=token)
        print("已更新员工 %s (%s) 的 API Key；下一次运行生效。" % (profile.label, profile.id))
    except dd.ProfileError as exc:
        print("更新失败：%s" % redact_text(exc, [token] if token else []))
    except Exception as exc:  # noqa: BLE001
        print("更新失败：%s: %s" % (
            type(exc).__name__, redact_text(exc, [token] if token else [])
        ))
    _wait_enter()


def _action_add_profile():
    token = ""
    try:
        profile_id = _ask("档案 ID（小写字母开头，如 emp_b）：").strip()
        label = _ask("显示名称（可留空，默认同 ID）：").strip() or None
        url = _ask("DataDrive MCP 地址（回车默认 %s）：" % config.DEFAULT_MCP_URL).strip()
        token = _prompt_new_key("请输入新员工的 DataDrive API Key（不回显）：")
        profile = dd.add_profile(profile_id, label=label, mcp_url=url or None, token=token)
        print("已新增员工档案：%s (%s)" % (profile.label, profile.id))
        if _ask("是否立即设为当前员工？输入 y 确认，其他保持不变：").strip().lower() in ("y", "yes"):
            selected = dd.use_profile(profile.id)
            print("已切换当前员工：%s (%s)" % (selected.label, selected.id))
    except dd.ProfileError as exc:
        print("新增失败：%s" % redact_text(exc, [token] if token else []))
    except Exception as exc:  # noqa: BLE001
        print("新增失败：%s: %s" % (
            type(exc).__name__, redact_text(exc, [token] if token else [])
        ))
    _wait_enter()


def main(argv=None):
    del argv
    actions = {
        "1": _action_switch,
        "2": _action_switch_and_sync,
        "3": lambda: _action_full_sync(confirm=True),
        "4": _action_readonly_test,
        "5": _action_update_key,
        "6": _action_add_profile,
        "7": lambda: _action_scheduled_task(False),
        "8": lambda: _action_scheduled_task(True),
    }
    try:
        while True:
            state = _read_state()
            _print_home(state)
            choice = _ask("请选择操作序号 [0-8]：").strip()
            if choice == "0":
                print("已退出。")
                return 0
            action = actions.get(choice)
            if action is None:
                print("输入无效，请输入 0-8。")
                continue
            action()
    except _MenuExit:
        print("已退出。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
