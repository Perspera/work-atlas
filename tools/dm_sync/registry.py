# -*- coding: utf-8 -*-
"""查询注册表：manifest 校验、SQL 静态安全校验、仓库种子映射与模板渲染。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .config import DEFAULT_QUERIES_DIR, DEFAULT_WAREHOUSES_FILE

MODES = ("snapshot_and_dataset", "snapshot_only")
CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
WAREHOUSE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
WINDOW_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

ALLOWED_PLACEHOLDERS = {"{schema}", "{window_start}", "{window_end}"}
_FORBIDDEN_WORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|MERGE|GRANT|REVOKE|COMMIT|ROLLBACK|"
    r"SAVEPOINT|PRAGMA|ATTACH|DETACH|VACUUM|ANALYZE|LOCK|CALL|EXEC|EXECUTE|BEGIN|DECLARE)\b",
    re.IGNORECASE,
)
_FORBIDDEN_LIMITS = re.compile(r"\b(ROWNUM|LIMIT|FETCH\s+FIRST)\b", re.IGNORECASE)
_HARDCODED_SCHEMA = re.compile(r"\bwmswh\d+\b", re.IGNORECASE)


class RegistryError(ValueError):
    """manifest、注册表或 SQL 校验失败。"""


def _fail(message):
    raise RegistryError(message)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def validate_warehouses(warehouses):
    if not isinstance(warehouses, list) or not warehouses:
        _fail("warehouses.json 必须包含非空 warehouses 数组")
    seen = set()
    out = []
    for i, item in enumerate(warehouses):
        if not isinstance(item, dict):
            _fail("warehouses[%d] 必须是对象" % i)
        code = item.get("code")
        schema = item.get("schema")
        name = item.get("name")
        ds_id = item.get("ds_id")
        if not isinstance(code, str) or not WAREHOUSE_RE.match(code):
            _fail("warehouses[%d].code 不合法" % i)
        if not isinstance(schema, str) or not SCHEMA_RE.match(schema):
            _fail("warehouses[%d].schema 不合法（需 ^[a-z][a-z0-9_]*$）" % i)
        if not isinstance(name, str) or not name.strip():
            _fail("warehouses[%d].name 不能为空" % i)
        if not _is_int(ds_id) or ds_id <= 0:
            _fail("warehouses[%d].ds_id 必须是正整数" % i)
        default_days = item.get("default_window_days")
        if default_days is not None:
            # 可选字段：query_code -> 默认取数天数；缺省时回退 manifest.window_days。
            if not isinstance(default_days, dict) or not default_days:
                _fail("warehouses[%d].default_window_days 必须是非空对象" % i)
            for query_code, days in default_days.items():
                if not isinstance(query_code, str) or not CODE_RE.match(query_code):
                    _fail("warehouses[%d].default_window_days 含非法 query code：%r" % (i, query_code))
                if not _is_int(days) or not (1 <= days <= 90):
                    _fail("warehouses[%d].default_window_days[%s] 必须是 1-90 的整数"
                          % (i, query_code))
        if code in seen:
            _fail("warehouses.json 存在重复 code：%s" % code)
        seen.add(code)
        out.append(dict(item))
    return out


def load_warehouses(path=None):
    """读取并校验本地种子仓库映射；M1 不依赖云端 wh_warehouse 表。"""
    path = Path(path or DEFAULT_WAREHOUSES_FILE)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _fail("找不到仓库映射文件：%s" % path)
    except json.JSONDecodeError as exc:
        _fail("仓库映射 JSON 无法解析：%s" % exc)
    if not isinstance(raw, dict):
        _fail("warehouses.json 顶层必须是对象")
    return validate_warehouses(raw.get("warehouses"))


def warehouse_by_code(warehouses, code):
    for item in warehouses:
        if item["code"] == code:
            return item
    return None


def validate_sql(sql_text, require_placeholders=True, where="SQL",
                 allow_warehouse_schema_literal=False, required_placeholders=None):
    """只允许单条只读 SELECT/WITH；禁止注释、多语句、DDL/DML 与硬编码 schema。"""
    if not isinstance(sql_text, str) or not sql_text.strip():
        _fail("%s 不能为空" % where)
    sql = sql_text.strip()
    if "/*" in sql or "*/" in sql or "--" in sql:
        _fail("%s 不允许 SQL 注释" % where)
    # 单引号字符串字面量里的分号/关键字不参与只读校验（例如 REPLACE(..., '; ')）。
    scan = re.sub(r"'(?:''|[^'])*'", "''", sql)
    if ";" in scan:
        _fail("%s 不允许分号或多语句" % where)
    if not re.match(r"(?is)^\s*(SELECT|WITH)\b", sql):
        _fail("%s 必须以 SELECT 或 WITH 开头" % where)
    bad = _FORBIDDEN_WORDS.search(scan)
    if bad:
        _fail("%s 包含禁止的写入/事务关键字：%s" % (where, bad.group(1)))
    bad = _FORBIDDEN_LIMITS.search(scan)
    if bad:
        _fail("%s 禁止行数限制/隐式截断关键字：%s" % (where, bad.group(1)))
    if not allow_warehouse_schema_literal:
        bad = _HARDCODED_SCHEMA.search(scan)
        if bad:
            _fail("%s 不允许硬编码仓库 schema：%s（必须使用 {schema}）" % (where, bad.group(0)))
    if "@" in scan:
        _fail("%s 不允许 @（数据库链接/注释风险）" % where)
    tokens = re.findall(r"\{[^{}]*\}", sql)
    for token in tokens:
        if token not in ALLOWED_PLACEHOLDERS:
            _fail("%s 含未知占位符：%s" % (where, token))
    leftover = re.sub(r"\{[^{}]*\}", "", sql)
    if "{" in leftover or "}" in leftover:
        _fail("%s 含无法识别的花括号占位符" % where)
    if require_placeholders:
        required = (set(required_placeholders) if required_placeholders is not None
                    else ALLOWED_PLACEHOLDERS)
        missing = sorted(required - set(tokens))
        if missing:
            _fail("%s 缺少占位符：%s" % (where, ", ".join(missing)))
    return True


def validate_window_text(value, where="window"):
    if not isinstance(value, str) or not WINDOW_RE.match(value):
        _fail("%s 必须形如 YYYY-MM-DD HH:MM:SS" % where)
    import datetime as _dt
    try:
        _dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        _fail("%s 不是合法日期时间" % where)
    return value


def validate_manifest(manifest):
    if not isinstance(manifest, dict):
        _fail("manifest 必须是 JSON 对象")
    required = (
        "code", "name", "ds_id", "mode", "params", "business_time_field", "key_fields",
        "columns", "window_days", "max_window_days", "max_rows", "timeout_seconds",
    )
    for key in required:
        if key not in manifest:
            _fail("manifest 缺少字段：%s" % key)
    code = manifest.get("code")
    if not isinstance(code, str) or not CODE_RE.match(code):
        _fail("manifest.code 不合法")
    if not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
        _fail("manifest.name 不能为空")
    if not _is_int(manifest.get("ds_id")) or manifest["ds_id"] <= 0:
        _fail("manifest.ds_id 必须是正整数")
    mode = manifest.get("mode")
    if mode not in MODES:
        _fail("manifest.mode 必须是 snapshot_and_dataset 或 snapshot_only")
    target = manifest.get("target_table")
    if mode == "snapshot_and_dataset":
        if not isinstance(target, str) or not re.match(r"^[a-z][a-z0-9_]{0,62}$", target):
            _fail("snapshot_and_dataset 的 target_table 不合法")
    else:
        if target not in (None, ""):
            _fail("snapshot_only 不应声明 target_table")
    if not isinstance(manifest.get("params"), dict) or not manifest["params"]:
        _fail("manifest.params 必须是非空对象")
    if not isinstance(manifest.get("business_time_field"), str) or not manifest["business_time_field"].strip():
        _fail("manifest.business_time_field 不能为空")
    columns = manifest.get("columns")
    if not isinstance(columns, list) or not columns:
        _fail("manifest.columns 必须是非空数组")
    seen = set()
    for name in columns:
        if not isinstance(name, str) or not name.strip() or name.strip() != name or len(name) > 128:
            _fail("manifest.columns 含非法字段名")
        if name in seen:
            _fail("manifest.columns 重复：%s" % name)
        seen.add(name)
    key_fields = manifest.get("key_fields")
    if not isinstance(key_fields, list) or not key_fields:
        _fail("manifest.key_fields 必须是非空数组")
    for name in key_fields:
        if name not in seen:
            _fail("manifest.key_fields 必须来自 columns：%s" % name)
    if len(set(key_fields)) != len(key_fields):
        _fail("manifest.key_fields 不能重复")
    for key in ("window_days", "max_window_days", "max_rows", "timeout_seconds"):
        if not _is_int(manifest.get(key)):
            _fail("manifest.%s 必须是正整数" % key)
    slice_dedupe = manifest.get("slice_dedupe", "reject")
    if slice_dedupe not in ("reject", "last"):
        _fail("manifest.slice_dedupe 只能是 reject 或 last")
    if not (1 <= manifest["window_days"] <= manifest["max_window_days"] <= 90):
        _fail("manifest.window_days/max_window_days 必须在 1-90 天内且 window_days <= max_window_days")
    if not (1 <= manifest["max_rows"] <= 2_000_000):
        _fail("manifest.max_rows 必须在 1-2000000 之间")
    if not (1 <= manifest["timeout_seconds"] <= 1800):
        _fail("manifest.timeout_seconds 必须在 1-1800 秒之间")

    column_map = manifest.get("column_map", {})
    if not isinstance(column_map, dict):
        _fail("manifest.column_map 必须是对象")
    raw_to_canonical = {}
    for raw, canonical in column_map.items():
        if not isinstance(raw, str) or not raw or not isinstance(canonical, str):
            _fail("manifest.column_map 必须是 raw -> canonical 字符串映射")
        if raw in raw_to_canonical and raw_to_canonical[raw] != canonical:
            _fail("manifest.column_map 存在冲突：%s" % raw)
        raw_to_canonical[raw] = canonical
    # 未重命名的字段默认 raw=canonical；重命名条目的 canonical 必须属于 columns。
    for raw, canonical in raw_to_canonical.items():
        if canonical not in seen:
            _fail("manifest.column_map 指向未知字段：%s" % canonical)
    mapped_canonicals = set(raw_to_canonical.values())
    for canonical in columns:
        if canonical not in mapped_canonicals:
            raw_to_canonical.setdefault(canonical, canonical)
    if set(raw_to_canonical.values()) != seen:
        _fail("manifest.column_map 覆盖后字段集合与 columns 不一致")
    if len(raw_to_canonical) != len(seen):
        _fail("manifest.column_map 存在多个 raw 指向同一 canonical 或多余字段")
    numeric = manifest.get("numeric_columns", [])
    if not isinstance(numeric, list):
        _fail("manifest.numeric_columns 必须是数组")
    for name in numeric:
        if name not in seen:
            _fail("manifest.numeric_columns 指向未知字段：%s" % name)
    return manifest


def _sql_path(directory, manifest):
    sql_file = manifest.get("sql_file", "query.sql")
    if not isinstance(sql_file, str) or not sql_file or Path(sql_file).is_absolute():
        _fail("manifest.sql_file 必须是相对路径")
    if ".." in Path(sql_file).parts or "\\" in sql_file:
        _fail("manifest.sql_file 不允许跳出查询目录")
    return directory / sql_file


def load_query(code, queries_dir=None):
    queries_dir = Path(queries_dir or DEFAULT_QUERIES_DIR)
    if not isinstance(code, str) or not CODE_RE.match(code):
        _fail("查询 code 不合法：%r" % (code,))
    directory = queries_dir / code
    manifest_path = directory / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        _fail("找不到查询 %s 的 manifest.json" % code)
    except json.JSONDecodeError as exc:
        _fail("查询 %s 的 manifest.json 无法解析：%s" % (code, exc))
    validate_manifest(manifest)
    if manifest["code"] != code:
        _fail("查询目录 %s 与 manifest.code=%s 不一致" % (code, manifest["code"]))
    sql_path = _sql_path(directory, manifest)
    try:
        sql_template = sql_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        _fail("查询 %s 缺少 SQL 文件：%s" % (code, sql_path.name))
    # snapshot_only 查询是整仓当前状态，不按时间窗切片：允许只引用
    # {schema} / {window_end} 中实际需要的占位符（render_sql 仍会校验并替换
    # 窗口参数）。增量/切片查询继续要求 schema + 起止窗口三个占位符。
    required = ({"{schema}"} if manifest.get("mode") == "snapshot_only"
                else ALLOWED_PLACEHOLDERS)
    validate_sql(sql_template, require_placeholders=True, where="%s/query.sql" % code,
                 required_placeholders=required)
    return {
        "manifest": manifest,
        "sql_template": sql_template,
        "dir": str(directory),
        "sql_path": str(sql_path),
    }


def discover_queries(queries_dir=None):
    queries_dir = Path(queries_dir or DEFAULT_QUERIES_DIR)
    if not queries_dir.is_dir():
        _fail("queries 目录不存在：%s" % queries_dir)
    out = []
    for child in sorted(queries_dir.iterdir(), key=lambda p: p.name):
        if child.is_dir() and (child / "manifest.json").is_file():
            out.append(load_query(child.name, queries_dir))
    if not out:
        _fail("queries 目录下没有查询")
    return out


def raw_columns_for(manifest):
    """SQL 结果应返回的原始列名集合（未重命名的大小写）。"""
    return {canonical: raw for raw, canonical in manifest.get("column_map", {}).items()} | {
        c: c for c in manifest["columns"] if c not in manifest.get("column_map", {}).values()
    }


def render_sql(manifest, sql_template, warehouse, window_start, window_end):
    if not isinstance(warehouse, dict):
        _fail("仓库映射项必须是对象")
    schema = warehouse.get("schema")
    if not isinstance(schema, str) or not SCHEMA_RE.match(schema):
        _fail("仓库 schema 不合法：%r" % (schema,))
    if warehouse.get("ds_id") != manifest["ds_id"]:
        _fail("仓库 %s 的 ds_id 与查询 manifest.ds_id 不一致" % warehouse.get("code"))
    validate_window_text(window_start, "window_start")
    validate_window_text(window_end, "window_end")
    if window_start >= window_end:
        _fail("window_start 必须早于 window_end")
    rendered = sql_template
    for token, value in (("{schema}", schema), ("{window_start}", window_start), ("{window_end}", window_end)):
        rendered = rendered.replace(token, value)
    # 渲染后再做一次只读检查，避免替换后拼出意外语句；此时占位符已经消失。
    validate_sql(rendered, require_placeholders=False, where="rendered SQL",
                 allow_warehouse_schema_literal=True)
    return rendered
