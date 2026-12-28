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
