# -*- coding: utf-8 -*-
"""本机 DataDrive 员工档案隔离/切换/CLI/只读自检测试（不联网、不写云端）。"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

from tools.dm_sync import cli, config, datadrive_profiles as dd, logging_util, mcp_client, runner, scheduler  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + name + (("  " + str(detail)) if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


@contextlib.contextmanager
def isolated(tmp):
    profiles = Path(tmp) / "datadrive_profiles.json"
    credentials = Path(tmp) / ".credentials.yaml"
    old_profiles = config.DEFAULT_PROFILES_FILE
    old_credentials = config.DEFAULT_CREDENTIALS_FILE
    config.DEFAULT_PROFILES_FILE = profiles
    config.DEFAULT_CREDENTIALS_FILE = credentials
    saved_env = {
        key: os.environ.get(key)
        for key in (
            "DM_DATADRIVE_PROFILE",
            "MCP_DATADRIVE_TOKEN_EMP_A",
            "MCP_DATADRIVE_TOKEN_EMP_B",
            "MCP_DATADRIVE_TOKEN_CONC_1",
            "MCP_DATADRIVE_TOKEN_CONC_2",
            "MCP_DATADRIVE_TOKEN",
        )
    }
    for key in saved_env:
        os.environ.pop(key, None)
    try:
        yield profiles, credentials
    finally:
        config.DEFAULT_PROFILES_FILE = old_profiles
        config.DEFAULT_CREDENTIALS_FILE = old_credentials
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def expect_profile_error(fn):
    try:
        fn()
    except dd.ProfileError as exc:
        return True, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, "%s: %s" % (type(exc).__name__, exc)
    return False, "没有抛 ProfileError"


def fake_runner_for_scheduler(calls, switch_after_first=False):
    def fake(**kwargs):
        calls.append(kwargs)
        if switch_after_first and len(calls) == 1:
            dd.use_profile("emp_b")
        code = kwargs["query_codes"][0]
        return {
            "summary": {"tasks": 1, "ok": 1, "failed": 0},
            "tasks": [{
                "query_code": code,
                "warehouse_code": kwargs["warehouse_codes"][0],
                "status": "applied",
                "run_id": "dm-test-" + code,
                "expected_rows": 1,
                "duration_ms": 1,
                "apply_counts": {"inserted": 1},
            }],
        }
    return fake


def main():
    tmp = tempfile.mkdtemp(prefix="dm_profiles_")
    try:
        with isolated(tmp) as (profiles_path, credentials_path):
            print("== profiles storage / resolution ==")
            check("无档案文件时返回 None 走兼容路径",
                  dd.resolve_datadrive_profile(profiles_file=profiles_path,
                                               credentials_file=credentials_path, env={}) is None)
            ok, msg = expect_profile_error(lambda: dd.resolve_datadrive_profile(
                profile_id="emp_a", profiles_file=profiles_path,
                credentials_file=credentials_path, env={}))
            check("显式指定不存在档案报错", ok and "不存在" in msg, msg)
            ok, msg = expect_profile_error(lambda: dd.resolve_datadrive_profile(
                profiles_file=profiles_path, credentials_file=credentials_path,
                env={"DM_DATADRIVE_PROFILE": "emp_a"}))
            check("环境变量指定不存在档案报错", ok and "不存在" in msg, msg)

            # 旧单令牌凭据必须原样保留
            credentials_path.write_text(
                "# existing credentials\nMCP_DATADRIVE_TOKEN: legacy-token\nDM_SYNC_TOKEN: cloud-token\n",
                encoding="utf-8",
            )
            a = dd.add_profile("EMP_A", "员工A", "http://10.0.0.1:8010/mcp", "secret-token-a",
                               profiles_file=profiles_path, credentials_file=credentials_path)
            check("新增档案返回规范 id/url/token_ref",
                  a.id == "emp_a" and a.label == "员工A"
                  and a.token_ref == "MCP_DATADRIVE_TOKEN_EMP_A"
                  and a.mcp_host == "10.0.0.1:8010", a)
            profiles_text = profiles_path.read_text(encoding="utf-8")
            check("profiles 文件不含明文 token", "secret-token-a" not in profiles_text, profiles_text)
            check("profiles JSON 含版本/active/profiles",
                  json.loads(profiles_text)["version"] == 1
                  and json.loads(profiles_text)["active"] is None, profiles_text)
            check("旧凭据行保留", "MCP_DATADRIVE_TOKEN: legacy-token" in credentials_path.read_text(encoding="utf-8")
                  and "DM_SYNC_TOKEN: cloud-token" in credentials_path.read_text(encoding="utf-8"))
            check("新凭据可被现有 MCP 读取函数读取",
                  mcp_client._read_credential("MCP_DATADRIVE_TOKEN_EMP_A", str(credentials_path)) == "secret-token-a")
            ok, msg = expect_profile_error(lambda: dd.add_profile(
                "emp_a", "重复", "http://10.0.0.1:8010/mcp", "other-token",
                profiles_file=profiles_path, credentials_file=credentials_path))
            check("重复档案 ID 被拒绝", ok and "已存在" in msg, msg)
            check("重复失败不覆盖原 Key",
                  mcp_client._read_credential("MCP_DATADRIVE_TOKEN_EMP_A", str(credentials_path)) == "secret-token-a")

            b = dd.add_profile("emp_b", "员工B", "http://10.0.0.1:8010/mcp", "secret-token-b",
                               profiles_file=profiles_path, credentials_file=credentials_path)
            check("第二个档案与第一个 Key 隔离",
                  b.token_ref != a.token_ref
                  and mcp_client._read_credential(a.token_ref, str(credentials_path)) == "secret-token-a"
                  and mcp_client._read_credential(b.token_ref, str(credentials_path)) == "secret-token-b")
            listing = dd.list_profiles(profiles_file=profiles_path, credentials_file=credentials_path)
            listing_text = json.dumps(listing, ensure_ascii=False)
            check("list 有两个档案、未选 active、key_configured=true",
                  listing["active"] is None and len(listing["profiles"]) == 2
                  and all(p["key_configured"] for p in listing["profiles"]), listing)
            check("list 输出不含任何明文 Key",
                  "secret-token-a" not in listing_text and "secret-token-b" not in listing_text)
            ok, msg = expect_profile_error(lambda: dd.resolve_datadrive_profile(
                profiles_file=profiles_path, credentials_file=credentials_path, env={}))
            check("有档案但未 use 时报错，不静默回退 legacy", ok and "尚未选择" in msg, msg)

            dd.use_profile("emp_a", profiles_file=profiles_path, credentials_file=credentials_path)
            resolved_a = dd.resolve_datadrive_profile(
                profiles_file=profiles_path, credentials_file=credentials_path, env={})
            check("use 后解析到 emp_a 与对应 Key",
                  resolved_a.id == "emp_a" and resolved_a.token == "secret-token-a"
                  and resolved_a.mcp_url == "http://10.0.0.1:8010/mcp", resolved_a.observable())
            check("resolved repr/observable 不含 token",
                  "secret-token-a" not in repr(resolved_a)
                  and "secret-token-a" not in json.dumps(resolved_a.observable()))
            env_override = dd.resolve_datadrive_profile(
                profiles_file=profiles_path, credentials_file=credentials_path,
                env={"DM_DATADRIVE_PROFILE": "emp_b"})
            check("环境变量覆盖 active", env_override.id == "emp_b" and env_override.token == "secret-token-b")
            explicit = dd.resolve_datadrive_profile(
                profile_id="emp_a", profiles_file=profiles_path, credentials_file=credentials_path,
                env={"DM_DATADRIVE_PROFILE": "emp_b"})
            check("显式参数覆盖环境变量", explicit.id == "emp_a" and explicit.token == "secret-token-a")
            ok, msg = expect_profile_error(lambda: dd.resolve_datadrive_profile(
                profiles_file=profiles_path, credentials_file=credentials_path,
                env={"DM_DATADRIVE_PROFILE": "missing"}))
            check("环境变量指向未知档案报错", ok and "不存在" in msg, msg)

            old_a_key = mcp_client._read_credential("MCP_DATADRIVE_TOKEN_EMP_A", str(credentials_path))
            dd.update_key("emp_b", "secret-token-b-new",
                          profiles_file=profiles_path, credentials_file=credentials_path)
            check("update-key 只改目标档案",
                  mcp_client._read_credential("MCP_DATADRIVE_TOKEN_EMP_B", str(credentials_path)) == "secret-token-b-new"
                  and mcp_client._read_credential("MCP_DATADRIVE_TOKEN_EMP_A", str(credentials_path)) == old_a_key,
                  "other profile key changed")
            check("切换后取到新 Key",
                  dd.resolve_datadrive_profile(
                      profiles_file=profiles_path, credentials_file=credentials_path,
                      env={"DM_DATADRIVE_PROFILE": "emp_b"}).token == "secret-token-b-new")
            ok, msg = expect_profile_error(lambda: dd.update_key(
                "missing", "x", profiles_file=profiles_path, credentials_file=credentials_path))
            check("update-key 未知档案报错且不改文件", ok and "不存在" in msg, msg)

            # 输入校验
            ok, _ = expect_profile_error(lambda: dd.add_profile(
                "Bad-ID", "x", "http://10.0.0.1:8010/mcp", "tok",
                profiles_file=profiles_path, credentials_file=credentials_path))
            check("非法档案 ID 被拒绝", ok)
            for bad_url in ("ftp://10.0.0.1/mcp", "http://10.0.0.1:bad/mcp", "http://user:pass@10.0.0.1/mcp", ""):
                ok, _ = expect_profile_error(lambda bad=bad_url: dd.add_profile(
                    "emp_x", "x", bad, "tok", profiles_file=profiles_path, credentials_file=credentials_path))
                check("非法 MCP URL 被拒绝: %s" % bad_url, ok)
            ok, _ = expect_profile_error(lambda: dd.add_profile(
                "emp_y", "x", "http://10.0.0.1/mcp", "   ",
                profiles_file=profiles_path, credentials_file=credentials_path))
            check("空 API Key 被拒绝", ok)

            # 并发写入两个档案也不能丢更新
            def add_one(cid):
                dd.add_profile(cid, cid, "http://10.0.0.1:8010/mcp", "token-" + cid,
                               profiles_file=profiles_path, credentials_file=credentials_path)
                return cid
            with ThreadPoolExecutor(max_workers=2) as ex:
                list(ex.map(add_one, ["conc_1", "conc_2"]))
            conc_listing = dd.list_profiles(profiles_file=profiles_path, credentials_file=credentials_path)
            check("并发 add 不丢档案",
                  {"conc_1", "conc_2"} <= {p["id"] for p in conc_listing["profiles"]},
                  [p["id"] for p in conc_listing["profiles"]])

            # 损坏档案文件 / 缺 Key 的错误语义
            bad_tmp = Path(tmp) / "bad"
            bad_tmp.mkdir()
            bad_profiles = bad_tmp / "datadrive_profiles.json"
            bad_creds = bad_tmp / ".credentials.yaml"
            bad_profiles.write_text("{broken", encoding="utf-8")
            ok, msg = expect_profile_error(lambda: dd.resolve_datadrive_profile(
                profiles_file=bad_profiles, credentials_file=bad_creds, env={}))
            check("损坏 profiles 文件报错不静默回退", ok and "格式无效" in msg, msg)
            missing_tmp = Path(tmp) / "missing_key"
            missing_tmp.mkdir()
            mp = missing_tmp / "datadrive_profiles.json"
            mc = missing_tmp / ".credentials.yaml"
            dd.add_profile("emp_a", "A", "http://10.0.0.1:8010/mcp", "temp-token",
                           profiles_file=mp, credentials_file=mc)
            mc.write_text("", encoding="utf-8")
            ok, msg = expect_profile_error(lambda: dd.resolve_datadrive_profile(
                profile_id="emp_a", profiles_file=mp, credentials_file=mc, env={}))
            check("缺 Key 报错含引用名不含明文", ok and "缺少 API Key" in msg
                  and "MCP_DATADRIVE_TOKEN_EMP_A" in msg and "temp-token" not in msg, msg)

            print("== runner profile pinning ==")
            dd.use_profile("emp_a", profiles_file=profiles_path, credentials_file=credentials_path)
            seen_clients = []
            def fake_fetch(query, warehouse, window_start, window_end, client_factory=None, **kwargs):
                client = client_factory(query["manifest"]["timeout_seconds"])
                seen_clients.append((query["manifest"]["code"], client.url, client.token, client.timeout))
                if len(seen_clients) == 1:
                    dd.use_profile("emp_b")
                return []
            now = dt.datetime(2026, 12, 28, 10, 0, 0)
            with mock.patch.object(runner, "fetch_rows", side_effect=fake_fetch):
                result = runner.run_sync(
                    query_codes=["ship_tracking", "receipt_putaway"],
                    warehouse_codes=["WMWHSE1"], dry_run=True, workers=1, now=now,
                )
            check("run_sync 默认解析 active=emp_a", result["datadrive_profile"]["id"] == "emp_a"
                  and result["datadrive_profile"]["mode"] == "profile", result.get("datadrive_profile"))
            check("一个周期两个查询固定同一档案（中途 use 不影响）",
                  len(seen_clients) == 2
                  and all(item[2] == "secret-token-a" and item[1] == "http://10.0.0.1:8010/mcp"
                          for item in seen_clients), seen_clients)
            result_text = json.dumps(result, ensure_ascii=False)
            check("run_sync 结果不含 token", "secret-token-a" not in result_text and "secret-token-b" not in result_text)
            check("run_sync 返回状态正常", result["summary"] == {"tasks": 2, "ok": 2, "failed": 0}, result["summary"])

            # 显式 None 强制走旧单令牌路径，不受当前 active 档案影响
            seen_legacy = []
            def fake_fetch_legacy(query, warehouse, window_start, window_end, client_factory=None, **kwargs):
                client = client_factory(query["manifest"]["timeout_seconds"])
                seen_legacy.append(client.token)
                return []
            old_token = os.environ.get("MCP_DATADRIVE_TOKEN")
            old_url = os.environ.get("DM_MCP_URL")
            os.environ["MCP_DATADRIVE_TOKEN"] = "legacy-token"
            os.environ["DM_MCP_URL"] = "http://legacy-host:8010/mcp"
            try:
                with mock.patch.object(runner, "fetch_rows", side_effect=fake_fetch_legacy):
                    legacy_result = runner.run_sync(
                        query_codes=["ship_tracking"], warehouse_codes=["WMWHSE1"],
                        dry_run=True, workers=1, now=now, datadrive_profile=None,
                    )
            finally:
                if old_token is None:
                    os.environ.pop("MCP_DATADRIVE_TOKEN", None)
                else:
                    os.environ["MCP_DATADRIVE_TOKEN"] = old_token
                if old_url is None:
                    os.environ.pop("DM_MCP_URL", None)
                else:
                    os.environ["DM_MCP_URL"] = old_url
            check("显式 None 兼容旧单令牌", legacy_result["datadrive_profile"] == {"id": None, "mode": "legacy"}
                  and seen_legacy == ["legacy-token"], (legacy_result.get("datadrive_profile"), seen_legacy))

            print("== scheduler profile integration ==")
            dd.use_profile("emp_a", profiles_file=profiles_path, credentials_file=credentials_path)
            cfg = {
                "version": 1, "enabled": True, "warehouse": "WMWHSE1",
                "active_start": "00:00", "active_end": "23:59",
                "schedule_utc_offset": "+08:00",
                "rolling_days": {"ship_tracking": 3, "receipt_putaway": 5},
                "workers": 1, "cloud_base_url": "http://example.invalid",
            }
            now_tz = dt.datetime(2026, 12, 28, 10, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
            calls = []
            lock_path = str(Path(tmp) / "scheduler.lock")
            state_path = Path(tmp) / "scheduler_last.json"
            cloud_calls = []
            state = scheduler.execute_scheduled(
                cfg, now=now_tz, runner_fn=fake_runner_for_scheduler(calls, switch_after_first=True),
                cloud_factory=lambda base_url: cloud_calls.append(base_url) or object(),
                lock_path=lock_path, state_path=str(state_path), profile_resolver=dd.resolve_datadrive_profile,
            )
            check("scheduler 一个周期固定 emp_a",
                  state["status"] == "ok" and state["datadrive_profile"]["id"] == "emp_a"
                  and len(calls) == 2
                  and all(call["datadrive_profile"].id == "emp_a" and call["datadrive_profile"].token == "secret-token-a"
                          for call in calls), state.get("datadrive_profile"))
            state_text = state_path.read_text(encoding="utf-8")
            check("scheduler 状态文件无 token", "secret-token-a" not in state_text and "secret-token-b" not in state_text)
            check("scheduler 结束后锁释放", scheduler.SchedulerLock(lock_path).acquire())
            scheduler.SchedulerLock(lock_path).release()

            # profile 配置错误时在调用 runner/cloud 之前失败并写状态
            err_tmp = Path(tmp) / "scheduler_err"
            err_tmp.mkdir()
            ep = err_tmp / "datadrive_profiles.json"
            ec = err_tmp / ".credentials.yaml"
            dd.add_profile("emp_a", "A", "http://10.0.0.1:8010/mcp", "x-token",
                           profiles_file=ep, credentials_file=ec)
            old_p, old_c = config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE
            config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE = ep, ec
            try:
                err_calls, err_cloud = [], []
                err_state_path = err_tmp / "last.json"
                err_lock = str(err_tmp / "sched.lock")
                err_state = scheduler.execute_scheduled(
                    cfg, now=now_tz, runner_fn=fake_runner_for_scheduler(err_calls),
                    cloud_factory=lambda base_url: err_cloud.append(base_url) or object(),
                    lock_path=err_lock, state_path=str(err_state_path),
                    profile_resolver=dd.resolve_datadrive_profile,
                )
                check("profile 错误时不调用 runner/cloud、state=failed",
                      err_state["status"] == "failed" and not err_calls and not err_cloud
                      and "尚未选择" in (err_state.get("error") or ""), err_state.get("error"))
                check("profile 错误状态落盘且锁释放",
                      err_state_path.exists() and "has not" not in err_state_path.read_text(encoding="utf-8").lower()
                      and scheduler.SchedulerLock(err_lock).acquire())
                scheduler.SchedulerLock(err_lock).release()
            finally:
                config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE = old_p, old_c

            # 无档案文件时 scheduler 走 legacy，并把显式 None 传给 runner
            leg_tmp = Path(tmp) / "legacy_sched"
            leg_tmp.mkdir()
            old_p, old_c = config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE
            config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE = leg_tmp / "none.json", leg_tmp / "none.yaml"
            try:
                leg_calls = []
                leg_state = scheduler.execute_scheduled(
                    cfg, now=now_tz, runner_fn=fake_runner_for_scheduler(leg_calls),
                    cloud_factory=lambda base_url: object(),
                    lock_path=str(leg_tmp / "sched.lock"), state_path=str(leg_tmp / "last.json"),
                    profile_resolver=dd.resolve_datadrive_profile,
                )
                check("无档案时 scheduler legacy 模式并固定 None",
                      leg_state["status"] == "ok"
                      and leg_state["datadrive_profile"] == {"id": None, "mode": "legacy"}
                      and all("datadrive_profile" in c and c["datadrive_profile"] is None for c in leg_calls),
                      leg_state.get("datadrive_profile"))
            finally:
                config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE = old_p, old_c

            # run_scheduled 接受并透传 profile_resolver
            leg_calls2 = []
            old_p, old_c = config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE
            config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE = (
                Path(tmp) / "run_sched_none.json", Path(tmp) / "run_sched_none.yaml")
            try:
                with mock.patch.object(scheduler, "resolve_execution_plan", return_value={
                    "config": cfg, "warehouse": None, "config_source": "local",
                }):
                    leg_state2 = scheduler.run_scheduled(
                        "fake.json", now=now_tz, runner_fn=fake_runner_for_scheduler(leg_calls2),
                        cloud_factory=lambda base_url: object(),
                        lock_path=str(Path(tmp) / "run_sched.lock"),
                        state_path=str(Path(tmp) / "run_sched.json"),
                        profile_resolver=dd.resolve_datadrive_profile,
                    )
            finally:
                config.DEFAULT_PROFILES_FILE, config.DEFAULT_CREDENTIALS_FILE = old_p, old_c
            check("run_scheduled 透传 profile_resolver",
                  leg_state2["status"] == "ok" and leg_calls2
                  and leg_calls2[0]["datadrive_profile"] is None,
                  leg_state2.get("status"))

            print("== redaction ==")
            text = logging_util.redact_text(
                "Authorization: Bearer secret-a token=secret-b X-DM-Token: secret-c dck_abcdef plain-secret",
                ("plain-secret",),
            )
            check("redact_text 遮蔽原始 secret/Bearer/通用 token",
                  all(s not in text for s in ("secret-a", "secret-b", "secret-c", "dck_abcdef", "plain-secret"))
                  and "[REDACTED]" in text, text)
            leaked_token = "mock-mcp-token-123"
            client = mcp_client.StreamableHttpMcpClient(
                url="http://example.invalid/mcp", token=leaked_token, timeout=1.0,
            )
            http_error = urllib.error.HTTPError(
                "http://example.invalid/mcp", 403, "forbidden", {},
                io.BytesIO(("upstream echoed " + leaked_token).encode("utf-8")),
            )
            with mock.patch.object(client.opener, "open", side_effect=http_error):
                try:
                    client._post({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                    mcp_error_text = ""
                except mcp_client.FatalRemoteError as exc:
                    mcp_error_text = str(exc)
            check("MCP HTTP 错误响应回显 token 时也被脱敏",
                  bool(mcp_error_text) and leaked_token not in mcp_error_text
                  and "[REDACTED]" in mcp_error_text, mcp_error_text)

            print("== CLI ==")
            # 重新用干净目录测试 CLI，避免上面断言数据干扰
            cli_tmp = tempfile.mkdtemp(prefix="dm_profiles_cli_")
            try:
                with isolated(cli_tmp) as (cp, cc):
                    def run_cli(argv, inputs=None):
                        out, err = io.StringIO(), io.StringIO()
                        p = mock.patch.object(cli.getpass, "getpass", side_effect=inputs) if inputs is not None else contextlib.nullcontext()
                        with p, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main(argv)
                        return rc, out.getvalue(), err.getvalue()

                    rc, out, err = run_cli(
                        ["datadrive", "add", "--id", "emp_a", "--label", "员工A",
                         "--url", "http://10.0.0.1:8010/mcp"],
                        ["cli-secret-a", "cli-secret-a"],
                    )
                    check("CLI add 成功且 stdout 不回显 Key", rc == 0 and "emp_a" in out and "cli-secret-a" not in out + err,
                          err)
                    rc, out, err = run_cli(
                        ["datadrive", "add", "--id", "emp_b", "--label", "员工B",
                         "--url", "http://10.0.0.1:8010/mcp"],
                        ["cli-secret-b1", "cli-secret-b2"],
                    )
                    check("CLI add 两次 Key 不一致取消且不落盘",
                          rc == 2 and "不一致" in err and len(dd.list_profiles()["profiles"]) == 1, err)
                    rc, out, err = run_cli(
                        ["datadrive", "add", "--id", "emp_b", "--label", "员工B",
                         "--url", "http://10.0.0.1:8010/mcp"],
                        ["cli-secret-b", "cli-secret-b"],
                    )
                    check("CLI add 第二个档案", rc == 0 and len(dd.list_profiles()["profiles"]) == 2, err)
                    rc, out, err = run_cli(["datadrive", "list"])
                    check("CLI list 不显示 Key", rc == 0 and "emp_a" in out and "emp_b" in out
                          and "cli-secret-a" not in out and "cli-secret-b" not in out, err)
                    rc, out, err = run_cli(["datadrive", "use", "emp_b"])
                    check("CLI use 切换 active", rc == 0 and dd.list_profiles()["active"] == "emp_b", err)
                    rc, out, err = run_cli(["datadrive", "update-key", "emp_b"],
                                           ["cli-secret-b-new", "cli-secret-b-new"])
                    check("CLI update-key 成功且不串改 A",
                          rc == 0 and "cli-secret-b-new" not in out + err
                          and dd.resolve_datadrive_profile(profile_id="emp_b").token == "cli-secret-b-new"
                          and dd.resolve_datadrive_profile(profile_id="emp_a").token == "cli-secret-a", err)
                    rc, out, err = run_cli(["datadrive", "use", "missing"])
                    check("CLI use 未知档案退出 2", rc == 2 and "不存在" in err, err)

                    # test 只读取数：mock run_sync，不发网络
                    captured = {}
                    def fake_run_sync(**kwargs):
                        captured.update(kwargs)
                        return {
                            "summary": {"tasks": 1, "ok": 1, "failed": 0},
                            "tasks": [{"query_code": "ship_tracking", "warehouse_code": "WMWHSE1",
                                       "status": "dry-run-ok", "expected_rows": 3,
                                       "duplicate": {"duplicate_key_groups": 0}, "error": None}],
                        }
                    with mock.patch.object(cli.runner, "run_sync", side_effect=fake_run_sync):
                        rc, out, err = run_cli(["datadrive", "test", "emp_a",
                                                "--warehouse", "WMWHSE1", "--query", "ship_tracking"])
                    payload = json.loads(out) if out.strip() else {}
                    check("CLI datadrive test 只读 dry-run 固定 emp_a 输出摘要",
                          rc == 0 and payload.get("ok") is True and payload.get("read_only") is True
                          and payload.get("profile", {}).get("id") == "emp_a"
                          and captured.get("dry_run") is True
                          and captured.get("datadrive_profile").id == "emp_a"
                          and captured.get("workers") == 1
                          and captured.get("window_start") and captured.get("window_end")
                          and "cli-secret-a" not in out + err, (rc, err, payload, captured.keys()))

                    # dry-run 默认不传 --profile（让 runner 走 sentinel 解析），显式 --profile 则传解析结果
                    sync_calls = []
                    def fake_sync(**kwargs):
                        sync_calls.append(kwargs)
                        return {"summary": {"tasks": 1, "ok": 1, "failed": 0}, "tasks": []}
                    with mock.patch.object(cli, "setup_logging", return_value=None), \
                         mock.patch.object(cli.runner, "run_sync", side_effect=fake_sync):
                        rc1, out1, err1 = run_cli(["dry-run", "--query", "ship_tracking", "--warehouse", "WMWHSE1"])
                        rc2, out2, err2 = run_cli(["dry-run", "--profile", "emp_a", "--query", "ship_tracking", "--warehouse", "WMWHSE1"])
                    check("CLI dry-run 未传 profile 时不强传 None（交 runner 解析）",
                          rc1 == 0 and "datadrive_profile" not in sync_calls[0], (rc1, err1))
                    check("CLI --profile 解析对应档案对象",
                          rc2 == 0 and sync_calls[1]["datadrive_profile"].id == "emp_a", (rc2, err2))
            finally:
                shutil.rmtree(cli_tmp, ignore_errors=True)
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
