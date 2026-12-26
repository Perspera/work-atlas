# -*- coding: utf-8 -*-
"""把 DataDrive 返回的原始行规范化为账本/快照口径的 JSON 行。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from .registry import raw_columns_for


class NormalizeError(ValueError):
    """原始行缺列、多列或字段值无法规范化。"""


def _fail(message):
    raise NormalizeError(message)


def normalize_numeric(value, where="value"):
    """数值列统一输出十进制字符串：'4'、'0'、'12.5'；空白/None 输出 None。

    DM 返回的数值可能是字符串或 JSON number。这里用 Decimal 避免二进制浮点漂移；
    规范化后的值是字符串，JSON 往返稳定，后续入 SQLite 时再按目标列类型转换。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        _fail("%s 是布尔值，不能作为数值" % where)
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return None
        try:
            number = Decimal(text)
        except InvalidOperation:
            _fail("%s 不是合法数值：%r" % (where, value))
    elif isinstance(value, (int, float)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            _fail("%s 不是合法数值：%r" % (where, value))
    else:
        _fail("%s 的数值类型不支持：%s" % (where, type(value).__name__))
    if not number.is_finite():
        _fail("%s 不是有限数值：%r" % (where, value))
    if number == 0:
        return "0"
    normalized = format(number.normalize(), "f")
    if normalized.startswith("."):
        normalized = "0" + normalized
    if normalized.startswith("-."):
        normalized = "-0" + normalized[1:]
    return normalized


def normalize_text(value, where="value"):
    """文本列保留原值（不裁剪显示空白/LPN），None 保持 None。"""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        _fail("%s 是布尔值，不能作为文本" % where)
    if isinstance(value, (int, float)):
        return str(value)
    _fail("%s 的文本类型不支持：%s" % (where, type(value).__name__))


def normalize_rows(raw_rows, manifest):
    """按 manifest.columns 的顺序输出规范行；列缺失/多余/类型错误直接报错。"""
    if not isinstance(raw_rows, list):
        _fail("原始 rows 必须是数组")
    columns = manifest["columns"]
    max_rows = manifest.get("max_rows")
    if isinstance(max_rows, int) and len(raw_rows) > max_rows:
        _fail("原始行数 %d 超过 max_rows=%d，拒绝截断" % (len(raw_rows), max_rows))
    canonical_to_raw = raw_columns_for(manifest)
    expected_raw = set(canonical_to_raw.values())
    numeric = set(manifest.get("numeric_columns", []))
    normalized = []
    for index, row in enumerate(raw_rows):
        if not isinstance(row, dict):
            _fail("第 %d 行不是对象" % (index + 1))
        actual = set(row.keys())
        missing = sorted(expected_raw - actual)
        extra = sorted(actual - expected_raw)
        if missing:
            _fail("第 %d 行缺少列：%s" % (index + 1, ", ".join(missing)))
        if extra:
            _fail("第 %d 行出现多余列：%s" % (index + 1, ", ".join(extra)))
        out = {}
        for canonical in columns:
            raw_key = canonical_to_raw[canonical]
            value = row[raw_key]
            where = "第 %d 行 %s" % (index + 1, canonical)
            if canonical in numeric:
                out[canonical] = normalize_numeric(value, where)
            else:
                out[canonical] = normalize_text(value, where)
        normalized.append(out)
    return normalized
