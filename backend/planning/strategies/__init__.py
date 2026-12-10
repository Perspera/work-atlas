# -*- coding: utf-8 -*-
"""分仓调拨计划 · 策略注册表。

版本退化为计算策略：计划员不该感知 V1.0 / V1.5 / V2.0，只在新建批次时选策略。
`plan_run.strategy` 是权威字段；`plan_version` 只用于 strategy 缺失的历史批次回退。

延迟导入：策略模块要 import engine 的共享工具（load_cache / ensure_sales_panel /
months_before 等），顶层导入会与 engine 的分派形成环。
"""

#: plan_version -> strategy，仅用于 strategy 字段缺失的历史批次
_LEGACY_VERSION_MAP = {
    "v1.0": "legacy",
    "v1.5": "forecast",
    "v2.0": "coverage",
}

_REGISTRY = {}


def _registry():
    if not _REGISTRY:
        from backend.planning.strategies import forecast_single, legacy_v1, network

        _REGISTRY.update({
            "legacy": legacy_v1.compute_run,
            "forecast": forecast_single.compute_run,
            "coverage": network.compute_run,
        })
    return _REGISTRY


def resolve(run):
    """取批次的策略键。strategy 优先，缺失则按 plan_version 回退。"""
    key = (run.get("strategy") or "").strip()
    registry = _registry()
    if key in registry:
        return key
    version = (run.get("plan_version") or "v1.0").strip()
    return _LEGACY_VERSION_MAP.get(version, "legacy")


def dispatch(conn, run, config, progress=None):
    return _registry()[resolve(run)](conn, run, config, progress)


def keys():
    return sorted(_registry())
