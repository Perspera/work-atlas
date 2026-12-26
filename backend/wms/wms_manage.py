# -*- coding: utf-8 -*-
"""WMS 自动下载：配置、定时任务、立即运行、状态与日志。"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import csv
from datetime import datetime, timedelta

from backend import paths
from backend.collect import ingest as legacy_ingest
from backend.wms import ingest_token

BASE_DIR = paths.BASE_DIR
AUTO_DIR = paths.WMS_TOOLS_DIR
CONFIG_PATH = os.path.join(AUTO_DIR, "wms.config.json")
BACKUP_PATH = CONFIG_PATH + ".bak"
LOG_DIR = os.path.join(AUTO_DIR, "logs")
RUN_LOG = os.path.join(LOG_DIR, "run.log")
TASK_LOG = os.path.join(LOG_DIR, "task.log")
STATUS_PATH = os.path.join(LOG_DIR, "ui-run-status.json")
LOCK_PATH = os.path.join(AUTO_DIR, ".wms_download.lock")
BAT_PATH = os.path.join(AUTO_DIR, "run_wms_download.bat")
VBS_PATH = os.path.join(AUTO_DIR, "run_wms_download.vbs")
TASK_PREFIX = "WMS-Download-"
LEGACY_TASK_NAME = "WMS-Daily-Download"
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_TASKS = 20
WMS_SCHEMA = 2
DATE_MODES = ("today", "yesterday", "fixed", "relative", "range")
MAX_RANGE_DAYS = 30
INSTALL_LOG = os.path.join(LOG_DIR, "install.log")
DEFAULT_NODE = r"F:\APP\dev_env\Node.js\node.exe"
DEFAULT_CHROME = os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")
PYTHON = sys.executable

_LOCK = threading.Lock()
_CURRENT = None
_PROCESS_FLAGS = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW


class WmsError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _decode_output(raw):
    """子进程原始字节 → 文本。

    不要用 subprocess 的 text=True：它永远按 locale 解码（中文 Windows 是
    GBK），而本服务常带 PYTHONIOENCODING=utf-8 运行（PyCharm 的 pydev
    sitecustomize 会注入），Python 子进程便按 UTF-8 输出。两侧编码不一致时
    读线程抛 UnicodeDecodeError，又被 Python 3.9 的
    subprocess._communicate 掩盖成 "IndexError: list index out of range"
    （2026-11-14 /api/wms-download/schedule 500 的根因）。
    """
    if not raw:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", "mbcs"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _python_env():
    """Python 子进程固定按 UTF-8 写 stdout/stderr，父进程才能稳定解码。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_capture(args, timeout=60, cwd=None, env=None):
    """执行外部命令，返回 (returncode, stdout 文本, stderr 文本)。"""
    try:
        proc = subprocess.run(
            args, cwd=cwd, capture_output=True, timeout=timeout, env=env,
            creationflags=_PROCESS_FLAGS,
        )
    except subprocess.TimeoutExpired:
        raise WmsError("命令执行超时（%s 秒）：%s" % (timeout, args[0]), 500)
    except OSError as exc:
        raise WmsError("无法执行命令 %s：%s" % (args[0], exc), 500)
    return proc.returncode, _decode_output(proc.stdout), _decode_output(proc.stderr)


def _read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def load_config():
    config = _read_json(CONFIG_PATH)
    if not isinstance(config, dict):
        raise WmsError("WMS 配置文件不存在或不是合法 JSON：%s" % CONFIG_PATH, 500)
    return config


def _valid_time(value):
    return bool(re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", str(value or "")))


def _minutes(value):
    h, m = str(value).split(":")
    return int(h) * 60 + int(m)


def _validate_schedule(schedule):
    if not isinstance(schedule, dict):
        raise WmsError("schedule 必须是对象")
    mode = schedule.get("mode") or "interval"
    if mode == "daily":
        times = schedule.get("times")
        if isinstance(times, str):
            times = [x.strip() for x in times.split(",") if x.strip()]
        if not isinstance(times, list) or not times or len(times) > 10:
            raise WmsError("每天执行时间需要 1–10 个 HH:MM")
        clean = []
        for item in times:
            item = str(item).strip()
            if not _valid_time(item):
                raise WmsError("时间格式不正确：%s（应为 HH:MM）" % item)
            if item not in clean:
                clean.append(item)
        clean.sort()
        schedule["mode"] = "daily"
        schedule["times"] = clean
        return schedule
    if mode != "interval":
        raise WmsError("schedule.mode 只能是 daily 或 interval")
    try:
        interval = int(schedule.get("intervalMinutes") or 0)
    except (TypeError, ValueError):
        interval = 0
    if interval < 1 or interval > 1440:
        raise WmsError("间隔分钟必须在 1–1440 之间")
    start = str(schedule.get("startTime") or "")
    end = str(schedule.get("endTime") or "")
    if not _valid_time(start) or not _valid_time(end):
        raise WmsError("开始/结束时间格式应为 HH:MM")
    if _minutes(end) <= _minutes(start):
        raise WmsError("结束时间必须晚于开始时间")
    schedule["mode"] = "interval"
    schedule["intervalMinutes"] = interval
    schedule["startTime"] = start
    schedule["endTime"] = end
    return schedule


def _valid_date(value):
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", str(value or "")))


def _clean_range(payload, fallback, name):
    """区间模式：开始/结束都按「相对今天的天数」；只允许 -30..30 且 start<=end。"""
    raw_start = payload.get("rangeStartDays")
    raw_end = payload.get("rangeEndDays")
    if raw_start is None:
        raw_start = fallback.get("rangeStartDays")
    if raw_end is None:
        raw_end = fallback.get("rangeEndDays")
    if raw_start is None and raw_end is None:
        return None, None
    try:
        start = int(raw_start if raw_start is not None else -3)
        end = int(raw_end if raw_end is not None else 0)
    except (TypeError, ValueError):
        raise WmsError("任务「%s」的区间天数必须是整数" % name)
    if not -MAX_RANGE_DAYS <= start <= MAX_RANGE_DAYS or not -MAX_RANGE_DAYS <= end <= MAX_RANGE_DAYS:
        raise WmsError("任务「%s」的区间天数需在 -%d 到 %d 之间" % (name, MAX_RANGE_DAYS, MAX_RANGE_DAYS))
    if start > end:
        raise WmsError("任务「%s」的区间开始不能晚于结束" % name)
    return start, end


def _clean_prefix(value):
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(value or "")).strip()
    return text[:20]


def _effective_page(config, task):
    """任务页面配置 = 全局默认 + 任务覆盖；query/validation 只做一层浅合并。"""
    base = {
        "menuItemText": str(config.get("menuItemText") or "").strip(),
        "query": dict(config.get("query") or {}) if isinstance(config.get("query"), dict) else {},
        "validation": dict(config.get("validation") or {}) if isinstance(config.get("validation"), dict) else {},
        "preSteps": list(config.get("preSteps") or []) if isinstance(config.get("preSteps"), list) else [],
    }
    if config.get("queryUrl"):
        base["queryUrl"] = str(config.get("queryUrl"))
    page = task.get("page") if isinstance(task.get("page"), dict) else {}
    for key in ("query", "validation"):
        extra = page.get(key)
        if isinstance(extra, dict):
            base[key].update(extra)
    if isinstance(page.get("preSteps"), list):
        base["preSteps"] = list(page["preSteps"])
    if page.get("queryUrl"):
        base["queryUrl"] = str(page["queryUrl"])
    if page.get("menuItemText"):
        base["menuItemText"] = str(page["menuItemText"]).strip()
    return base


def _validate_task(task, config, index=0):
    if not isinstance(task, dict):
        raise WmsError("第 %d 个任务格式不正确" % (index + 1))
    task_id = str(task.get("id") or "").strip().lower()
    if not TASK_ID_RE.match(task_id):
        raise WmsError("任务 id 只能包含小写字母、数字、下划线或短横线（1–32 位）：%s" % task_id)
    name = str(task.get("name") or "").strip()[:40] or ("任务 %d" % (index + 1))
    date_mode = str(task.get("dateMode") or config.get("dateMode") or "today")
    if date_mode not in DATE_MODES:
        raise WmsError("任务「%s」的查询日期方式不正确" % name)
    fixed = str(task.get("fixedDate") or config.get("fixedDate") or "").strip()
    if date_mode == "fixed" and not _valid_date(fixed):
        raise WmsError("任务「%s」固定日期格式应为 YYYY-MM-DD" % name)
    relative_days = task.get("relativeDays", config.get("relativeDays", 0))
    try:
        relative_days = int(relative_days)
    except (TypeError, ValueError):
        raise WmsError("任务「%s」的 relativeDays 必须是整数" % name)
    if not -365 <= relative_days <= 365:
        raise WmsError("任务「%s」的 relativeDays 超出范围" % name)
    range_start, range_end = _clean_range(task, config, name)
    page = task.get("page") if isinstance(task.get("page"), dict) else {}
    menu = str(page.get("menuItemText") or config.get("menuItemText") or "").strip()
    query_url = str(page.get("queryUrl") or "").strip()
    if not menu and not query_url:
        raise WmsError("任务「%s」缺少页面菜单文字或页面地址" % name)
    if query_url and not re.match(r"^https?://", query_url, re.I):
        raise WmsError("任务「%s」的页面地址必须以 http:// 或 https:// 开头" % name)
    if page.get("query") is not None and not isinstance(page.get("query"), dict):
        raise WmsError("任务「%s」的页面查询配置必须是对象" % name)
    if page.get("validation") is not None and not isinstance(page.get("validation"), dict):
        raise WmsError("任务「%s」的表头校验配置必须是对象" % name)
    if page.get("preSteps") is not None and not isinstance(page.get("preSteps"), list):
        raise WmsError("任务「%s」的页面预处理步骤必须是数组" % name)
    cleaned_page = {}
    if page.get("menuItemText"):
        cleaned_page["menuItemText"] = menu
    if isinstance(page.get("query"), dict):
        cleaned_page["query"] = page["query"]
    if isinstance(page.get("validation"), dict):
        cleaned_page["validation"] = page["validation"]
    if isinstance(page.get("preSteps"), list):
        cleaned_page["preSteps"] = page["preSteps"]
    if query_url:
        cleaned_page["queryUrl"] = query_url
    return {
        "id": task_id,
        "name": name,
        "enabled": bool(task.get("enabled", True)),
        "namePrefix": _clean_prefix(task.get("namePrefix")),
        "page": cleaned_page,
        "dateMode": date_mode,
        "fixedDate": fixed,
        "relativeDays": relative_days,
        "rangeStartDays": range_start,
        "rangeEndDays": range_end,
        "schedule": _validate_schedule(task.get("schedule") or config.get("schedule")),
    }


def _normalize_task_list(items, config):
    if not isinstance(items, list) or not items:
        raise WmsError("至少需要配置一个下载任务")
    if len(items) > MAX_TASKS:
        raise WmsError("下载任务不能超过 %d 个" % MAX_TASKS)
    tasks = []
    seen = set()
    for index, item in enumerate(items):
        task = _validate_task(item, config, index)
        if task["id"] in seen:
            raise WmsError("任务 id 重复：%s" % task["id"])
        seen.add(task["id"])
        tasks.append(task)
    return tasks


def resolve_tasks(config):
    """返回当前配置的任务列表；旧配置没有 tasks 时生成一个 default 任务。"""
    raw = config.get("tasks")
    if isinstance(raw, list) and raw:
        return _normalize_task_list(raw, config)
    return [_validate_task({
        "id": "default",
        "name": "默认任务",
        "enabled": True,
        "page": {},
        "dateMode": config.get("dateMode") or "today",
        "fixedDate": config.get("fixedDate") or "",
        "relativeDays": config.get("relativeDays") or 0,
        "rangeStartDays": config.get("rangeStartDays"),
        "rangeEndDays": config.get("rangeEndDays"),
        "schedule": config.get("schedule"),
    }, config)]


def task_name(task_id):
    return TASK_PREFIX + str(task_id)


def find_task(tasks, task_id):
    task_id = str(task_id or "").strip().lower()
    for task in tasks:
        if task["id"] == task_id:
            return task
    return None


def _public_task(config, task):
    page = _effective_page(config, task)
    return {
        "id": task["id"],
        "name": task["name"],
        "enabled": bool(task.get("enabled", True)),
        "namePrefix": task.get("namePrefix") or "",
        "page": page,
        "dateMode": task["dateMode"],
        "fixedDate": task["fixedDate"],
        "relativeDays": task["relativeDays"],
        "rangeStartDays": task.get("rangeStartDays"),
        "rangeEndDays": task.get("rangeEndDays"),
        "schedule": dict(task["schedule"]),
        "taskName": task_name(task["id"]),
    }


def _list_task_names():
    if os.name != "nt":
        return []
    try:
        code, out, _err = _run_capture(["schtasks", "/Query", "/FO", "CSV", "/NH"], timeout=20)
    except WmsError:
        return []
    if code != 0:
        return []
    names = []
    for row in csv.reader(out.splitlines()):
        if not row:
            continue
        name = row[0].strip().lstrip("\\")
        if name.startswith(TASK_PREFIX) or name == LEGACY_TASK_NAME:
            names.append(name)
    return names


def save_config(payload):
    """只更新 UI 白名单字段，保留选择器/登录/validation 等高级配置。"""
    if not isinstance(payload, dict):
        raise WmsError("配置格式不正确")
    config = load_config()
    url = str(payload.get("url") or config.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise WmsError("WMS 地址必须以 http:// 或 https:// 开头")
    date_mode = str(payload.get("dateMode") or config.get("dateMode") or "today")
    if date_mode not in DATE_MODES:
        raise WmsError("查询日期方式不正确")
    fixed = str(payload.get("fixedDate") or config.get("fixedDate") or "").strip()
    relative_days = payload.get("relativeDays", config.get("relativeDays", 0))
    try:
        relative_days = int(relative_days)
    except (TypeError, ValueError):
        raise WmsError("relativeDays 必须是整数")
    if not -365 <= relative_days <= 365:
        raise WmsError("relativeDays 超出范围")
    if date_mode == "fixed" and not _valid_date(fixed):
        raise WmsError("固定日期格式应为 YYYY-MM-DD")
    range_start, range_end = _clean_range(payload, config, "当前配置")
    deliver = str(payload.get("deliverDir") or config.get("deliverDir") or "").strip()
    if not deliver or "\x00" in deliver or not os.path.isabs(deliver):
        raise WmsError("下载目录必须是绝对路径（例如 Z:\\\\单据登记\\\\测试）")
    schedule = payload.get("schedule") if isinstance(payload.get("schedule"), dict) else config.get("schedule")
    schedule = _validate_schedule(schedule)

    config["url"] = url
    config["dateMode"] = date_mode
    config["fixedDate"] = fixed
    config["relativeDays"] = relative_days
    if range_start is not None:
        config["rangeStartDays"] = range_start
        config["rangeEndDays"] = range_end
    config["deliverDir"] = deliver
    config["schedule"] = schedule
    if "headless" in payload:
        config["headless"] = bool(payload["headless"])

    if isinstance(payload.get("tasks"), list):
        tasks = _normalize_task_list(payload["tasks"], config)
    elif isinstance(config.get("tasks"), list) and config["tasks"]:
        tasks = _normalize_task_list(config["tasks"], config)
        # 旧客户端只改顶层日期/时间：同步到第一个任务，避免两套配置漂移
        tasks[0]["dateMode"] = date_mode
        tasks[0]["fixedDate"] = fixed
        tasks[0]["relativeDays"] = relative_days
        if range_start is not None:
            tasks[0]["rangeStartDays"] = range_start
            tasks[0]["rangeEndDays"] = range_end
        tasks[0]["schedule"] = schedule
    else:
        tasks = []
    if tasks:
        config["tasks"] = tasks
        first = tasks[0]
        config["dateMode"] = first["dateMode"]
        config["fixedDate"] = first["fixedDate"]
        config["relativeDays"] = first["relativeDays"]
        if first.get("rangeStartDays") is not None:
            config["rangeStartDays"] = first["rangeStartDays"]
            config["rangeEndDays"] = first["rangeEndDays"]
        config["schedule"] = first["schedule"]

    os.makedirs(AUTO_DIR, exist_ok=True)
    try:
        if os.path.isfile(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as src, open(BACKUP_PATH, "w", encoding="utf-8", newline="\n") as dst:
                dst.write(src.read())
    except OSError:
        pass
    _write_json(CONFIG_PATH, config)
    return config


def _public_sync(config):
    """服务器同步配置对外只读展示，不回传 scp/ssh 绝对路径与令牌。"""
    sync = config.get("serverSync") or {}
    if not isinstance(sync, dict):
        return {"enabled": False, "transport": "http", "url": "", "target": "", "remoteDir": ""}
    transport = str(sync.get("transport") or "http").strip().lower()
    target = str(sync.get("target") or "").strip()
    remote = str(sync.get("remoteDir") or "").strip()
    url = str(sync.get("url") or "").strip()
    if transport == "scp":
        enabled = bool(target and remote)
    else:
        enabled = bool(url)
    return {
        "enabled": enabled,
        "transport": transport,
        "url": url,
        "target": target,
        "remoteDir": remote,
        "required": sync.get("required") is not False,
    }


def public_config(config):
    schedule = dict(config.get("schedule") or {})
    tasks = resolve_tasks(config)
    return {
        "schema": WMS_SCHEMA,
        "url": config.get("url") or "",
        "dateMode": config.get("dateMode") or "today",
        "fixedDate": config.get("fixedDate") or "",
        "relativeDays": config.get("relativeDays") or 0,
        "rangeStartDays": config.get("rangeStartDays"),
        "rangeEndDays": config.get("rangeEndDays"),
        "deliverDir": config.get("deliverDir") or "",
        "headless": bool(config.get("headless", True)),
        "schedule": schedule,
        "tasks": [_public_task(config, task) for task in tasks],
        "serverSync": _public_sync(config),
        "loginMode": "aTrust SSO / 复用已登录会话" if (config.get("login") or {}).get("skip") else "账号密码",
    }


def _task_xml(name):
    try:
        result = subprocess.run(
            ["schtasks", "/Query", "/TN", name, "/XML"],
            capture_output=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout
    for encoding in ("mbcs", "utf-8"):
        try:
            text = raw.decode(encoding)
            return text
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("mbcs", errors="ignore")


def _task_info(name):
    if os.name != "nt":
        return {}
    safe = str(name or "").replace("'", "''")
    try:
        code, out, _err = _run_capture(
            ["powershell", "-NoProfile", "-Command",
             "Get-ScheduledTaskInfo -TaskName '%s' | Select-Object LastRunTime,LastTaskResult,NextRunTime | ConvertTo-Json -Compress" % safe],
            timeout=15,
        )
        if code != 0 or not out.strip():
            return {}
        data = json.loads(out.strip())
        return data if isinstance(data, dict) else {}
    except (WmsError, ValueError):
        return {}


def _fmt_ps_date(value):
    value = str(value or "")
    match = re.match(r"^/Date\((\d+)\)/$", value)
    if match:
        try:
            return datetime.fromtimestamp(int(match.group(1)) / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError):
            return value
    return value


def _one_task_status(config, task):
    name = task_name(task["id"])
    xml = _task_xml(name)
    info = _task_info(name)
    out = {
        "id": task["id"],
        "name": task["name"],
        "taskName": name,
        "installed": bool(xml),
        "enabled": False,
        "nextRun": None,
        "launcher": os.path.isfile(VBS_PATH),
        "bat": os.path.isfile(BAT_PATH),
    }
    if info:
        out["lastRun"] = _fmt_ps_date(info.get("LastRunTime"))
        out["lastResult"] = info.get("LastTaskResult")
    if xml:
        out["enabled"] = "<Enabled>false</Enabled>" not in xml
    out["needs_reinstall"] = bool(out["installed"] and (not out["launcher"] or not out["bat"]))
    if out["enabled"] and task.get("enabled", True):
        out["nextRun"] = next_run(task)
    return out


def task_status(config=None):
    config = config or load_config()
    tasks = resolve_tasks(config)
    task_states = [_one_task_status(config, task) for task in tasks]
    installed = [item for item in task_states if item["installed"]]
    enabled = [item for item in installed if item["enabled"] and next(
        (task for task in tasks if task["id"] == item["id"]), {}
    ).get("enabled", True)]
    next_runs = sorted(item["nextRun"] for item in enabled if item.get("nextRun"))
    last_runs = sorted(
        ((item.get("lastRun") or "", item) for item in task_states if item.get("lastRun")),
        key=lambda pair: pair[0], reverse=True,
    )
    out = {
        "installed": bool(installed),
        "enabled": bool(enabled),
        "nextRun": next_runs[0] if next_runs else None,
        "launcher": os.path.isfile(VBS_PATH),
        "bat": os.path.isfile(BAT_PATH),
        "tasks": task_states,
        "legacy": bool(_task_xml(LEGACY_TASK_NAME)),
        "needs_reinstall": any(item["needs_reinstall"] for item in task_states),
    }
    if last_runs:
        out["lastRun"] = last_runs[0][1].get("lastRun")
        out["lastResult"] = last_runs[0][1].get("lastResult")
    return out


def next_run(config):
    schedule = config.get("schedule") or {}
    now = datetime.now()
    if (schedule.get("mode") or "interval") == "daily":
        times = schedule.get("times") or []
        candidates = []
        for item in times:
            if not _valid_time(item):
                continue
            h, m = [int(x) for x in item.split(":")]
            candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            candidates.append(candidate)
        return min(candidates).strftime("%Y-%m-%d %H:%M") if candidates else None
    start = schedule.get("startTime") or "08:00"
    end = schedule.get("endTime") or "21:00"
    try:
        interval = max(1, int(schedule.get("intervalMinutes") or 10))
        sh, sm = [int(x) for x in start.split(":")]
        eh, em = [int(x) for x in end.split(":")]
    except (TypeError, ValueError):
        return None
    today_start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    today_end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if now < today_start:
        return today_start.strftime("%Y-%m-%d %H:%M")
    if now <= today_end:
        elapsed = int((now - today_start).total_seconds() // 60)
        nxt = today_start + timedelta(minutes=(elapsed // interval + 1) * interval)
        if nxt <= today_end:
            return nxt.strftime("%Y-%m-%d %H:%M")
    tomorrow = today_start + timedelta(days=1)
    return tomorrow.strftime("%Y-%m-%d %H:%M")


def _read_tail(path, lines):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            data = fh.read().splitlines()
        return data[-max(1, int(lines)):]
    except OSError:
        return []


def last_log_summary():
    lines = _read_tail(RUN_LOG, 200)
    summary = None
    for line in reversed(lines):
        if "完成：" in line or "失败：" in line:
            summary = line
            break
    return summary, lines


def latest_delivery(conn):
    try:
        row = conn.execute(
            "SELECT name, rows, imported_at, status FROM source_files "
            "ORDER BY imported_at DESC, id DESC LIMIT 1"
        ).fetchone()
        archive = conn.execute(
            "SELECT name, rows, archived_at AS updated_at FROM outbound_archive_snapshots "
            "ORDER BY biz_date DESC, archived_at DESC LIMIT 1"
        ).fetchone()
        return {
            "file": dict(row) if row else None,
            "archive": dict(archive) if archive else None,
        }
    except Exception:
        return {"file": None, "archive": None}


def _win_pid_alive(pid):
    """Windows 上判断进程是否还在跑（OpenProcess + GetExitCodeProcess）。

    不能用 os.kill(pid, 0)：Windows 的 os.kill 只有「终止进程」一条路，
    sig=0 会直接 TerminateProcess 失败抛 WinError 87，且异常以 SystemError
    逃出 except，2026-11-17 的「立即下载」500 就是这么来的。
    """
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:  # noqa: BLE001
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    ERROR_ACCESS_DENIED = 5
    STILL_ACTIVE = 259
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        # 拿不到句柄多半是进程已退出；拒绝访问说明进程还在（只是权限更高）
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid):
    """进程是否存活。任何异常都按「不存活」处理，绝不往外抛。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            return _win_pid_alive(pid)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _write_status(data):
    os.makedirs(LOG_DIR, exist_ok=True)
    _write_json(STATUS_PATH, data)


def run_status():
    global _CURRENT
    with _LOCK:
        current = _CURRENT
    if current and current.get("proc") is not None:
        proc = current["proc"]
        code = proc.poll()
        if code is None:
            data = dict(current.get("status") or {})
            data.update({
                "running": True,
                "pid": proc.pid,
                "startedAt": current.get("startedAt"),
                "log": current.get("log"),
            })
            return data
        data = dict(current.get("status") or {})
        data.update({"running": False, "exitCode": code, "finishedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        _write_status(data)
        with _LOCK:
            _CURRENT = None
        return data
    data = _read_json(STATUS_PATH, {}) or {}
    if data.get("running") and not _pid_alive(data.get("pid")):
        data["running"] = False
        data["stale"] = True
        _write_status(data)
    return data


def _node_path(config):
    path = config.get("nodePath") or DEFAULT_NODE
    if os.path.isfile(path):
        return path
    return "node"


def _busy_message(pid=None):
    """有下载在跑时的提示：带上任务名和开始时间，用户才知道该等多久。"""
    data = _read_json(STATUS_PATH, {}) or {}
    task_id = str(data.get("taskId") or "")
    label = ""
    if task_id:
        try:
            task = find_task(resolve_tasks(load_config()), task_id)
        except Exception:  # noqa: BLE001 - 提示文案不能因为读配置失败而再抛错
            task = None
        if task:
            label = task.get("name") or ""
        if not label:
            label = data.get("taskName") or task_name(task_id)
    started = data.get("startedAt") or ""
    tail = "请等它结束后再点「立即下载」"
    if label and started:
        return "「%s」正在下载（%s 开始），%s" % (label, started, tail)
    if label:
        return "「%s」正在下载，%s" % (label, tail)
    return "已有 WMS 下载在运行（pid %s），%s" % (pid or "?", tail)


def start_run(date=None, task_id=None):
    global _CURRENT
    if os.name != "nt":
        raise WmsError("WMS 下载只能在本机（Windows 下载机）执行", 400)
    with _LOCK:
        if _CURRENT and _CURRENT.get("proc") is not None and _CURRENT["proc"].poll() is None:
            raise WmsError(_busy_message(_CURRENT["proc"].pid), 409)
        if os.path.isfile(LOCK_PATH):
            try:
                with open(LOCK_PATH, "r", encoding="utf-8") as fh:
                    pid = int(fh.read().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and _pid_alive(pid):
                raise WmsError(_busy_message(pid), 409)
            try:
                os.remove(LOCK_PATH)
            except OSError:
                pass
        config = load_config()
        tasks = resolve_tasks(config)
        if task_id:
            task = find_task(tasks, task_id)
            if not task:
                raise WmsError("找不到下载任务：%s" % task_id, 404)
        elif len(tasks) == 1:
            task = tasks[0]
        else:
            raise WmsError("请选择要立即下载的任务", 400)
        if not task.get("enabled", True):
            raise WmsError("任务「%s」已停用，请先启用" % task["name"], 400)
        node = _node_path(config)
        script = os.path.join(AUTO_DIR, "download_wms.js")
        if not os.path.isfile(script):
            raise WmsError("找不到下载脚本：%s" % script, 500)
        if not config.get("chromePath") and not os.path.isfile(DEFAULT_CHROME):
            raise WmsError("找不到 Chrome：%s" % DEFAULT_CHROME, 500)
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = os.path.join(LOG_DIR, "ui-run-%s-%s.log" % (stamp, task["id"]))
        cmd = [node, script, "--config", CONFIG_PATH, "--task", task["id"]]
        if date:
            cmd.extend(["--date", date])
        with open(log_path, "w", encoding="utf-8", buffering=1) as fh:
            proc = subprocess.Popen(
                cmd, cwd=AUTO_DIR, stdout=fh, stderr=subprocess.STDOUT,
                creationflags=_PROCESS_FLAGS,
            )
        started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status = {
            "running": True, "pid": proc.pid, "startedAt": started, "log": log_path,
            "date": date or "", "taskId": task["id"], "taskName": task_name(task["id"]),
        }
        _CURRENT = {"proc": proc, "startedAt": started, "log": log_path, "status": status}
        _write_status(status)

        def wait_proc():
            global _CURRENT
            code = proc.wait()
            finished = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with _LOCK:
                data = dict(status)
                data.update({"running": False, "exitCode": code, "finishedAt": finished})
                _CURRENT = None
            _write_status(data)

        threading.Thread(target=wait_proc, name="wms-run-wait", daemon=True).start()
        return {
            "started": True, "pid": proc.pid, "startedAt": started, "log": log_path,
            "taskId": task["id"], "taskName": task_name(task["id"]),
        }


def stop_run():
    global _CURRENT
    with _LOCK:
        current = _CURRENT
    if not current or not current.get("proc"):
        raise WmsError("当前没有运行中的 WMS 下载", 409)
    proc = current["proc"]
    if proc.poll() is not None:
        return run_status()
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    return run_status()


def logs(tail=200):
    tail = max(1, min(1000, int(tail or 200)))
    summary, run_lines = last_log_summary()
    return {
        "run": "\n".join(run_lines[-tail:]),
        "task": "\n".join(_read_tail(TASK_LOG, tail)),
        "summary": summary,
    }


def sync_now():
    """把交付目录里的最新文件补传到服务器数据源目录（不启动浏览器）。"""
    if os.name != "nt":
        raise WmsError("服务器同步只能在本机（Windows 下载机）执行", 400)
    config = load_config()
    public = _public_sync(config)
    if not public.get("enabled"):
        raise WmsError("未配置服务器同步（wms.config.json 的 serverSync.url 或 target/remoteDir）", 400)
    node = _node_path(config)
    script = os.path.join(AUTO_DIR, "sync_to_server.js")
    if not os.path.isfile(script):
        raise WmsError("找不到同步脚本：%s" % script, 500)
    os.makedirs(LOG_DIR, exist_ok=True)
    proc = subprocess.run(
        [node, script, "--config", CONFIG_PATH],
        cwd=AUTO_DIR, capture_output=True, text=True, timeout=300,
        encoding="utf-8", errors="replace",
        creationflags=_PROCESS_FLAGS,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise WmsError("同步失败：%s" % (output.strip()[-800:] or "退出码 %s" % proc.returncode), 500)
    return {"ok": True, "output": output.strip()[-4000:]}


def state(conn, tail=200):
    config = load_config()
    status = run_status()
    summary, _ = last_log_summary()
    task = task_status(config)
    if not task.get("enabled"):
        task["nextRun"] = None
    return {
        "config": public_config(config),
        "task": task,
        "host": {"windows": os.name == "nt"},
        "ingest": ingest_token.status(conn),
        "lastRun": status,
        "lastSummary": summary,
        "latest": latest_delivery(conn),
        "logs": logs(tail),
        "legacyBlocked": bool(legacy_ingest.legacy_wms_blocked(conn)),
    }


def _write_install_log(action, command, code, out, err):
    """把定时任务安装器的完整输出留档，安装失败时前端能指到具体日志。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(INSTALL_LOG, "a", encoding="utf-8") as fh:
            fh.write("=" * 72 + "\n")
            fh.write("[%s] action=%s exit=%s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), action, code))
            fh.write("command=%s\n" % " ".join(str(part) for part in command))
            if out:
                fh.write("--- stdout ---\n%s\n" % out.rstrip())
            if err:
                fh.write("--- stderr ---\n%s\n" % err.rstrip())
            fh.write("\n")
    except OSError:
        pass


DENIED_WORDS = ("拒绝访问", "Access is denied", "Access denied", "无法访问")


def _permission_hint(text):
    """schtasks 报「拒绝访问」时补一句可执行的指引。

    2026-11-17 的根因就是权限：D:\\projects 整棵树被打了 Low 完整性标签，
    .venv 里的 python 因此以 Low 完整性启动，写不了 C:\\Windows\\System32\\Tasks，
    schtasks /Create 一律「拒绝访问」。提示里点出这条路径，避免下次再猜。
    """
    if any(word in (text or "") for word in DENIED_WORDS):
        return ("。当前看板进程没有创建计划任务的权限：请以管理员身份重新运行「启动看板.bat」，"
                "并确认进程完整性级别不是 Low（python.exe 所在的目录/文件不能带 Low 完整性标签）")
    return ""


def apply_schedule(action):
    if os.name != "nt":
        raise WmsError("定时任务只能在本机（Windows 下载机）管理", 400)
    if action == "install":
        if not os.path.isfile(os.path.join(AUTO_DIR, "install_task.py")):
            raise WmsError("找不到定时任务安装器", 500)
        command = [PYTHON, os.path.join(AUTO_DIR, "install_task.py"), "--all"]
        try:
            # 子进程按 UTF-8 输出，这里按字节捕获再显式解码，避免 GBK/UTF-8 不一致崩在读线程
            code, out, err = _run_capture(
                command, cwd=AUTO_DIR, timeout=120, env=_python_env(),
            )
        except WmsError as exc:
            _write_install_log(action, command, "error", "", str(exc))
            raise
        _write_install_log(action, command, code, out, err)
        if code != 0:
            detail = (err or out or "").strip()[-500:] or "退出码 %s" % code
            raise WmsError(
                "定时任务安装失败：%s%s（完整输出见 tools/wms_download/logs/install.log）"
                % (detail, _permission_hint(detail)),
                500,
            )
        return task_status(load_config())
    if action == "remove":
        command = [PYTHON, os.path.join(AUTO_DIR, "install_task.py"), "--remove-all"]
        try:
            code, out, err = _run_capture(
                command, cwd=AUTO_DIR, timeout=120, env=_python_env(),
            )
        except WmsError as exc:
            _write_install_log(action, command, "error", "", str(exc))
            raise
        _write_install_log(action, command, code, out, err)
        if code != 0:
            detail = (err or out or "").strip()[-500:] or "退出码 %s" % code
            raise WmsError(
                "定时任务移除失败：%s%s（完整输出见 tools/wms_download/logs/install.log）"
                % (detail, _permission_hint(detail)),
                500,
            )
        return task_status(load_config())
    raise WmsError("未知定时任务操作：%s" % action)
