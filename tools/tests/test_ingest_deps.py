# -*- coding: utf-8 -*-
"""Excel 依赖缺失时的可诊断错误信息。

Excel 解析是延迟 import：没装 openpyxl 时服务仍能启动（CSV 可用），但扫描
xlsx/xlsm 会失败。这里验证失败信息包含可执行的修复命令，避免用户只看到一句
`No module named 'openpyxl'` 不知道该怎么改。

用法：
    python tools/tests/test_ingest_deps.py
"""
import os
import shutil
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from backend.collect import ingest  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main():
    # --- 1) 模拟没装 openpyxl：错误信息要能指导下一次操作 ---
    original = sys.modules.get("openpyxl", "__missing__")
    sys.modules["openpyxl"] = None  # 让 import openpyxl 抛 ImportError
    try:
        try:
            ingest._read_xlsx("不存在.xlsx")
            check("缺依赖时抛出可读错误", False, "没有抛异常")
        except RuntimeError as exc:
            message = str(exc)
            check("缺依赖时抛出可读错误", "openpyxl" in message, message)
            check("错误信息带安装命令", "pip install -r requirements.txt" in message, message)
        except Exception as exc:  # noqa: BLE001
            check("缺依赖时抛出可读错误", False, "%s: %s" % (type(exc).__name__, exc))
    finally:
        if original == "__missing__":
            sys.modules.pop("openpyxl", None)
        else:
            sys.modules["openpyxl"] = original

    # --- 2) 有依赖时正常读取（没装 openpyxl 的机器跳过） ---
    try:
        from openpyxl import Workbook
    except Exception:  # noqa: BLE001
        print("  [SKIP] 本机没有 openpyxl，跳过正常读取用例")
    else:
        tmp = tempfile.mkdtemp(prefix="ingest_deps_test_")
        path = os.path.join(tmp, "sample.xlsx")
        try:
            wb = Workbook()
            ws = wb.active
            ws.title = "出库"
            ws.append(["订单组号", "经销商", "行数"])
            ws.append(["G-1", "测试经销商", 2])
            wb.save(path)
            wb.close()
            sheets = ingest._read_xlsx(path)
            check("有 openpyxl 时正常读取", len(sheets) == 1 and sheets[0][0] == "出库", str(sheets[:1]))
            check("读取内容正确", sheets[0][1][1][0] == "G-1", str(sheets[0][1][:2]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    print("")
    if FAILS:
        print("失败 %d 项：%s" % (len(FAILS), "、".join(FAILS)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
