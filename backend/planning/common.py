# -*- coding: utf-8 -*-
"""分仓调拨计划 · 各策略共用的小工具。

阶段 1 收敛的产物：`to_float` / `param` 原先在 v15.py 与 network.py 各写一份，
`reason_code` 的判定链在三个策略里各写一份。判定顺序即优先级，改动前必须跑
`tools/tests/plan_recompute_parity.py verify` 确认逐行逐列一致。
"""


def to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def param(params, key, default):
    value = params.get(key)
    return default if value is None or value == "" else value


def zero_reason(*, suggest, no_transfer, low_freq, no_price, no_demand,
                no_forecast, stock_cover):
    """建议为 0 的原因（UN-07），写入 plan_line.reason_code。

    判定顺序即优先级，不要调整。各策略自己算好布尔量再传进来 —— V1 的
    no_demand 用 `== 0` 而 V1.5/V2 用 `<= 0`，语义差异留在调用方，
    这里只负责按固定顺序取第一个命中的原因。

    V1 没有预测，no_forecast 恒传 False。
    """
    if suggest > 0:
        return ""
    if no_transfer:
        return "NO_TRANSFER"
    if low_freq:
        return "LOW_FREQ"
    if no_price:
        return "NO_PRICE"
    if no_demand:
        return "NO_DEMAND"
    if no_forecast:
        return "NO_FORECAST"
    if stock_cover:
        return "STOCK_COVER"
    return "OTHER"
