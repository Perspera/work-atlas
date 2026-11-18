# -*- coding: utf-8 -*-
"""安装/更新 WMS 定时下载任务（Windows 任务计划）。

用法：
    python install_task.py --all                 # 按 wms.config.json 的 tasks 全员安装
    python install_task.py --all --remove-all    # 删除所有 WMS 托管任务
    python install_task.py --task <id>           # 只安装一个任务（兼容手工调试）
    python install_task.py --remove --task <id>  # 只删除一个任务
"""
import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(ROOT, "wms.config.json")
BAT = os.path.join(ROOT, "run_wms_download.bat")
VBS = os.path.join(ROOT, "run_wms_download.vbs")
TASK_PREFIX = "WMS-Download-"
LEGACY_TASK = "WMS-Daily-Download"
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

VBS_CONTENT = """' WMS download hidden launcher (no console window)\r
Option Explicit\r
Dim shell, fso, base, bat, args, i, code\r
Set shell = CreateObject(\"WScript.Shell\")\r
Set fso = CreateObject(\"Scripting.FileSystemObject\")\r
base = fso.GetParentFolderName(WScript.ScriptFullName)\r
bat = base & \"\\run_wms_download.bat\"\r
args = \"\"\r
For i = 0 To WScript.Arguments.Count - 1\r
    args = args & \" \"\"\" & WScript.Arguments(i) & \"\"\"\"\r
Next\r
shell.CurrentDirectory = base\r
code = shell.Run(\"cmd.exe /c \"\"\" & bat & \"\"\"\" & args, 0, True)\r
WScript.Quit code\r
"""


def ensure_utf8_stdio():
    """被后端（父进程）以管道调用时固定 UTF-8 输出。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def decode_output(raw):
    """schtasks 输出是 ANSI/OEM 代码页字节，转成文本后再交给 stdout。"""
    if not raw:
        return ""
    for encoding in ("utf-8", "mbcs"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def run_schtasks(args):
    proc = subprocess.run(["schtasks"] + list(args), capture_output=True)
    text = (decode_output(proc.stdout) + decode_output(proc.stderr)).strip()
    if text:
        print(text)
    return proc.returncode


def ensure_launcher():
    """任务动作依赖的 VBS 必须存在；缺失时自愈，避免任务结果 1。"""
    if not os.path.isfile(BAT):
        raise RuntimeError("找不到批处理启动器：%s" % BAT)
    if not os.path.isfile(VBS):
        with open(VBS, "w", encoding="utf-8", newline="") as fh:
            fh.write(VBS_CONTENT)
    return VBS


def load_config():
    try:
        with open(CONFIG, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise RuntimeError("读取配置失败：%s" % exc)
    return data if isinstance(data, dict) else {}


def config_tasks(data):
    """返回配置中的任务；旧配置没有 tasks 时按顶层字段生成默认任务。"""
    raw = data.get("tasks")
    if isinstance(raw, list) and raw:
        tasks = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                raise RuntimeError("第 %d 个任务格式不正确" % (index + 1))
            task_id = str(item.get("id") or "").strip().lower()
            if not TASK_ID_RE.match(task_id):
                raise RuntimeError("任务 id 不合法：%s" % task_id)
            schedule = item.get("schedule") if isinstance(item.get("schedule"), dict) else data.get("schedule")
            tasks.append({
                "id": task_id,
                "name": str(item.get("name") or task_id),
                "enabled": item.get("enabled", True) is not False,
                "schedule": schedule or {},
            })
        if tasks:
            return tasks
    return [{
        "id": "default",
        "name": "默认任务",
        "enabled": True,
        "schedule": data.get("schedule") or {},
    }]


def normalize_schedule(schedule):
    mode = str((schedule or {}).get("mode") or "interval")
    if mode == "daily":
        times = schedule.get("times") or []
        cleaned = []
        for item in times:
            text = str(item or "").strip()
            if re.match(r"^\d{2}:\d{2}$", text) and text not in cleaned:
                cleaned.append(text)
        if not cleaned:
            raise RuntimeError("daily 模式至少需要一个 HH:MM 时间点")
        return {"mode": "daily", "times": sorted(cleaned)}
    interval = int(schedule.get("intervalMinutes") or 10)
    start = str(schedule.get("startTime") or "08:00")
    end = str(schedule.get("endTime") or "21:00")
    if interval < 1 or interval > 1440:
        raise RuntimeError("intervalMinutes 超出范围")
    return {"mode": "interval", "intervalMinutes": interval, "startTime": start, "endTime": end}


def user_sid():
    try:
        out = subprocess.check_output(["whoami", "/user"], text=True, encoding="mbcs", errors="ignore")
        return out.strip().split()[-1]
    except Exception:
        return ""


def _trigger_interval(start, end, interval):
    start_dt = datetime.strptime(start, "%H:%M")
    end_dt = datetime.strptime(end, "%H:%M")
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    total_minutes = int((end_dt - start_dt).total_seconds() // 60)
    duration_xml = ("PT%dH%dM" % (total_minutes // 60, total_minutes % 60)
                    if total_minutes % 60 else "PT%dH" % (total_minutes // 60))
    start_boundary = datetime.now().strftime("%Y-%m-%dT") + start + ":00"
    return f'''    <CalendarTrigger>
      <StartBoundary>{start_boundary}+08:00</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT{interval}M</Interval>
        <Duration>{duration_xml}</Duration>
        <StopAtDurationEnd>true</StopAtDurationEnd>
      </Repetition>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>'''


def _trigger_daily(times):
    blocks = []
    for item in times:
        boundary = datetime.now().strftime("%Y-%m-%dT") + item + ":00"
        blocks.append(f'''    <CalendarTrigger>
      <StartBoundary>{boundary}+08:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>''')
    return "\n".join(blocks)


def task_xml(vbs, task_name, task_id, schedule):
    sid = escape(user_sid())
    schedule = normalize_schedule(schedule)
    if schedule["mode"] == "daily":
        triggers = _trigger_daily(schedule["times"])
        schedule_text = "每天 %s" % " / ".join(schedule["times"])
    else:
        triggers = _trigger_interval(schedule["startTime"], schedule["endTime"],
                                    schedule["intervalMinutes"])
        schedule_text = "%s-%s 每 %d 分钟" % (
            schedule["startTime"], schedule["endTime"], schedule["intervalMinutes"])
    principal = (
        '<Principal id="Author"><UserId>%s</UserId>'
        '<LogonType>InteractiveToken</LogonType>'
        '<RunLevel>LeastPrivilege</RunLevel></Principal>' % sid
    )
    arguments = '//B "%s" --task %s' % (escape(vbs, {'"': "&quot;"}), escape(task_id))
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>WMS 定时下载：{escape(task_name)}（{escape(schedule_text)}）</Description></RegistrationInfo>
  <Triggers>
{triggers}
  </Triggers>
  <Principals>{principal}</Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>wscript.exe</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{escape(os.path.dirname(vbs))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
'''


def install_one(task, dry_run=False):
    task_id = task["id"]
    task_name = TASK_PREFIX + task_id
    if not task.get("enabled", True):
        if not dry_run and task_name in list_task_names():
            run_schtasks(["/Delete", "/TN", task_name, "/F"])
        print("已停用任务：%s" % task_name)
        return 0
    vbs = ensure_launcher()
    xml = task_xml(vbs, task["name"], task_id, task["schedule"])
    if dry_run:
        print("[dry-run] 任务 %s（%s）" % (task_name, task["name"]))
        print(xml)
        return 0
    fd, xml_path = tempfile.mkstemp(prefix="wms_task_", suffix=".xml", dir=ROOT)
    os.close(fd)
    try:
        with open(xml_path, "w", encoding="utf-16", newline="\r\n") as fh:
            fh.write(xml)
        result = run_schtasks(["/Create", "/TN", task_name, "/XML", xml_path, "/F"])
        if result == 0:
            print("已安装任务：%s（%s）" % (task_name, task["name"]))
        else:
            print("[task %s] schtasks 退出码 %s（任务名 %s）" % (task_id, result, task_name))
            print("提示：若上面是「拒绝访问」，说明当前进程没有写计划任务库的权限"
                  "（进程完整性级别为 Low，或未以管理员身份运行）；"
                  "请以管理员身份运行「启动看板.bat」后重试。")
        return result
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass


def list_task_names():
    try:
        proc = subprocess.run(["schtasks", "/Query", "/FO", "CSV", "/NH"], capture_output=True)
    except OSError:
        return []
    text = decode_output(proc.stdout)
    names = []
    for row in csv.reader(text.splitlines()):
        if not row:
            continue
        name = row[0].strip().lstrip("\\")
        if name.startswith(TASK_PREFIX) or name == LEGACY_TASK:
            names.append(name)
    return names


def remove_task(name):
    if name not in list_task_names():
        print("任务不存在，跳过：%s" % name)
        return 0
    result = run_schtasks(["/Delete", "/TN", name, "/F"])
    if result == 0:
        print("已删除任务：%s" % name)
    return result


def cleanup_orphans(keep):
    for name in list_task_names():
        if name not in keep:
            remove_task(name)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--task", default="")
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--remove-all", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="只打印任务 XML，不调用 schtasks")
    args = parser.parse_args()
    ensure_utf8_stdio()

    if args.remove_all:
        names = list_task_names()
        if not names:
            print("没有需要删除的 WMS 定时任务")
            return 0
        if args.dry_run:
            for name in names:
                print("[dry-run] 将删除任务：%s" % name)
            return 0
        failed = 0
        for name in names:
            if remove_task(name) != 0:
                failed += 1
        return 1 if failed else 0

    if args.remove:
        task_id = (args.task or "").strip().lower()
        if task_id.startswith(TASK_PREFIX.lower()):
            task_id = task_id[len(TASK_PREFIX):]
        if not task_id:
            print("--remove 需要配合 --task <id>")
            return 2
        return remove_task(TASK_PREFIX + task_id)

    if args.all:
        data = load_config()
        tasks = config_tasks(data)
        failed = 0
        for task in tasks:
            try:
                code = install_one(task, dry_run=args.dry_run)
            except RuntimeError as exc:
                print("任务 %s 安装失败：%s" % (task["id"], exc))
                code = 1
            if code != 0:
                failed += 1
        if failed:
            print("有 %d 个任务安装失败，已保留现有任务，未清理旧任务" % failed)
            return 1
        if args.dry_run:
            print("dry-run：未调用 schtasks，未清理旧任务")
            return 0
        keep = {TASK_PREFIX + task["id"] for task in tasks if task.get("enabled", True)}
        cleanup_orphans(keep)
        print("全部任务已安装完成")
        return 0

    data = load_config()
    task_id = (args.task or "").strip().lower()
    if task_id.startswith(TASK_PREFIX.lower()):
        task_id = task_id[len(TASK_PREFIX):]
    if not task_id:
        task_id = "default"
    task = {
        "id": task_id,
        "name": "默认任务" if task_id == "default" else task_id,
        "enabled": True,
        "schedule": data.get("schedule") or {},
    }
    code = install_one(task, dry_run=args.dry_run)
    if code == 0 and not args.dry_run:
        print("手动测试：schtasks /Run /TN \"%s\"" % (TASK_PREFIX + task_id))
    return code


if __name__ == "__main__":
    sys.exit(main())
