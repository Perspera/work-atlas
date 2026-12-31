"""本机 DataDrive 员工档案与 Key 存储（仅同步客户端使用）。

档案元数据放在用户 DSH 目录的 ``datadrive_profiles.json``，API Key 放在
现有 ``.credentials.yaml`` 中，按档案使用独立的 ``MCP_DATADRIVE_TOKEN_<ID>``
引用。这样切换档案不会覆盖其他 Key，也避免把明文令牌写进日志/状态文件。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from . import config

PROFILES_VERSION = 1
PROFILE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_REF_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
_LABEL_MAX_LENGTH = 80
_LOCK_TIMEOUT_SECONDS = 10.0


class ProfileError(RuntimeError):
    """档案配置或 Key 不可用（消息不得包含明文令牌）。"""


@dataclass(frozen=True)
class DataDriveProfile:
    id: str
    label: str
    mcp_url: str
    token_ref: str

    @property
    def mcp_host(self) -> str:
        return mcp_host(self.mcp_url)

    def public_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "label": self.label,
            "mcp_url": self.mcp_url,
            "mcp_host": self.mcp_host,
            "token_ref": self.token_ref,
        }


@dataclass(frozen=True)
class ResolvedDataDriveProfile:
    id: str
    label: str
    mcp_url: str
    mcp_host: str
    token_ref: str
    token: str = field(repr=False, compare=False)

    def observable(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "mcp_host": self.mcp_host,
            "mode": "profile",
        }


def validate_mcp_url(value: str) -> str:
    if not isinstance(value, str):
        raise ProfileError("DataDrive MCP 地址必须是文本")
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        raise ProfileError("DataDrive MCP 地址不能为空或包含空白")
    try:
        parsed = urlsplit(text)
        hostname = parsed.hostname
    except ValueError:
        raise ProfileError("DataDrive MCP 地址格式无效") from None
    if parsed.scheme.lower() not in ("http", "https"):
        raise ProfileError("DataDrive MCP 地址必须使用 http 或 https")
    if not hostname:
        raise ProfileError("DataDrive MCP 地址缺少主机名")
    if parsed.username or parsed.password:
        raise ProfileError("DataDrive MCP 地址不能包含用户名或密码")
    try:
        parsed.port  # noqa: B018 - triggers validation of malformed ports
    except ValueError:
        raise ProfileError("DataDrive MCP 地址端口无效") from None
    return text


def mcp_host(url: str) -> str:
    parsed = urlsplit(validate_mcp_url(url))
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and port not in (80, 443):
        return "%s:%s" % (host, port)
    return host


def _normalize_profile_id(value: str) -> str:
    if not isinstance(value, str):
        raise ProfileError("档案 ID 必须是文本")
    profile_id = value.strip().lower()
    if not profile_id or not PROFILE_ID_PATTERN.match(profile_id):
        raise ProfileError(
            "档案 ID 需以小写字母开头，只包含小写字母、数字和下划线，最长 32 位"
        )
    return profile_id


def _normalize_label(value: str | None, profile_id: str) -> str:
    label = profile_id if value is None else str(value)
    label = label.strip()
    if not label:
        raise ProfileError("档案显示名称不能为空")
    if len(label) > _LABEL_MAX_LENGTH:
        raise ProfileError("档案显示名称最多 %s 个字符" % _LABEL_MAX_LENGTH)
    if any(ch in label for ch in "\r\n\t"):
        raise ProfileError("档案显示名称不能包含换行或制表符")
    return label


def _token_ref_for(profile_id: str) -> str:
    return config.DATADRIVE_TOKEN_REF_PREFIX + profile_id.upper()


def _normalize_token(value: str, token_ref: str) -> str:
    if not isinstance(value, str):
        raise ProfileError("DataDrive API Key 必须是文本")
    token = value.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token or any(ch.isspace() for ch in token):
        raise ProfileError("DataDrive 档案 API Key 为空或格式无效（%s）" % token_ref)
    return token


def _empty_store() -> dict[str, Any]:
    return {"version": PROFILES_VERSION, "active": None, "profiles": []}


def _load_store(path: Path) -> tuple[dict[str, Any], bool]:
    path = Path(path)
    if not path.exists():
        return _empty_store(), False
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ProfileError("DataDrive 档案文件无法读取或格式无效：%s" % path) from exc
    if not isinstance(data, dict):
        raise ProfileError("DataDrive 档案文件格式无效：%s" % path)
    if data.get("version") != PROFILES_VERSION:
        raise ProfileError("DataDrive 档案文件版本不受支持：%s" % path)
    profiles = data.get("profiles")
    if not isinstance(profiles, list):
        raise ProfileError("DataDrive 档案文件缺少 profiles 列表：%s" % path)
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in profiles:
        if not isinstance(item, dict):
            raise ProfileError("DataDrive 档案文件包含无效档案项：%s" % path)
        try:
            profile_id = _normalize_profile_id(item.get("id"))
            label = _normalize_label(item.get("label"), profile_id)
            mcp_url = validate_mcp_url(item.get("mcp_url"))
        except ProfileError as exc:
            raise ProfileError("DataDrive 档案文件包含无效档案项：%s（%s）" % (path, exc)) from None
        token_ref = item.get("token_ref")
        expected_ref = _token_ref_for(profile_id)
        if not isinstance(token_ref, str) or token_ref != expected_ref:
            raise ProfileError(
                "DataDrive 档案 %s 的 token_ref 与应用约定不一致：%s" % (profile_id, path)
            )
        if profile_id in seen:
            raise ProfileError("DataDrive 档案文件包含重复 ID %s：%s" % (profile_id, path))
        seen.add(profile_id)
        normalized.append(
            {
                "id": profile_id,
                "label": label,
                "mcp_url": mcp_url,
                "token_ref": token_ref,
            }
        )
    active = data.get("active")
    if active is not None:
        if not isinstance(active, str):
            raise ProfileError("DataDrive 当前档案字段格式无效：%s" % path)
        active = active.strip().lower()
        if active not in seen:
            raise ProfileError("DataDrive 当前档案指向不存在的档案 %s：%s" % (active, path))
    return {"version": PROFILES_VERSION, "active": active, "profiles": normalized}, True


def _atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            temp_path.unlink()
        raise


def _write_store(path: Path, store: dict[str, Any]) -> None:
    text = json.dumps(store, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(Path(path), text)


@contextlib.contextmanager
def _file_lock(path: Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ProfileError("DataDrive 档案正在被其他进程更新，请稍后重试") from None
                    time.sleep(0.05)
        else:
            import fcntl

            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ProfileError("DataDrive 档案正在被其他进程更新，请稍后重试") from None
                    time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _read_credential_lines(path: Path) -> list[str]:
    path = Path(path)
    if not path.exists():
        return []
    try:
        return path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise ProfileError("凭据文件无法读取：%s" % path) from exc


def _credential_value_from_lines(lines: list[str], ref: str) -> str | None:
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _REF_PATTERN.match(line)
        if not match or match.group(1) != ref:
            continue
        value = match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        return value.strip()
    return None


def _read_credential_value(ref: str, credentials_file: Path) -> str | None:
    return _credential_value_from_lines(_read_credential_lines(credentials_file), ref)


def _write_credential_value(ref: str, value: str, credentials_file: Path) -> None:
    path = Path(credentials_file)
    lines = _read_credential_lines(path) if path.exists() else []
    output: list[str] = []
    replaced = False
    for raw in lines:
        line = raw.strip()
        match = _REF_PATTERN.match(line) if line and not line.startswith("#") else None
        if match and match.group(1) == ref:
            if not replaced:
                output.append("%s: %s" % (ref, value))
                replaced = True
            continue
        output.append(raw)
    if not replaced:
        output.append("%s: %s" % (ref, value))
    _atomic_write_text(path, "\n".join(output) + "\n")


def _default_paths(profiles_file: str | os.PathLike | None, credentials_file: str | os.PathLike | None) -> tuple[Path, Path]:
    profiles = Path(profiles_file) if profiles_file is not None else Path(config.DEFAULT_PROFILES_FILE)
    credentials = (
        Path(credentials_file)
        if credentials_file is not None
        else Path(config.DEFAULT_CREDENTIALS_FILE)
    )
    return profiles, credentials


def _public_profiles(store: dict[str, Any], credentials_file: Path, env: Mapping[str, str]) -> list[dict[str, Any]]:
    lines = _read_credential_lines(credentials_file)
    result = []
    for profile in store["profiles"]:
        item = DataDriveProfile(**profile)
        key = env.get(item.token_ref) or _credential_value_from_lines(lines, item.token_ref)
        entry = item.public_dict()
        entry["key_configured"] = bool(key and str(key).strip())
        entry["active"] = profile["id"] == store["active"]
        result.append(entry)
    return result


def list_profiles(
    profiles_file: str | os.PathLike | None = None,
    credentials_file: str | os.PathLike | None = None,
) -> dict[str, Any]:
    profiles_path, credentials_path = _default_paths(profiles_file, credentials_file)
    store, _ = _load_store(profiles_path)
    return {
        "active": store["active"],
        "profiles": _public_profiles(store, credentials_path, os.environ),
        "profiles_file": str(profiles_path),
        "credentials_file": str(credentials_path),
    }


def add_profile(
    profile_id: str,
    label: str | None = None,
    mcp_url: str | None = None,
    token: str | None = None,
    profiles_file: str | os.PathLike | None = None,
    credentials_file: str | os.PathLike | None = None,
) -> DataDriveProfile:
    normalized_id = _normalize_profile_id(profile_id)
    normalized_label = _normalize_label(label, normalized_id)
    normalized_url = validate_mcp_url(mcp_url if mcp_url is not None else config.DEFAULT_MCP_URL)
    token_ref = _token_ref_for(normalized_id)
    normalized_token = _normalize_token(token if token is not None else "", token_ref)
    profiles_path, credentials_path = _default_paths(profiles_file, credentials_file)
    lock_path = profiles_path.with_name(profiles_path.name + ".lock")
    with _file_lock(lock_path):
        store, _ = _load_store(profiles_path)
        if any(item["id"] == normalized_id for item in store["profiles"]):
            raise ProfileError("DataDrive 档案 ID 已存在：%s" % normalized_id)
        entry = {
            "id": normalized_id,
            "label": normalized_label,
            "mcp_url": normalized_url,
            "token_ref": token_ref,
        }
        store["profiles"].append(entry)
        _write_credential_value(token_ref, normalized_token, credentials_path)
        _write_store(profiles_path, store)
    return DataDriveProfile(**entry)


def update_key(
    profile_id: str,
    token: str | None = None,
    profiles_file: str | os.PathLike | None = None,
    credentials_file: str | os.PathLike | None = None,
) -> DataDriveProfile:
    normalized_id = _normalize_profile_id(profile_id)
    profiles_path, credentials_path = _default_paths(profiles_file, credentials_file)
    lock_path = profiles_path.with_name(profiles_path.name + ".lock")
    with _file_lock(lock_path):
        store, _ = _load_store(profiles_path)
        entry = next((item for item in store["profiles"] if item["id"] == normalized_id), None)
        if entry is None:
            raise ProfileError("DataDrive 档案不存在：%s" % normalized_id)
        normalized_token = _normalize_token(
            token if token is not None else "", entry["token_ref"]
        )
        _write_credential_value(entry["token_ref"], normalized_token, credentials_path)
    return DataDriveProfile(**entry)


def use_profile(
    profile_id: str,
    profiles_file: str | os.PathLike | None = None,
    credentials_file: str | os.PathLike | None = None,
) -> DataDriveProfile:
    normalized_id = _normalize_profile_id(profile_id)
    profiles_path, credentials_path = _default_paths(profiles_file, credentials_file)
    lock_path = profiles_path.with_name(profiles_path.name + ".lock")
    with _file_lock(lock_path):
        store, _ = _load_store(profiles_path)
        entry = next((item for item in store["profiles"] if item["id"] == normalized_id), None)
        if entry is None:
            raise ProfileError("DataDrive 档案不存在：%s" % normalized_id)
        store["active"] = normalized_id
        _write_store(profiles_path, store)
    return DataDriveProfile(**entry)


def resolve_datadrive_profile(
    profile_id: str | None = None,
    profiles_file: str | os.PathLike | None = None,
    credentials_file: str | os.PathLike | None = None,
    env: Mapping[str, str] | None = None,
) -> ResolvedDataDriveProfile | None:
    """按 显式参数 > DM_DATADRIVE_PROFILE > active 选择档案并解析密钥。

    没有档案（文件不存在或 profiles 为空）时返回 ``None``，调用方走旧环境变量/
    单令牌兼容路径。只要已经配置了档案，遇到未选档案、未知档案或缺少 Key
    就直接报错，不静默回退到旧令牌。
    """
    profiles_path, credentials_path = _default_paths(profiles_file, credentials_file)
    environment = os.environ if env is None else env
    if profile_id is not None:
        if not isinstance(profile_id, str) or not profile_id.strip():
            raise ProfileError("档案 ID 不能为空")
        requested = _normalize_profile_id(profile_id)
    else:
        env_selected = environment.get(config.DEFAULT_DATADRIVE_PROFILE_ENV)
        if env_selected is not None and str(env_selected).strip():
            requested = _normalize_profile_id(str(env_selected))
        else:
            requested = None
    store, _ = _load_store(profiles_path)
    if not store["profiles"]:
        if requested is not None:
            raise ProfileError("DataDrive 档案不存在：%s（尚未配置任何档案）" % requested)
        return None
    if requested is None:
        if store["active"] is None:
            raise ProfileError(
                "已配置 DataDrive 档案，但尚未选择当前档案；请运行 "
                "python -m tools.dm_sync.cli datadrive use <档案ID>"
            )
        selected = store["active"]
    else:
        selected = requested
    entry = next((item for item in store["profiles"] if item["id"] == selected), None)
    if entry is None:
        available = ", ".join(item["id"] for item in store["profiles"])
        raise ProfileError(
            "DataDrive 档案不存在：%s（可用：%s）" % (selected, available or "无")
        )
    token_ref = entry["token_ref"]
    token_value = environment.get(token_ref)
    if not token_value:
        token_value = _read_credential_value(token_ref, credentials_path)
    if not token_value:
        raise ProfileError(
            "DataDrive 档案 %s 缺少 API Key（%s）；请运行 datadrive update-key %s"
            % (entry["id"], token_ref, entry["id"])
        )
    token = _normalize_token(str(token_value), token_ref)
    return ResolvedDataDriveProfile(
        id=entry["id"],
        label=entry["label"],
        mcp_url=entry["mcp_url"],
        mcp_host=mcp_host(entry["mcp_url"]),
        token_ref=token_ref,
        token=token,
    )
