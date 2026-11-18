# -*- coding: utf-8 -*-
"""WMS 数据源页配置/状态单元测试（临时目录，不碰真实配置）。"""
import json
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.wms import wms_manage  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    src = os.path.join(BASE, "tools", "wms_download", "wms.config.json")
    tmp = tempfile.mkdtemp(prefix="wms_manage_test_")
    old = (wms_manage.AUTO_DIR, wms_manage.CONFIG_PATH, wms_manage.BACKUP_PATH)
    wms_manage.AUTO_DIR = tmp
    wms_manage.CONFIG_PATH = os.path.join(tmp, "wms.config.json")
    wms_manage.BACKUP_PATH = wms_manage.CONFIG_PATH + ".bak"
    try:
        with open(src, "r", encoding="utf-8") as fh:
            original = json.load(fh)
        # 基线固定日期清空：开发机配置可能临时设了 fixedDate，否则「fixed 但日期为空
        # 应被拒绝」的断言会因 save_config 回退读取基线值而失效。
        original["fixedDate"] = ""
        baseline_ids = [task["id"] for task in (original.get("tasks") or [])]
        with open(wms_manage.CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(original, fh, ensure_ascii=False, indent=2)
        saved = wms_manage.save_config({
            "url": "https://wms.wanyouauto.com.cn/portal.do",
            "dateMode": "today",
            "fixedDate": "",
            "relativeDays": 0,
            "deliverDir": r"Z:\\单据登记\\测试",
            "schedule": {"mode": "interval", "intervalMinutes": 10, "startTime": "08:00", "endTime": "21:00"},
        })
        check("保存后保留菜单/查询/登录高级配置",
              saved.get("menuItemText") == original.get("menuItemText") and
              saved.get("query", {}).get("exportDialog") and
              saved.get("login", {}).get("skip") is True)
        check("保存 schedule", saved["schedule"]["intervalMinutes"] == 10, str(saved.get("schedule")))
        check("备份文件存在", os.path.isfile(wms_manage.BACKUP_PATH))
        public = wms_manage.public_config(saved)
        check("公开配置不包含密码/选择器",
              "query" not in public and "login" not in public and "password" not in json.dumps(public))
        check("公开配置带 schema 2", public.get("schema") == 2)
        check("公开配置返回多任务",
              len(public.get("tasks") or []) == len(baseline_ids) and
              [task["id"] for task in public["tasks"]] == baseline_ids)
        check("任务带 Windows 任务名",
              (public["tasks"][0]["taskName"] or "").startswith("WMS-Download-"))
        check("任务页面配置已合并全局选择器",
              public["tasks"][0]["page"]["query"]["dateInput"] == 'input[name="订单日期"]')
        check("公开配置不回传任务列表外的 query 顶层键", "query" not in public)

        custom = wms_manage.save_config({
            "url": "https://wms.wanyouauto.com.cn/portal.do",
            "deliverDir": r"Z:\\单据登记\\测试",
            "tasks": [
                {
                    "id": "today",
                    "name": "今日出库",
                    "enabled": True,
                    "namePrefix": "今日-",
                    "page": {
                        "menuItemText": "出库流程节点时间跟踪",
                        "query": {"search": {"text": "查询"}},
                        "validation": {"requiredHeaders": ["订单日期", "波次号"]},
                    },
                    "dateMode": "today",
                    "schedule": {"mode": "daily", "times": ["08:30", "12:00"]},
                },
                {
                    "id": "yesterday",
                    "name": "昨日出库",
                    "enabled": False,
                    "page": {"menuItemText": "出库流程节点时间跟踪"},
                    "dateMode": "yesterday",
                    "schedule": {"mode": "daily", "times": ["21:10"]},
                },
            ],
        })
        saved_tasks = custom.get("tasks") or []
        check("保存多任务", len(saved_tasks) == 2 and saved_tasks[1]["id"] == "yesterday")
        check("任务停用状态保留", saved_tasks[1]["enabled"] is False)
        check("文件名前缀保留", saved_tasks[0]["namePrefix"] == "今日-")
        check("任务级页面查询覆盖保留",
              saved_tasks[0]["page"]["query"]["search"]["text"] == "查询")
        check("任务级表头校验覆盖保留",
              saved_tasks[0]["page"]["validation"]["requiredHeaders"] == ["订单日期", "波次号"])
        check("顶层日期/时间镜像第一个任务",
              custom["dateMode"] == "today" and
              custom["schedule"]["mode"] == "daily" and
              custom["schedule"]["times"] == ["08:30", "12:00"])
        check("公开配置仍返回两个任务", len(wms_manage.public_config(custom)["tasks"]) == 2)

        three = wms_manage.save_config({
            "url": "https://wms.wanyouauto.com.cn/portal.do",
            "deliverDir": r"Z:\\单据登记\\测试",
            "tasks": [
                {
                    "id": "today",
                    "name": "今日出库",
                    "enabled": True,
                    "page": {"menuItemText": "出库流程节点时间跟踪"},
                    "dateMode": "today",
                    "schedule": {"mode": "interval", "intervalMinutes": 10, "startTime": "08:00", "endTime": "21:00"},
                },
                {
                    "id": "yesterday",
                    "name": "昨日出库",
                    "enabled": True,
                    "page": {"menuItemText": "出库流程节点时间跟踪"},
                    "dateMode": "yesterday",
                    "schedule": {"mode": "daily", "times": ["21:10"]},
                },
                {
                    "id": "task-3",
                    "name": "第三任务",
                    "enabled": True,
                    "page": {"menuItemText": "出库流程节点时间跟踪"},
                    "dateMode": "today",
                    "schedule": {"mode": "daily", "times": ["21:30"]},
                },
            ],
        })
        three_public = wms_manage.public_config(three)
        check("保存三个任务",
              [task["id"] for task in three["tasks"]] == ["today", "yesterday", "task-3"] and
              [task["id"] for task in three_public["tasks"]] == ["today", "yesterday", "task-3"])
        check("三任务时顶层镜像第一个任务",
              three["dateMode"] == "today" and
              three["schedule"]["mode"] == "interval" and
              three["schedule"]["intervalMinutes"] == 10)

        url_only = wms_manage.save_config({
            "url": "https://wms.wanyouauto.com.cn/portal.do",
            "deliverDir": r"Z:\\单据登记\\测试",
            "tasks": [{
                "id": "urlonly",
                "name": "直接打开报表",
                "page": {"queryUrl": "https://wms.wanyouauto.com.cn/report/other"},
                "dateMode": "today",
                "schedule": {"mode": "daily", "times": ["09:00"]},
            }],
        })
        url_task = wms_manage.public_config(url_only)["tasks"][0]
        check("允许只配页面地址、不配菜单文字",
              url_task["page"]["queryUrl"] == "https://wms.wanyouauto.com.cn/report/other" and
              url_task["id"] == "urlonly")

        for bad_tasks, label in (
            ([], "空任务列表"),
            ([{"id": "bad id", "name": "x", "page": {"menuItemText": "菜单"},
               "schedule": {"mode": "daily", "times": ["08:30"]}}], "非法任务 id"),
            ([{"id": "a", "name": "x", "page": {"menuItemText": "菜单"},
               "schedule": {"mode": "daily", "times": ["08:30"]}},
              {"id": "a", "name": "y", "page": {"menuItemText": "菜单"},
               "schedule": {"mode": "daily", "times": ["09:30"]}}], "重复任务 id"),
            ([{"id": "a", "name": "x",
               "page": {"menuItemText": "菜单", "queryUrl": "ftp://x"},
               "schedule": {"mode": "daily", "times": ["08:30"]}}], "非法页面地址"),
        ):
            try:
                wms_manage.save_config({
                    "url": "https://wms.wanyouauto.com.cn/portal.do",
                    "deliverDir": r"Z:\\单据登记\\测试",
                    "tasks": bad_tasks,
                })
                check("非法任务被拒：%s" % label, False)
            except wms_manage.WmsError:
                check("非法任务被拒：%s" % label, True)

        for bad in (
            {"url": "not-a-url", "dateMode": "today", "deliverDir": r"Z:\\x"},
            {"url": "https://x", "dateMode": "today", "deliverDir": "relative"},
            {"url": "https://x", "dateMode": "fixed", "fixedDate": "", "deliverDir": r"Z:\\x"},
            {"url": "https://x", "dateMode": "today", "deliverDir": r"Z:\\x",
             "schedule": {"mode": "interval", "intervalMinutes": 0, "startTime": "08:00", "endTime": "21:00"}},
            {"url": "https://x", "dateMode": "today", "deliverDir": r"Z:\\x",
             "schedule": {"mode": "daily", "times": ["25:00"]}},
        ):
            try:
                wms_manage.save_config(bad)
                check("非法配置被拒：%s" % bad, False)
            except wms_manage.WmsError:
                check("非法配置被拒：%s" % list(bad.keys()), True)
        print("")
        # ---- 区间日期（range）：今天-3 ~ 明天
        ranged = wms_manage.save_config({
            "url": "https://wms.wanyouauto.com.cn/portal.do",
            "dateMode": "range",
            "rangeStartDays": -3,
            "rangeEndDays": 1,
            "deliverDir": r"Z:\\单据登记\\测试",
        })
        check("区间模式保存", ranged.get("dateMode") == "range" and ranged.get("rangeStartDays") == -3
              and ranged.get("rangeEndDays") == 1, ranged.get("dateMode"))
        ranged_public = wms_manage.public_config(ranged)
        check("区间字段公开", ranged_public.get("rangeStartDays") == -3
              and ranged_public.get("rangeEndDays") == 1, ranged_public)
        ranged_task = (ranged.get("tasks") or [{}])[0]
        check("区间字段同步到任务", ranged_task.get("rangeStartDays") == -3
              and ranged_task.get("rangeEndDays") == 1, ranged_task)

        ranged_task_public = (ranged_public.get("tasks") or [{}])[0]
        check("任务级区间字段公开", ranged_task_public.get("rangeStartDays") == -3,
              ranged_task_public)

        try:
            wms_manage.save_config({
                "url": "https://x",
                "dateMode": "range",
                "rangeStartDays": 2,
                "rangeEndDays": -1,
                "deliverDir": r"Z:\\x",
            })
            check("区间开始晚于结束被拒", False)
        except wms_manage.WmsError:
            check("区间开始晚于结束被拒", True)

        for bad_range in (
            {"rangeStartDays": -31, "rangeEndDays": 0},
            {"rangeStartDays": 0, "rangeEndDays": 31},
            {"rangeStartDays": "abc", "rangeEndDays": 0},
        ):
            payload = {"url": "https://x", "dateMode": "range", "deliverDir": r"Z:\\x"}
            payload.update(bad_range)
            try:
                wms_manage.save_config(payload)
                check("非法区间被拒：%s" % bad_range, False)
            except wms_manage.WmsError:
                check("非法区间被拒：%s" % list(bad_range), True)

        # ---- 回归：外部命令输出编码（2026-11-14 /api/wms-download/schedule 500）
        # 服务在 PyCharm 里带 PYTHONIOENCODING=utf-8 启动时，子进程按 UTF-8 打印，
        # 而 subprocess.run(text=True) 按 GBK 解码，读线程抛 UnicodeDecodeError，
        # 又被 Python 3.9 掩盖成 IndexError。这里锁定"字节捕获 + 显式解码"的修法。
        sample = "已安装任务：WMS-Daily-Download（08:00-21:00，每 10 分钟）"
        check("_decode_output 解码 UTF-8 字节", wms_manage._decode_output(sample.encode("utf-8")) == sample)
        check("_decode_output 解码 GBK 字节", wms_manage._decode_output(sample.encode("gbk")) == sample)
        check("_decode_output 空输出", wms_manage._decode_output(b"") == "")
        check("_python_env 强制 PYTHONIOENCODING=utf-8",
              wms_manage._python_env().get("PYTHONIOENCODING") == "utf-8")
        code, out, err = wms_manage._run_capture(
            [sys.executable, "-c", "print(%r)" % sample],
            timeout=60,
            env=wms_manage._python_env(),
        )
        check("子进程中文输出不乱码、不抛异常",
              code == 0 and sample in out, "rc=%s err=%r out=%r" % (code, err, out))
        try:
            wms_manage.apply_schedule("bogus")
            check("未知定时任务操作被拒", False)
        except wms_manage.WmsError:
            check("未知定时任务操作被拒", True)
        print("")
        if FAILS:
            print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
            return 1
        print("全部通过。")
        return 0
    finally:
        wms_manage.AUTO_DIR, wms_manage.CONFIG_PATH, wms_manage.BACKUP_PATH = old
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
